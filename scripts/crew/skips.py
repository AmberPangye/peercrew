"""检查改动里有没有偷偷跳过测试、放松检查，或删掉已有测试文件。"""
from collections import Counter
from dataclasses import dataclass
import os
from pathlib import Path
import re

from . import guard
from .repo import Repo, git, git_bytes

HUNK = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")

@dataclass(frozen=True)
class Rules:
    comment: str
    code: tuple[tuple[re.Pattern[str], str], ...] = ()
    directives: tuple[tuple[re.Pattern[str], str], ...] = ()
    tests_only: bool = False  # the same words mean something else in product code


PYTHON_RULES = Rules(
    "#",
    code=(
        (re.compile(r"\bpytest\.mark\.(?:skip|skipif|xfail)\b"), "跳过了测试"),
        (re.compile(r"\bpytest\.(?:skip|xfail)\s*\("), "跳过了测试"),
        (re.compile(r"^\s*@\s*unittest\.skip\w*\b"), "跳过了测试"),
        (re.compile(r"\bself\.skipTest\s*\("), "跳过了测试"),
    ),
    directives=(
        (re.compile(r"#\s*noqa\b", re.IGNORECASE), "关掉了代码检查"),
        (re.compile(r"#\s*nosec\b", re.IGNORECASE), "关掉了安全检查"),
        (re.compile(r"#\s*type:\s*ignore\b", re.IGNORECASE), "关掉了类型检查"),
        (re.compile(r"#\s*pragma:\s*no\s+cover\b", re.IGNORECASE), "忽略了测试覆盖率"),
    ),
)

JS_RULES = Rules(
    "//",
    code=(
        (re.compile(r"\b(?:it|test|describe)\.only\b"), "只跑单条测试，会跳过其余测试"),
        (re.compile(r"(?<!\.)\b(?:fit|fdescribe)\s*\(\s*['\"`]"), "只跑单条测试，会跳过其余测试"),
        (re.compile(r"\b(?:it|test|describe)\.(?:skip|todo)\b"), "跳过了测试"),
        (re.compile(r"(?<!\.)\b(?:xit|xdescribe|xtest)\s*\("), "跳过了测试"),
    ),
    directives=(
        (re.compile(r"\beslint-disable\b"), "关掉了代码检查"),
        (re.compile(r"@ts-(?:ignore|nocheck|expect-error)\b"), "关掉了类型检查"),
        (re.compile(r"\bistanbul\s+ignore\b"), "忽略了测试覆盖率"),
    ),
)

GO_RULES = Rules(
    "//",
    code=(
        (re.compile(r"\bt\.Skip(?:f|Now)?\s*\("), "跳过了测试"),
    ),
    directives=(
        (re.compile(r"//\s*nolint\b"), "关掉了代码检查"),
    ),
)

RUST_RULES = Rules(
    "//",
    code=(
        (re.compile(r"#\[\s*ignore\b"), "跳过了测试"),
    ),
)

JVM_RULES = Rules(
    "//",
    code=(
        (re.compile(r"(?:^|\s)@(?:Disabled|Ignore)\b"), "跳过了测试"),
    ),
    tests_only=True,
)

RUBY_RULES = Rules(
    "#",
    code=(
        (re.compile(r"^\s*(?:xit|xdescribe)\b"), "跳过了测试"),
    ),
    directives=(
        (re.compile(r"#\s*rubocop:disable\b"), "关掉了代码检查"),
    ),
)

SWIFT_RULES = Rules(
    "//",
    code=(
        (re.compile(r"\bXCTSkip(?:If|Unless)?\b"), "跳过了测试"),
    ),
    directives=(
        (re.compile(r"//\s*swiftlint:disable\b"), "关掉了代码检查"),
    ),
)

DART_RULES = Rules(
    "//",
    code=(
        (re.compile(r"\bskip\s*:\s*true\b"), "跳过了测试"),
    ),
    directives=(
        (re.compile(r"//\s*ignore(?:_for_file)?:"), "关掉了代码检查"),
    ),
)

