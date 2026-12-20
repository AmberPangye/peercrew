#!/usr/bin/env python3
"""会话里当场拦住危险操作：读密钥、打印环境变量、绕过检查、强推、自己点合并。

各家 AI 工具的 PreToolUse 钩子都调这一份：guard.py session（Claude Code、Codex、Qwen Code）或 guard.py antigravity。
防的是手滑，不是完整的边界。要能在 Mac 自带的 Python 3.9 上跑。
"""
from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
import sys


SECRET = "这会碰到密钥或命令历史，不许读写。需要的话请用户自己来。"
ENV = "这会把环境变量打印出来，里面可能有密钥。"
BYPASS = "这会绕过 git 的检查，不许。检查不过就修好再来。"
PUSH = "不许强推，也不许直接推 main。请推到分支，开合并请求。"
DOWNLOAD = "不许把下载的东西直接运行。请用户自己在终端里跑。"
MERGE = "不许直接合并。请用 scripts/crew-cli.py merge；它说要用户合并的，把链接给用户。"

HOME_DIRS = (".ai-crew-handoff", ".config/gh", ".ssh", ".aws", ".config/gcloud")
HOME_FILES = {".git-credentials", ".netrc", ".docker/config.json", ".codex/auth.json",
              ".claude/.credentials.json", ".grok/auth.json", ".grok/unified-install-secret"}


def check_path(path: str, cwd: str) -> str | None:
    home = os.path.expanduser("~")
    path = re.sub(r"^\$(?:HOME|\{HOME\})(?=/|$)", lambda _: home, path)
    path = os.path.join(cwd, os.path.expanduser(path))
    # Check both names: a protected filename can itself be a link to an ordinary name.
    for target, base in ((os.path.normpath(path), home),
                         (os.path.realpath(path), os.path.realpath(home))):
        name = os.path.basename(target).lower()  # on a Mac, .ENV opens .env
        rel = os.path.relpath(target, base).lower()
        if (rel in HOME_FILES or re.fullmatch(r"\.grok/auth\.json\.[^/]*", rel)
                or any(rel == d or rel.startswith(d + "/") for d in HOME_DIRS)):
            return SECRET
        if name.endswith((".example", ".sample", ".template")):
            continue
        if (name in (".env*", ".envrc", ".npmrc", ".pypirc")
                or name.startswith((".env.", "id_rsa", "id_ed25519"))
                or name.endswith((".env", ".pem", ".key")) or re.fullmatch(r"\..*_history", name)):
            return SECRET
    return None


ASSIGNMENT = re.compile(r"^[A-Za-z_]\w*=")


def _env_command(words, i):
    """Find env's command, leaving unknown options for the caller to allow."""
    while i < len(words):
        arg = words[i]
        if arg == "--":
            i += 1
            break
        if arg in ("-i", "-0", "--ignore-environment", "--null"):
            i += 1
        elif arg in ("-u", "--unset", "-C", "--chdir") and i + 1 < len(words):
            i += 2
        elif arg.startswith(("--unset=", "--chdir=")) or re.fullmatch(r"-[uC].+", arg):
            i += 1
        else:
            break
    while i < len(words) and ASSIGNMENT.match(words[i]):
        i += 1
    return i


def _program(words):
    i = 0
    while i < len(words):
        word = words[i]
        name = os.path.basename(word)
        i += 1
        if ASSIGNMENT.match(word):
            continue
        if name == "env":
            i = _env_command(words, i)
            if i == len(words) or words[i].startswith("-"):
                return name, words[i:]
            continue
        if name in ("sudo", "command"):
            if name == "sudo":
                while i < len(words):
                    if words[i] in ("-u", "-g", "--user", "--group"):
                        i += 2
                    elif words[i] in ("-n", "-E", "-H", "-S"):
                        i += 1
                    else:
                        break
            if name == "command" and words[i:i + 1] == ["-p"]:
                i += 1
            if words[i:i + 1] == ["--"]:
                i += 1
            if i < len(words) and not words[i].startswith("-"):
                continue
        return name, words[i:]
    return "", []


def _secret_argument(word, cwd):
    _, sep, value = word.partition("=")
    return check_path(word, cwd) or (check_path(value, cwd) if sep else None)


