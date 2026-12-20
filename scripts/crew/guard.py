from contextlib import ExitStack
from dataclasses import dataclass
import hashlib
import os
from pathlib import Path, PurePosixPath
import re
import stat
import subprocess
import sys
import tempfile

import guard as session_guard
from .private import private_paths
from .process_io import BoundaryError, publish
from .repo import git_bytes as git
from .tables import matches

AGENT_FILES = {".claude", ".codex", ".agents", ".gemini", ".qwen", ".grok", ".mcp.json"}
RULE_FILES = {"agents.md", "claude.md", "gemini.md", "qwen.md", ".gitignore", ".gitattributes",
              ".gitmodules", "进度.md"}
# Only what is the kit's own: a web project may well keep its pages in templates/.
PROTECTED = {"templates/岗位", "templates/github", "templates/hooks", ".github", "scripts/crew", "scripts/crew-cli.py", "scripts/progress.py",
             "scripts/guard.py", "scripts/checkup.sh"}

LOCK_FILES = {"package-lock.json", "npm-shrinkwrap.json", "yarn.lock", "pnpm-lock.yaml", "bun.lock", "uv.lock",
              "poetry.lock", "Pipfile.lock", "Cargo.lock", "go.sum", "Gemfile.lock", "composer.lock",
              "Package.resolved", "Podfile.lock", "pubspec.lock"}


def paths(raw):
    return [os.fsdecode(p) for p in raw.split(b"\0") if p]


@dataclass
class Change:
    old: str
    path: str
    status: str


def changes(repo, *revs, untracked=True):
    fields = iter(paths(git(repo, "diff", "--name-status", "-z", "--find-renames", "--no-ext-diff", "--no-textconv", *revs, "--")))
    for status in fields:
        old = next(fields)
        # Renames and copies carry two paths; the old one is checked against the lists.
        yield Change(old, next(fields) if status.startswith(("R", "C")) else old, status[0])
    if untracked:
        for path in paths(git(repo, "ls-files", "-z", "--others", "--exclude-standard")):
            yield Change(path, path, "?")


def status(repo):
    return git(repo, "status", "--porcelain=v1", "-z", "--untracked-files=all")


def tree_digest(path):
    # Names, modes, link targets and contents. Hooks need no core.hooksPath change
    # to run on the lead's next commit, so the default hooks directory is compared.
    digest = hashlib.sha256()
    try:
        root = path.lstat()
    except FileNotFoundError:
        return b"absent"
    # The root itself counts: a directory swapped for a symlink (even to an
    # identical directory) or for a file must not hash the same.
    if stat.S_ISLNK(root.st_mode):
        return b"link\0" + os.fsencode(os.readlink(path))
    if stat.S_ISREG(root.st_mode):
        with path.open("rb") as stream:
            return str(root.st_mode).encode() + hashlib.file_digest(stream, "sha256").digest()
    if not stat.S_ISDIR(root.st_mode):
        return b"type\0" + str(root.st_mode).encode()
    digest.update(str(root.st_mode).encode())
    for directory, dirs, files in os.walk(path, followlinks=False):
        dirs.sort()
        for name in sorted(dirs + files):
            item = Path(directory, name)
            info = item.lstat()
            digest.update(os.fsencode(item.relative_to(path)) + b"\0" + str(info.st_mode).encode())
            if stat.S_ISLNK(info.st_mode):
                digest.update(os.fsencode(os.readlink(item)))
            elif stat.S_ISREG(info.st_mode):
                with item.open("rb") as stream:
                    digest.update(hashlib.file_digest(stream, "sha256").digest())
    return digest.digest()