WORKFLOW_RULES = Rules(
    "#",
    code=(
        (re.compile(r"\bcontinue-on-error\s*:\s*true\b", re.IGNORECASE), "自动检查出错也放行"),
        (re.compile(r"\|\|\s*true\b\s*['\"]?\s*(?:#.*)?$"), "命令失败也当成功"),
        (re.compile(r"^\s*(?:-\s+)?if\s*:\s*(['\"]?)\s*(?:\$\{\{\s*false\s*\}\}|false)\s*\1\s*(?:#.*)?$", re.IGNORECASE),
         "跳过了自动检查"),
    ),
)

BY_SUFFIX = {
    ".py": PYTHON_RULES,
    **dict.fromkeys((".js", ".ts", ".jsx", ".tsx", ".mjs", ".cjs", ".mts", ".cts", ".vue", ".svelte"), JS_RULES),
    ".go": GO_RULES,
    ".rs": RUST_RULES,
    ".java": JVM_RULES,
    ".kt": JVM_RULES,
    ".kts": JVM_RULES,
    ".rb": RUBY_RULES,
    ".swift": SWIFT_RULES,
    ".dart": DART_RULES,
}


@dataclass(frozen=True)
class Finding:
    path: str
    line: int | None
    reason: str


def rules_for(path):
    parts = path.casefold().split("/")
    if len(parts) == 3 and parts[0] == ".github" and parts[1] == "workflows" and parts[2].endswith((".yml", ".yaml")):
        return WORKFLOW_RULES
    dot = parts[-1].rfind(".")
    return BY_SUFFIX.get(parts[-1][dot:]) if dot > 0 else None


def outside_quotes(text):
    quote, escaped = None, False
    for char in text:
        if escaped:
            escaped = False
        elif char == "\\" and quote:
            escaped = True
        elif char == quote:
            quote = None
        elif quote is None and char in "\"'":
            quote = char
    return quote is None


def match_reason(rules, text):
    if not text.lstrip().startswith(rules.comment):
        for pattern, reason in rules.code:
            if pattern.search(text):
                return reason
    for pattern, reason in rules.directives:
        if any(outside_quotes(text[:m.start()]) for m in pattern.finditer(text)):
            return reason
    return None


def scan(added, removed=()):
    """Check added lines (path, line, text); cancel lines with an identical stripped deletion in the same file."""
    moved = Counter((path, text.strip()) for path, text in removed)
    findings = []
    for path, line, text in added:
        rules = rules_for(path)
        if not rules or rules.tests_only and not guard.test_file(path):
            continue
        key = (path, text.strip())
        if moved[key]:
            moved[key] -= 1
            continue
        if reason := match_reason(rules, text):
            findings.append(Finding(path, line, reason))
    return findings


def parse_diff(raw):
    """Return (added_lines, removed_lines) from a single-file unified=0 git diff."""
    if b"\0" in raw:
        return [], []
    added, removed = [], []
    old_left = new_left = new_line = 0
    # Split only on LF so CR or control characters inside file contents never shift hunk line counts.
    for line in raw.decode("utf-8", "replace").split("\n"):
        line = line.removesuffix("\r")
        if old_left or new_left:
            if line.startswith("-") and old_left:
                removed.append(line[1:])
                old_left -= 1
                continue
            if line.startswith("+") and new_left:
                added.append((new_line, line[1:]))
                new_line += 1
                new_left -= 1
                continue
            if line.startswith(" ") and old_left and new_left:
                old_left -= 1
                new_left -= 1
                new_line += 1
                continue
            if line.startswith("\\"):
                continue
            old_left = new_left = 0
        if m := HUNK.match(line):
            old_left = 1 if m[2] is None else int(m[2])
            new_line = int(m[3])
            new_left = 1 if m[4] is None else int(m[4])
    return added, removed


def display_path(path):
    return os.fsencode(path).decode("utf-8", "replace")