# Only omit values whose role as text is known. Other option values (e.g.
# commit -F and grep -f) still need path checks, even when attached to the flag.
TEXT_OPTIONS = {
    "git commit": ("-m", "--message"),
    "git log": ("-S", "-G", "--grep"),
    "grep": ("-e", "--regexp"),
    "pytest": ("-k",),
    "gh": ("-t", "--title", "-b", "--body", "-n", "--notes"),
}
PUSH_VALUE_OPTIONS = ("-o", "--push-option", "--receive-pack", "--exec", "--repo")
OTHER_VALUE_OPTIONS = {
    "git commit": ("-F", "--file", "-t", "--template", "-C", "-c"),
    "git push": PUSH_VALUE_OPTIONS,
    "grep": ("-f", "--file", "-A", "-B", "-C", "--after-context", "--before-context", "--context"),
}
# Stop a short option cluster at its first value. For example, -anm includes
# -n, while the n in -amn belongs to the message.
SHORT_VALUE_FLAG = {
    "git commit": re.compile(r"^(-[A-Za-z]*?)([mFCctuS])"),
    "git log": re.compile(r"^(-)([SG])"),
    "grep": re.compile(r"^(-[ivnHhlwFxEGrsqabcILo0]*)([efABC])"),
    "pytest": re.compile(r"^(-)(k)"),
}


def _arguments(command, args):
    """Yield (is_option, word) for flags and potential paths, omitting known text."""
    pattern_pending = command in ("grep", "rg", "git grep")
    family = "grep" if pattern_pending else command
    text_options = TEXT_OPTIONS.get(family, ())
    value_options = OTHER_VALUE_OPTIONS.get(family, ())
    short_flag = SHORT_VALUE_FLAG.get(family)
    options = True
    first_operand = None
    it = iter(args)
    for arg in it:
        if options and arg == "--":
            options = False
            continue
        if not options or not arg.startswith("-") or arg == "-":
            if pattern_pending and first_operand is None:
                # A later -e/-f can turn even the first operand into a filename.
                first_operand = arg
            else:
                yield False, arg
            continue

        option, sep, value = arg.partition("=")
        if short_flag and (match := short_flag.match(arg)):
            prefix, flag = match.groups()
            option = "-" + flag
            value = arg[match.end():]
            sep = bool(value)
            if prefix != "-":
                yield True, prefix
            # Commit -u/-S take optional attached values, never the next word.
            if family == "git commit" and flag in ("u", "S"):
                if value:
                    yield False, value
                continue

        if family == "grep" and option in ("-e", "--regexp", "-f", "--file"):
            pattern_pending = False
        if command == "rg" and option == "--files":
            pattern_pending = False
        if option in text_options or option in value_options:
            if not sep:
                value = next(it, "")
            if option in value_options:
                yield False, value
        else:
            yield True, arg
    if first_operand is not None and not pattern_pending:
        yield False, first_operand


def _branch(options, cwd):
    try:
        return subprocess.run(["git", *options, "symbolic-ref", "--short", "HEAD"], cwd=cwd, timeout=5,
                              stdin=subprocess.DEVNULL, capture_output=True, text=True).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ""


def _gh(args):
    words = [a for before, a in zip(["", *args], args) if not a.startswith("-") and before not in ("-R", "--repo")]
    if words[:2] == ["auth", "token"] or (words[:2] == ["auth", "status"] and any(
            re.match(r"-[a-z]*t|--show-token", a) for a in args)):
        return SECRET
    if words[:2] == ["pr", "merge"] or (words[:1] == ["api"] and any(
            re.search(r"pulls/[^/]+/merge\b|\bmerges$|mergePullRequest|enablePullRequestAutoMerge", a) for a in args)):
        return MERGE
    return None