def git_state(repo, branch, base_ref=None):
    """base_ref: also pin the ref the rules are read from (writers could repoint it)."""
    def located(name, **kwargs):
        raw = git(repo, "rev-parse", "--path-format=absolute", "--git-path", name, **kwargs)
        return Path(os.fsdecode(raw).rstrip("\n"))

    # Another worktree may create or track its own branch meanwhile.
    own = b"branch." + os.fsencode(branch) + b"."
    config = sorted(entry for entry in git(repo, "config", "--local", "--null", "--list", "--includes").split(b"\0")
                    if not entry.startswith(b"branch.")
                    # An editor notes things about the branch by itself.
                    or entry.startswith(own) and not entry.startswith((own + b"vscode-", own + b"github-pr-")))
    refs = ["refs/heads/" + branch, "refs/tags", "refs/replace"] + ([base_ref] if base_ref else [])
    return (git(repo, "rev-parse", "HEAD"), git(repo, "branch", "--show-current"),
            git(repo, "for-each-ref", "--format=%(refname) %(objectname) %(symref)", *refs), config,
            [tree_digest(located(name)) for name in ("config.worktree", "info/exclude", "info/attributes", "MERGE_HEAD",
                                                     "CHERRY_PICK_HEAD", "REVERT_HEAD", "REBASE_HEAD", "hooks")],
            tree_digest(located("hooks", configured_hooks=True).resolve()))


def review_state(repo):
    digest = hashlib.sha256()
    digest.update(git(repo, "diff", "--binary", "--no-ext-diff", "--no-textconv", "HEAD"))
    digest.update(git(repo, "diff", "--cached", "--binary", "--no-ext-diff", "--no-textconv", "HEAD"))
    index = git(repo, "ls-files", "-v", "--stage", "-z")
    digest.update(index)
    hidden = [os.fsdecode(entry.split(b"\t", 1)[1]) for entry in index.split(b"\0")
              if entry and entry[:1] != b"H"]
    for name in hidden + paths(git(repo, "ls-files", "--others", "--exclude-standard", "-z")):
        path = repo / name
        if not os.path.lexists(path):
            digest.update(os.fsencode(name) + b"\0absent")
            continue
        digest.update(str(path.lstat().st_mode).encode())
        if path.is_dir() and not path.is_symlink():
            content = b"directory"  # a submodule or an embedded repository
        elif path.is_symlink():
            content = os.fsencode(os.readlink(path))
        elif path.is_file():
            with path.open("rb") as stream:
                content = hashlib.file_digest(stream, "sha256").digest()
        else:
            raise ValueError(f"无法核对非常规文件 {name!r}")
        digest.update(os.fsencode(name) + b"\0" + hashlib.sha256(content).digest())
    return status(repo), digest.digest()


def _is_secret_name(name):
    return env_path(name) or bool(session_guard.check_path("/__ai_crew_tree__/" + name, "/__ai_crew_tree__"))


def secret_file(path, repo=None, secret=()):
    """Whether a file on this computer, or what it links to, looks like a secret."""
    if (any(env_path(p.name) for p in (path, path.resolve()))
            or bool(session_guard.check_path(str(path.absolute()), os.getcwd()))):
        return True
    if repo is not None and secret:
        norm = str.casefold if sys.platform == "darwin" else (lambda s: s)
        hidden = {norm(s) for s in secret}
        root_abs = Path(os.path.abspath(repo))
        try:
            roots = (root_abs, root_abs.resolve())
        except OSError:
            roots = (root_abs,)
        norm_roots = [PurePosixPath(norm(r.as_posix())) for r in roots]
        candidates = [Path(os.path.abspath(path))]
        try:
            candidates.append(path.resolve())
        except OSError:
            pass
        for cand in candidates:
            norm_cand = PurePosixPath(norm(cand.as_posix()))
            for base in norm_roots:
                if norm_cand.is_relative_to(base) and norm_cand != base:
                    rel = norm_cand.relative_to(base).as_posix()
                    if any(a in hidden for a in _ancestors(rel)):
                        return True
        try:
            target = os.stat(path)
        except OSError:
            target = None
        if target is not None:
            for name in secret:
                try:
                    if os.path.samestat(target, os.stat(root_abs / name)):
                        return True
                except OSError:
                    continue
    return False


# Every empty file has the same contents.
EMPTY_BLOBS = {hasher(b"blob 0\0").hexdigest().encode() for hasher in (hashlib.sha1, hashlib.sha256)}
NORM_MAX_BYTES = 1024 * 1024