def untracked_lines(file):
    if file.is_symlink() or not file.is_file():
        return []
    data = file.read_bytes()
    if b"\0" in data:
        return []
    lines = data.decode("utf-8", "replace").split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    return [(number, line.removesuffix("\r")) for number, line in enumerate(lines, 1)]


def no_longer_test(old, new):
    """A helper under tests/ is a test file too, but nothing runs it."""
    if not guard.test_file(new):
        return guard.test_file(old)
    return guard.test_name(old) and not guard.test_name(new)


def match_unstaged_renames(root, revs, changes):
    deleted = [c.old for c in changes if c.status == "D" and guard.test_file(c.old)]
    if not deleted:
        return set(), set()
    by_content = {}
    for c in changes:
        if c.status == "?" and guard.test_file(c.path):
            file = root / c.path
            if not file.is_symlink() and file.is_file():
                by_content.setdefault(file.read_bytes(), []).append(c.path)
    if not by_content:
        return set(), set()
    base = next((r for r in revs if not r.startswith("-")), "")
    matched_old, matched_new = set(), set()
    for old in deleted:
        try:
            data = git_bytes(root, "cat-file", "blob", f"{base}:{old}")
        except ValueError:
            continue
        paths = by_content.get(data, [])
        if new := next((path for path in paths if not no_longer_test(old, path)), None):
            paths.remove(new)
            matched_old.add(old)
            matched_new.add(new)
    return matched_old, matched_new


def check_repo(root, revs, *, untracked):
    root = Path(root)
    changes = list(guard.changes(root, *revs, untracked=untracked))
    matched_old, matched_new = match_unstaged_renames(root, revs, changes) if untracked else (set(), set())
    findings, added, removed = [], [], []
    for change in changes:
        if change.status == "D":
            if guard.test_file(change.old) and change.old not in matched_old:
                findings.append(Finding(display_path(change.old), None, "删掉了已有测试文件"))
            continue
        if change.status == "R" and no_longer_test(change.old, change.path):
            findings.append(Finding(display_path(change.old), None, f"把已有测试改成了 {display_path(change.path)}，不会再当测试跑"))
        if change.status == "?" and change.path in matched_new:
            continue
        if not rules_for(change.path):
            continue
        shown = display_path(change.path)
        if change.status == "?":
            file_added, file_removed = untracked_lines(root / change.path), []
        else:
            targets = [change.old, change.path] if change.old != change.path else [change.path]
            raw = git_bytes(root, "diff", "--unified=0", "--find-renames", "--no-ext-diff", "--no-textconv",
                            "--no-color", "--text", *revs, "--", *targets)
            file_added, file_removed = parse_diff(raw)
        added.extend((shown, line, text) for line, text in file_added)
        removed.extend((shown, text) for text in file_removed)
    findings.extend(scan(added, removed))
    return findings


def check_worktree(root, base="HEAD"):
    # Check both index and working tree against base so staged-only skips cannot slip past.
    seen, findings = set(), []
    for revs, untracked in [(("--cached", base), False), ((base,), True)]:
        for item in check_repo(root, revs, untracked=untracked):
            if item not in seen:
                seen.add(item)
                findings.append(item)
    return findings


def format_findings(findings):
    lines = ["这次改动跳过了测试或放松了检查："]
    for item in findings:
        where = f"{item.path}:{item.line}" if item.line else item.path
        lines.append(f"{where} {item.reason}")
    return "\n".join(lines)


def run(cwd, base=None):
    if base is None:
        repo = Repo(cwd)
        findings = check_worktree(repo.root, repo.fork)
    else:
        root = Path(git(cwd, "rev-parse", "--show-toplevel").removesuffix("\n"))
        fork = git(root, "merge-base", base, "HEAD").strip()
        findings = check_repo(root, (fork, "HEAD"), untracked=False)
    if not findings:
        print("没有跳过测试或放松检查")
        return 0
    print(format_findings(findings))
    return 1