def _git(args, cwd):
    i = 0
    while i < len(args) and args[i].startswith("-"):
        option = args[i]
        i += 1
        if option in ("-C", "-c", "--git-dir", "--work-tree", "--namespace"):
            value = args[i] if i < len(args) else ""
            i += 1
        else:
            value = option[2:]
        if option.startswith("-c") and re.match(r"(?:core\.hookspath|alias\.[^=]+)=", value, re.I):
            return BYPASS
    sub = args[i] if i < len(args) else ""
    rest = args[i + 1:]
    if any(_secret_argument(a, cwd) for a in args[:i + 1]):
        return SECRET
    for option, arg in _arguments("git " + sub, rest):
        if option and arg in ("--no-verify", "--no-gpg-sign"):
            return BYPASS
        if sub == "commit" and option and re.match(r"^-[A-Za-z]*n", arg):
            return BYPASS
        if _secret_argument(arg, cwd):
            return SECRET
    if sub == "config" and any(a.lower() == "core.hookspath" for a in rest):
        return BYPASS
    if sub == "push":
        positional = []
        has_repo_option = False
        it = iter(rest)
        options = True
        for a in it:
            if options and a == "--":
                options = False
            elif options and a.startswith("--repo="):
                has_repo_option = True
            elif options and a in PUSH_VALUE_OPTIONS:
                has_repo_option |= a == "--repo"
                next(it, None)
            elif options and a.startswith("-"):
                if (a in ("--force", "--force-with-lease", "--mirror", "--all", "--branches") or a.startswith("--force-with-lease=")
                        or re.match(r"^-[quvnd4if6]*f", a)):
                    return PUSH
            else:
                positional.append(a)
        refs = positional if has_repo_option else positional[1:]
        if ("HEAD" in refs or not refs and "--tags" not in rest) and _branch(args[:i], cwd) == "main":
            return PUSH
        for ref in refs:
            if ref.startswith("+") or ref.rsplit(":", 1)[-1] in ("main", "refs/heads/main"):
                return PUSH
    return None


# Keep quoted text and substitutions together. Only unquoted operators split commands.
SUBSTITUTION = re.compile(r"""[<$]\((?:[^()'"\\]|\\.|'[^']*'|"(?:[^"\\]|\\.)*")*\)|`(?:[^`\\]|\\.)*`""")
OPERATOR = re.compile(r"&&|\|\||[;|&\n]")
FD_DUP = re.compile(r"\d*[<>]&(?:\d+|-)")
REDIRECTION = re.compile(r"&>>?|\d*[<>]+")
SPACE = re.compile(r"[^\S\n]+")


def _tokens(cmd):
    """Leave unquoting to shlex, keeping operators distinct from quoted literals."""
    word = []
    quote = ""
    i = 0
    while i < len(cmd):
        char = cmd[i]
        if char == "\\" and quote != "'":
            pair = cmd[i:i + 2]
            if pair != "\\\n":
                word.append(pair)
            i += 2
            continue
        if char in ("'", '"') and (not quote or quote == char):
            quote = "" if quote else char
        elif quote != "'" and (not quote or char != "<") and (sub := SUBSTITUTION.match(cmd, i)):
            start = i + (1 if char == "`" else 2)
            end = sub.end()
            whole_word = not word and (end == len(cmd) or cmd[end].isspace() or cmd[end] in ";&|<>")
            kind = "process_sub" if char == "<" and whole_word else "sub"
            yield kind, cmd[start:end - 1]
            word.append("SUBSTITUTION")
            i = end
            continue
        elif not quote:
            if char == "#" and not word:
                i = cmd.find("\n", i)
                if i < 0:
                    break
                continue
            can_redirect = not word or char in "<>&"
            dup = FD_DUP.match(cmd, i) if can_redirect else None
            redirect = REDIRECTION.match(cmd, i) if can_redirect else None
            op = OPERATOR.match(cmd, i)
            if match := dup or redirect or op or SPACE.match(cmd, i):
                if word:
                    yield "word", shlex.split("".join(word))[0]
                    word.clear()
                if not dup and (redirect or op):
                    yield "redirect" if redirect else "op", match[0]
                i = match.end()
                continue
        word.append(char)
        i += 1
    if word:
        yield "word", shlex.split("".join(word))[0]


def _check_program(name, args, downloaded, cwd, depth):
    if downloaded and re.fullmatch(r"sh|bash|zsh|eval|python|python3[\w.\-]*", name):
        # `curl … | python3 -m json.tool` only reads the download as data.
        if not (downloaded == "pipe" and name.startswith("python") and args[:1] in (["-m"], ["-c"])):
            return DOWNLOAD
    if (name == "printenv" or (not args and name in ("env", "set", "export", "declare", "typeset"))
            or (name == "export" and "-p" in args)
            or (name in ("declare", "typeset") and any(re.fullmatch(r"-[a-zA-Z]*[xp][a-zA-Z]*", a) for a in args))
            or (name == "compgen" and any(re.match(r"^-[abcdefgjksuv]*[ev]", a) for a in args))):
        return ENV
    if name == "git":
        return _git(args, cwd)
    if name == "gh" and (reason := _gh(args)):
        return reason
    if depth and name in ("bash", "sh", "zsh"):
        for i, (flag, body) in enumerate(zip(args, args[1:])):
            if re.fullmatch(r"-[a-zA-Z]*c[a-zA-Z]*", flag):
                if reason := _scan(body, cwd, depth - 1)[0]:
                    return reason
                # The body has been checked as shell code, including path operands.
                args = args[:i + 1] + args[i + 2:]
                break
    if any(_secret_argument(a, cwd) for _, a in _arguments(name, args)):
        return SECRET
    return None