def _normalized_hashes(repo, oids):
    """Return ({oid: sha256(normalized)}, blank_oids) for blobs up to NORM_MAX_BYTES."""
    if not oids:
        return {}, set(EMPTY_BLOBS)
    meta = git(repo, "cat-file", "--batch-check=%(objectname) %(objectsize)",
               input_data=b"".join(oid + b"\n" for oid in oids))
    small = []
    for line in meta.splitlines():
        oid, _, size = line.partition(b" ")
        if size.isdigit() and 0 < int(size) <= NORM_MAX_BYTES:
            small.append(oid)
    if not small:
        return {}, set(EMPTY_BLOBS)
    out = git(repo, "cat-file", "--batch", input_data=b"".join(oid + b"\n" for oid in small))
    hashes, blank, pos = {}, set(EMPTY_BLOBS), 0
    for oid in small:
        nl = out.index(b"\n", pos)
        size = int(out[pos:nl].split()[2])
        start = nl + 1
        norm = b"".join(out[start:start + size].split())
        if norm:
            hashes[oid] = hashlib.sha256(norm).digest()
        else:
            blank.add(oid)
        pos = start + size + 1
    return hashes, blank


def _ancestors(path):
    parts = path.split("/")
    return ("/".join(parts[:i]) for i in range(1, len(parts) + 1))


def _tree_entries(repo, rev):
    """Return {path: (mode, oid)} and {link_path: target} for a commit tree."""
    entries, link_oids = {}, []
    for raw in git(repo, "ls-tree", "-r", "-z", rev).split(b"\0"):
        if not raw:
            continue
        meta, _, name_bytes = raw.partition(b"\t")
        mode, _, oid = meta.split(b" ")
        name = os.fsdecode(name_bytes)
        entries[name] = (mode, oid)
        if mode == b"120000":
            link_oids.append((name, oid))
    links = {}
    if link_oids:
        out = git(repo, "cat-file", "--batch", input_data=b"".join(oid + b"\n" for _, oid in link_oids))
        pos = 0
        for name, _ in link_oids:
            nl = out.index(b"\n", pos)
            size = int(out[pos:nl].split()[2])
            start = nl + 1
            links[name] = os.fsdecode(out[start:start + size])
            pos = start + size + 1
    return entries, links


def _resolve_in_tree(path, links, limit=40):
    """Resolve symlinks inside a git tree; return None on escape, absolute target, or loop."""
    parts = path.split("/")
    resolved, hops, i = [], 0, 0
    while i < len(parts):
        part = parts[i]
        i += 1
        if not part or part == ".":
            continue
        if part == "..":
            if not resolved:
                return None
            resolved.pop()
            continue
        resolved.append(part)
        cur = "/".join(resolved)
        if cur in links:
            hops += 1
            if hops > limit:
                return None
            target = links[cur]
            if target.startswith("/"):
                return None
            resolved.pop()
            parts = target.split("/") + parts[i:]
            i = 0
    return "/".join(resolved)


def _secret_set(repo, trees, fork=None, head=None, *, scan_contents=True):
    """Secret paths across commit trees, including symlink chains, renames, copies, and worktree private_paths."""
    secret = set()
    if scan_contents:
        root_abs = Path(os.path.abspath(repo))
        try:
            roots = (root_abs, root_abs.resolve())
        except OSError:
            roots = (root_abs,)
        for path in private_paths(repo):
            for base in roots:
                if path.is_relative_to(base) and path != base:
                    secret.add(path.relative_to(base).as_posix())

    def marked(path):
        return bool(path) and (_is_secret_name(path) or any(a in secret for a in _ancestors(path)))

    for entries, _ in trees:
        for name in entries:
            if marked(name):
                secret.add(name)

    renames = None
    norm_by_oid = None
    blank_oids = set(EMPTY_BLOBS)
    changed = True
    while changed:
        changed = False
        for entries, links in trees:
            for link in links:
                target = _resolve_in_tree(link, links)
                if target:
                    if marked(link) and target not in secret:
                        secret.add(target)
                        changed = True
                    elif marked(target) and link not in secret:
                        secret.add(link)
                        changed = True
            for name in entries:
                if name not in secret and any(a in secret for a in _ancestors(name)):
                    secret.add(name)
                    changed = True
        # A secret renamed or copied (even with formatting or minor edits) is still one.
        contents = {oid for entries, _ in trees for name, (mode, oid) in entries.items()
                    if name in secret and mode.startswith(b"100")} - blank_oids
        if scan_contents and contents and norm_by_oid is None:
            all_oids = {oid for entries, _ in trees for _, (mode, oid) in entries.items()
                        if mode.startswith(b"100")} - EMPTY_BLOBS
            norm_by_oid, blank_oids = _normalized_hashes(repo, sorted(all_oids))
            contents -= blank_oids
        if scan_contents and renames is None and contents and fork and head and fork != head and len(trees) == 2:
            fork_entries, head_entries = trees[0][0], trees[1][0]
            renames = [(c.old, c.path) for c in changes(repo, "--find-copies", "--find-copies-harder",
                                                        "--ignore-submodules=none", fork, head, untracked=False)
                       if c.old != c.path
                       and fork_entries.get(c.old, (b"", b""))[1] not in blank_oids
                       and head_entries.get(c.path, (b"", b""))[1] not in blank_oids]
        for old, new in renames or ():
            if old in secret and new not in secret:
                secret.add(new)
                changed = True
            elif new in secret and old not in secret:
                secret.add(old)
                changed = True
        norm_secrets = {norm_by_oid[oid] for oid in contents if norm_by_oid and oid in norm_by_oid}
        for entries, _ in trees:
            for name, (mode, oid) in entries.items():
                if name not in secret and mode.startswith(b"100") and (
                    oid in contents or (norm_by_oid and oid in norm_by_oid and norm_by_oid[oid] in norm_secrets)
                ):
                    secret.add(name)
                    changed = True
    return secret


def secret_paths(repo, fork, head, *, scan_contents=True):
    """Committed secret paths across fork and head, including renames, copies, and symlinks."""
    trees = [_tree_entries(repo, fork)] if fork == head else [_tree_entries(repo, fork), _tree_entries(repo, head)]
    return _secret_set(repo, trees, fork, head, scan_contents=scan_contents)


def _quote_fi_path(path_bytes):
    out = bytearray(b'"')
    for b in path_bytes:
        if b == 0x22:
            out += b'\\"'
        elif b == 0x5c:
            out += b'\\\\'
        elif b == 0x0a:
            out += b'\\n'
        elif b < 0x20 or b >= 0x7f:
            out += f"\\{b:03o}".encode("ascii")
        else:
            out.append(b)
    out.append(0x22)
    return bytes(out)


def _git_cmd(*args):
    return ["git", "--no-pager", "--no-optional-locks", "-c", "core.hooksPath=/dev/null",
            "-c", "core.fsmonitor=false", *args]


def _git_env(dest=None):
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env["GIT_NO_REPLACE_OBJECTS"] = "1"
    if dest is not None:
        env.pop("XDG_CONFIG_HOME", None)
        env["HOME"] = str(dest / ".git/no-home")
        env["GIT_CONFIG_NOSYSTEM"] = "1"
        env["GIT_TERMINAL_PROMPT"] = "0"
    return env


def _run_dest(dest, env, *args):
    done = subprocess.run(_git_cmd(*args), cwd=os.fsencode(dest), env=env,
                          stdin=subprocess.DEVNULL, capture_output=True)
    if done.returncode:
        raise ValueError(f"Git 无法完成 {args[0]}，请检查当前仓库、分支和提交历史是否完整")