HEREDOC = re.compile(r"""^([^\n]*?(?<!<)<<-?[ \t]*(['"\\]?)([A-Za-z_]\w*)['"]?)([^\n]*)\n(.*?)^[ \t]*\3[ \t]*$""", re.S | re.M)
SHELL_LINE = re.compile(r"(?:^|[|;&(])\s*(?:sudo\s+)?(?:ba|z)?sh\b")


def _without_text(cmd):
    """Drop the body of each heredoc: it is text, unless a shell reads it."""
    def replace(match):
        start, quoted, _, rest, body = match.groups()
        if SHELL_LINE.search(start) or SHELL_LINE.search(rest):
            return match[0]
        inside = [] if quoted else [m[0] for m in SUBSTITUTION.finditer(body) if m[0][0] != "<"]
        return " ".join([start + rest, *inside])
    return HEREDOC.sub(replace, cmd)


def _scan(cmd, cwd, depth=2):
    try:
        tokens = list(_tokens(cmd))
    except ValueError:
        # Unbalanced quotes: still check recognizable words and operators.
        tokens = [("op" if t in (";", "&&", "||", "|", "\n") else
                   "redirect" if t in ("<", ">") else "word", t)
                  for t in re.findall(r"""&&|\|\||[;|\n<>]|[^\s;|<>"']+""", cmd)]

    words = []
    redirect = downloaded = False
    name = ""
    for kind, value in [*tokens, ("op", ";")]:
        if kind in ("sub", "process_sub"):
            if depth:
                reason, source = _scan(value, cwd, depth - 1)
                if reason:
                    return reason, ""
                if source in ("curl", "wget"):
                    if kind == "process_sub" and not redirect and _program(words) in (("source", []), (".", [])):
                        return DOWNLOAD, source
                    downloaded = "argument"
        elif kind == "redirect":
            redirect = True
        elif kind == "word":
            if redirect:
                if _secret_argument(value, cwd):
                    return SECRET, ""
            else:
                words.append(value)
            redirect = False
        else:
            if not words:
                continue  # trailing separators, or a pipeline continued on a new line
            name, args = _program(words)
            # Wrappers, assignments and the executable itself can also name a file.
            if any(_secret_argument(a, cwd) for a in words[:len(words) - len(args)]):
                return SECRET, name
            if reason := _check_program(name, args, downloaded, cwd, depth):
                return reason, name
            downloaded = "pipe" if value == "|" and name in ("curl", "wget") else False
            words.clear()
            redirect = False
    return None, name


def check_command(cmd, cwd):
    return _scan(_without_text(cmd), cwd)[0]


def session(event):
    given = event["tool_input"]
    cwd = event.get("cwd") or os.getcwd()
    if event["tool_name"] in ("Bash", "run_shell_command"):
        return check_command(given["command"], cwd)
    for key in ("file_path", "notebook_path", "path", "glob"):
        if isinstance(given.get(key), str) and (reason := check_path(given[key], cwd)):
            return reason
    return None


def antigravity(event):
    call = event["toolCall"]
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))  # it runs hooks inside .agents
    if call["name"] == "run_command":
        return check_command(call["args"]["CommandLine"], root)
    if call["name"] in ("read_file", "write_file", "edit_file"):
        return check_path(call["args"]["Path"], root)
    return None


def main(argv):
    tools = {"session": session, "antigravity": antigravity}
    if len(argv) != 1 or argv[0] not in tools:
        print(__doc__, file=sys.stderr)
        return 1
    try:
        reason = tools[argv[0]](json.load(sys.stdin))
    except Exception as e:  # what cannot be checked does not run
        reason = f"守门检查出错了（{type(e).__name__}），先不运行"
    if argv[0] == "antigravity":
        print(json.dumps({"decision": "deny" if reason else "allow", "reason": reason or ""}, ensure_ascii=False))
    elif reason:
        print(reason, file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8")
    sys.exit(main(sys.argv[1:]))