def review_copy(repo, dest, fork, head):
    """Build a fresh read-only two-commit repository (fork -> head) stripped of secrets and agent configs."""
    fork_entries, fork_links = _tree_entries(repo, fork)
    head_entries, head_links = _tree_entries(repo, head)
    secret = _secret_set(repo, [(fork_entries, fork_links), (head_entries, head_links)], fork, head)

    def kept(entries, links):
        items = []
        for name, (mode, oid) in entries.items():
            if mode not in (b"100644", b"100755", b"120000"):
                continue
            # Git itself never checks out a path like the last three, but we write the files.
            if name in secret or (AGENT_FILES | {".git", "..", "."}).intersection(name.casefold().split("/")):
                continue
            if mode == b"120000" and _resolve_in_tree(name, links) is None:
                continue
            items.append((name, mode, oid))
        return items

    fork_kept = kept(fork_entries, fork_links)
    head_kept = kept(head_entries, head_links)
    oids = list(dict.fromkeys(oid for items in (fork_kept, head_kept) for _, _, oid in items))
    mark_of = {oid: i for i, oid in enumerate(oids, 1)}
    head_by_oid = {}
    for name, mode, oid in head_kept:
        head_by_oid.setdefault(oid, []).append((name, mode))

    dest = Path(dest)
    dest.mkdir(parents=True, exist_ok=True)
    dest = dest.resolve()
    dest_env = _git_env(dest)
    _run_dest(dest, dest_env, "init", "-q", "--template=", "-b", "review")

    with subprocess.Popen(_git_cmd("fast-import", "--quiet", "--done"), cwd=os.fsencode(dest), env=dest_env,
                          stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) as imp_proc:
        if oids:
            with tempfile.TemporaryFile() as query:
                query.write(b"".join(oid + b"\n" for oid in oids))
                query.seek(0)
                with subprocess.Popen(_git_cmd("cat-file", "--batch"), cwd=os.fsencode(repo), env=_git_env(),
                                      stdin=query, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as cat_proc:
                    for oid in oids:
                        parts = cat_proc.stdout.readline().split()
                        if len(parts) < 3 or parts[1] != b"blob":
                            raise ValueError("Git 无法读取提交里的文件")
                        size = int(parts[2])
                        imp_proc.stdin.write(f"blob\nmark :{mark_of[oid]}\ndata {size}\n".encode())
                        reg_files = [name for name, mode in head_by_oid.get(oid, ()) if mode != b"120000"]
                        with ExitStack() as stack:
                            open_files = []
                            for name in reg_files:
                                target = dest / name
                                target.parent.mkdir(parents=True, exist_ok=True)
                                open_files.append(stack.enter_context(target.open("wb")))
                            remaining = size
                            while remaining:
                                chunk = cat_proc.stdout.read(min(remaining, 65536))
                                if not chunk:
                                    raise ValueError("Git 无法读取提交里的文件")
                                imp_proc.stdin.write(chunk)
                                for out_file in open_files:
                                    out_file.write(chunk)
                                remaining -= len(chunk)
                        if cat_proc.stdout.read(1) != b"\n":
                            raise ValueError("Git 无法读取提交里的文件")
                        imp_proc.stdin.write(b"\n")
                        for name, mode in head_by_oid.get(oid, ()):
                            if mode == b"100755":
                                (dest / name).chmod(0o755)
                    cat_proc.stdout.close()
                    if cat_proc.wait():
                        raise ValueError("Git 无法完成 cat-file，请检查当前仓库、分支和提交历史是否完整")
        base_mark = len(oids) + 1
        imp_proc.stdin.write(f"commit refs/remotes/origin/main\nmark :{base_mark}\n"
                             "committer review <review@invalid> 0 +0000\ndata 4\nbase\n".encode())
        for name, mode, oid in fork_kept:
            imp_proc.stdin.write(b"M " + mode + f" :{mark_of[oid]} ".encode() + _quote_fi_path(os.fsencode(name)) + b"\n")
        imp_proc.stdin.write(b"\ncommit refs/heads/review\n"
                             b"committer review <review@invalid> 0 +0000\ndata 4\nhead\n"
                             + f"from :{base_mark}\ndeleteall\n".encode())
        for name, mode, oid in head_kept:
            imp_proc.stdin.write(b"M " + mode + f" :{mark_of[oid]} ".encode() + _quote_fi_path(os.fsencode(name)) + b"\n")
        imp_proc.stdin.write(b"\ndone\n")
        imp_proc.stdin.close()
        if imp_proc.wait():
            raise ValueError("Git 无法完成 fast-import，请检查当前仓库、分支和提交历史是否完整")

    for name, mode, _ in head_kept:
        if mode == b"120000":
            target = dest / name
            target.parent.mkdir(parents=True, exist_ok=True)
            link = head_links[name]
            if not os.path.isabs(link) and (target.parent / link).resolve().is_relative_to(dest):
                target.symlink_to(link)

    _run_dest(dest, dest_env, "read-tree", "HEAD")

    for directory, _, files in os.walk(dest, topdown=False):
        for name in files:
            path = Path(directory, name)
            if not path.is_symlink():
                path.chmod(stat.S_IMODE(path.stat().st_mode) & ~0o222)
        path = Path(directory)
        path.chmod(stat.S_IMODE(path.stat().st_mode) & ~0o222)


def review_diff(repo, fork, head):
    """Committed diff from fork to head, excluding secrets."""
    options = ("--no-color", "--no-ext-diff", "--no-textconv", "--src-prefix=a/", "--dst-prefix=b/",
               "--ignore-submodules=none", "--submodule=short")
    changed = paths(git(repo, "diff", "--name-only", "-z", "--no-renames", "--no-ext-diff", "--no-textconv",
                        "--ignore-submodules=none", fork, head, "--"))
    secret = secret_paths(repo, fork, head)
    hidden = sorted(name for name in set(changed) if name in secret)
    # Often bigger than everything else together. They are in the copy.
    locks = sorted(name for name in set(changed) - secret if name.rpartition("/")[2] in LOCK_FILES)
    excludes = [f":(top,exclude,literal){name}" for name in hidden + locks]
    parts = [git(repo, "diff", *options, fork, head, "--", ".", *excludes, literal=False)]
    if hidden:
        parts.append(os.fsencode("改动里还有密钥或环境文件，内容不给看，请判断该不该提交：" + "、".join(hidden) + "\n"))
    if locks:
        parts.append(os.fsencode("改动里还有依赖锁文件，太长没贴，要看请打开：" + "、".join(locks) + "\n"))
    return b"".join(parts).decode("utf-8", "replace")


def work_patch(repo):
    """Everything a failed attempt left in the worktree (tracked and untracked) as one binary patch.

    A temporary index keeps the real index untouched; `git apply --index` of the
    result on a clean checkout of HEAD brings the work back.
    """
    diff = ("diff", "--cached", "--binary", "--no-color", "--no-ext-diff", "--no-textconv",
            "--src-prefix=a/", "--dst-prefix=b/", "HEAD", "--")
    staged = git(repo, *diff)
    env = {k: os.environ[k] for k in ("PATH", "HOME", "LANG", "LC_ALL", "XDG_CONFIG_HOME",
                                      "GIT_CONFIG_NOSYSTEM") if k in os.environ}
    with tempfile.TemporaryDirectory(prefix="ai-crew-wip-") as tmp:
        env["GIT_INDEX_FILE"] = str(Path(tmp, "index"))

        def run(*argv):
            return subprocess.run(["git", "--no-pager", "--no-optional-locks", "--no-replace-objects", "-c", "core.hooksPath=/dev/null",
                                   "-c", "core.fsmonitor=false", *argv], cwd=repo, env=env,
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=True).stdout
        run("read-tree", git(repo, "write-tree").decode().strip())
        run("add", "-A", "--", ".")
        work = run(*diff)
    return work, staged


def keep_failed_work(repo, output, number, person, output_dir):
    # A long attempt that hits a quota can leave real work behind. Keep it next to
    # the output before the worktree is restored for the next candidate.
    path = saved = Path(f"{output}.wip-{number}.patch")
    work, staged = work_patch(repo)
    if work and staged and staged != work:
        index = Path(f"{output}.wip-{number}.index.patch")
        publish(index, staged, output_dir)
        saved = f"{path}（暂存区另存 {index}）"
    publish(path, work or staged, output_dir)
    if person is None:
        return f"手动做了一半的改动已存到 {saved}。接着用时，提交说明里要写实际用的型号"
    author = f"{person.engine}/{person.model}"
    return f"{author} 失败前的改动已存到 {saved}。谁拿它接着做，提交时要补 Implemented-By: {author}"


def rule_path(name):
    name = name.casefold()
    parts = name.split("/")
    return (bool((AGENT_FILES | RULE_FILES).intersection(parts)) or ".github" in parts
            or name.startswith("tables/") and name.endswith(".md")
            or any(name == p or name.startswith(p + "/") for p in PROTECTED))


def test_file(name):
    return bool({"test", "tests", "__tests__", "spec"}.intersection(name.casefold().split("/")[:-1])) or test_name(name)


def test_name(name):
    name = name.rpartition("/")[2]
    stem, _, suffix = name.rpartition(".")
    if suffix.casefold() in {"java", "kt", "groovy", "scala", "cs", "php", "swift"}:
        # Whole words only: Testimonial and Contest are not tests.
        return re.fullmatch(r"[Tt]est(?:s|[Cc]ase)?(?![a-z]).*|.*(?:Tests?|TestCase|Spec)|"
                            r".*[^A-Za-z](?:tests?|testcase|spec)", stem) is not None
    return re.fullmatch(r"conftest\.py|test_.*\.py|.*_test\.(?:py|go|rb|rs|dart)|.*_spec\.rb|"
                        r".*\.(?:test|spec)\.[cm]?[jt]sx?", name.casefold()) is not None


def env_path(name):
    return any(part.startswith(".env") for part in name.casefold().split("/"))


def submodules(listing):
    found = {}
    for entry in listing.split(b"\0"):
        meta, _, name = entry.partition(b"\t")
        if meta.startswith(b"160000 "):
            # ls-tree prints "mode commit oid", ls-files "mode oid stage".
            found[name] = next(part for part in meta.split()[1:] if part != b"commit")
    return found


def ignored_paths(repo):
    """Ignored files, and ignored directories with a trailing slash. Assumes a clean worktree."""
    entries = paths(git(repo, "status", "--porcelain=v1", "-z", "--untracked-files=all", "--ignored=matching"))
    return [entry[3:] for entry in entries if entry.startswith("!! ")]


def check_private(repo, ignored):
    """Refuse to save and clean up files that were ignored when the job began, such as keys and local notes."""
    ignored = {path.casefold() for path in ignored}  # a Mac does not tell upper case from lower
    for revs, untracked in [(("--cached", "HEAD"), False), ((), True)]:
        for change in changes(repo, *revs, untracked=untracked):
            for name in (change.old, change.path):
                folded = name.casefold()
                if folded.rsplit("/", 1)[-1] == ".gitignore":
                    raise BoundaryError(f"{name} 被改过，本来不该存的文件可能会被一起存下再删掉。请先把它改回派活时的样子")
                parents = {f"{parent}/" for parent in PurePosixPath(folded).parents}
                if env_path(name) or folded in ignored or ignored & parents:
                    raise BoundaryError(f"{name} 可能是密钥或本地资料，不能存下再删掉。请先把它移出暂存区或挪走，"
                                        "忽略规则改过的也改回去")


def check_changes(repo, danger, risky, allow_tests):
    # Git does not look inside another repository, so nothing in it can be checked.
    known = submodules(git(repo, "ls-tree", "-r", "-z", "HEAD"))
    if submodules(git(repo, "ls-files", "--stage", "-z")) != known:
        raise BoundaryError("新增或改动了子仓库")
    for revs, untracked in [(("--cached", "HEAD"), False), ((), True)]:
        for change in changes(repo, *revs, untracked=untracked):
            for name in (change.old, change.path):
                if name.endswith("/") or os.fsencode(name) in known:
                    raise BoundaryError(f"新增或改动了子仓库 {name!r}")
                if env_path(name) or rule_path(name) or matches(name, danger["tests"]):
                    raise BoundaryError(f"动了受保护的文件 {name!r}")
                if not risky and matches(name, danger["code"]):
                    raise BoundaryError(f"这次按普通任务派活，却改了危险代码 {name!r}")
                if not allow_tests and test_file(name) and git(repo, "ls-tree", "HEAD", "--", name):
                    raise BoundaryError(f"改了已有测试 {name!r}")
    from . import skips
    if findings := skips.check_worktree(repo):
        raise BoundaryError(skips.format_findings(findings))


def ignored_state(repo, review):
    # Only compare metadata: ignored environment files may contain credentials.
    # Only these names: dependency and cache directories are large and change all the time.
    specs = [":(glob,icase)**/.env*", ":(glob,icase)**/.env*/**"]
    if not review:
        # The lead may update its own notes during a review, which runs on a copy.
        for name in sorted(AGENT_FILES | RULE_FILES | {"claude.local.md"}):
            specs += [f":(glob,icase){name}", f":(glob,icase){name}/**"]
    state = {}
    for name in paths(git(repo, "ls-files", "-z", "--others", "--ignored", "--exclude-standard", "--", *specs,
                          literal=False)):
        try:
            info = (repo / name).lstat()
        except FileNotFoundError:
            continue
        # Git lists an embedded repository as one directory. Its appearance counts; its
        # times do not, because it may be a worktree someone else is using.
        state[name] = "directory" if stat.S_ISDIR(info.st_mode) else (
            info.st_dev, info.st_ino, info.st_mode, info.st_size, info.st_ctime_ns)
    return state


def hidden_index(repo):
    # Git deliberately omits assume-unchanged and skip-worktree entries from diff/status.
    return any(entry[:1] != b"H" for entry in git(repo, "ls-files", "-v", "-z").split(b"\0") if entry)
