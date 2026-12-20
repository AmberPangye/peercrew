from dataclasses import dataclass, field
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat

from .errors import classify
from .private import private_paths
from .process_io import (BoundaryError, EngineMissing, EVENT_CAP, OutputLimit, SCRATCH_CAP,
                         capture, read_result)

BUILTINS = {"claude", "codex", "antigravity", "grok"}
# "search" only looks things up on the web: no files, no commands, no connected accounts.
# An engine is listed here after a real run showed that it cannot read a local file.
SEARCHERS = {"claude", "codex", "antigravity", "grok"}
SEALED_REVIEWERS = {"claude", "codex", "grok"}
SEARCH_VENDORS = {
    "claude": {"anthropic"},
    "codex": {"openai"},
    "antigravity": {"google", "anthropic", "openai"},
    "grok": {"xai"},
}
# An unknown name makes codex stop, so a version that renames one cannot quietly keep the tool.
CODEX_OFF = ("shell_tool unified_exec view_image apps plugins hooks multi_agent browser_use computer_use "
             "image_generation").split()
SEARCH_PROMPT_CAP = AGY_PROMPT_CAP = 100000  # agy has to read a longer prompt from a file
AGY_STDOUT_CAP = 8192
AGY_DENY_READ = ["~/.ssh", "~/.aws", "~/.gnupg", "~/.config/gh", "~/.config/gcloud", "~/.gemini",
                 "~/.codex", "~/.claude", "~/.grok", "~/.docker", "~/.bashrc", "~/.profile",
                 "~/.netrc", "~/.git-credentials", "/proc"]
PRIVATE_LIMIT = 300
PRIVATE_BYTES = 30_000  # engines take up to three rules per path, all in one argument of at most 128 KB
UNSAFE_GLOB = re.compile(r"[\r\n*?\[\]{}\\]")
UNSAFE_GROK = re.compile(r"""[(),'"\r\n*?\[\]{}\\]""")


class PrivatePathError(Exception):
    pass


@dataclass(frozen=True)
class Candidate:
    engine: str
    model: str
    effort: str


def _private_targets(engine, paths):
    targets = list(dict.fromkeys(Path(os.path.abspath(p)) for p in paths))
    if len(targets) > PRIVATE_LIMIT or sum(len(os.fsencode(path)) for path in targets) > PRIVATE_BYTES:
        raise PrivatePathError(f"密钥文件太多（{len(targets)} 个），没法保证 {engine} 读不到，跳过")
    unsafe = UNSAFE_GROK if engine == "grok" else UNSAFE_GLOB
    for path in targets:
        if unsafe.search(str(path)):
            raise PrivatePathError(f"{engine} 认不了这个密钥文件的路径，没法保证它读不到，跳过：{path}")
    return targets


def command(person, mode, cwd, prompt, result, commands, private=()):
    """`mode` is "write", "read" (a review), "search", or "sealed" (the prompt is the whole task)."""
    engine, model, effort = person.engine, person.model, person.effort
    if (mode == "search" and engine not in SEARCHERS) or (mode == "sealed" and engine not in SEALED_REVIEWERS):
        raise ValueError(f"{engine} 还不能在不读文件的情况下派活")
    read, search, sealed = mode == "read", mode == "search", mode == "sealed"
    if engine in {"codex", "grok"} and effort == "max":
        effort = "xhigh"
    shell_rules = [f"Bash({prefix}:*)" for prefix in commands]
    if engine not in BUILTINS:
        return [engine]
    if engine == "grok":
        argv = ["grok", "--prompt-file", str(prompt), "-m", model, "--output-format", "json",
                "--no-memory", "--cwd", str(cwd), "--permission-mode", "dontAsk"]  # others cancel the run on the first question
        tools = [] if sealed else ["WebSearch", "WebFetch"] if search else ["Read", "Grep", "Glob"]
        if mode != "write":
            argv += ["--tools", ",".join(tools)]
        for rule in tools:
            argv += ["--allow", rule]
        if sealed:
            argv += ["--disable-web-search"]
            for rule in ("Read", "Grep", "Glob", "Edit", "Write", "Bash", "WebSearch", "WebFetch"):
                argv += ["--deny", rule]
        if effort:
            argv += ["--reasoning-effort", effort]
        # The account may be connected to outside services (mail, cloud drives).
        for rule in ("MCPTool", "mcp__*"):
            argv += ["--deny", rule]
        if not search and private:
            for path in _private_targets(engine, private):
                spec = f"{path}/**" if path.is_dir() else str(path)
                for tool in ("Read", "Grep", "Edit"):
                    argv += ["--deny", f"{tool}({spec})"]
        if mode == "write":
            for rule in ["Edit", "Write", *shell_rules]:
                argv += ["--allow", rule]
        return argv
    if engine == "codex":
        argv = ["codex", "exec", "-m", model, "--json"]
        locked = search or sealed  # read-only still lets the model open every file it can name
        if not locked:
            if private:
                fs = ",".join(f'{json.dumps(str(p), ensure_ascii=False)}="deny"'
                              for p in _private_targets(engine, private))
                argv += ["-c", 'default_permissions="crew"',
                         "-c", f'permissions.crew.extends="{":read-only" if read else ":workspace"}"',
                         "-c", f"permissions.crew.filesystem={{{fs}}}"]
            else:
                argv += ["--sandbox", "read-only" if read else "workspace-write"]
        argv += ["--ephemeral", "-o", str(result)]
        if locked:
            argv += ["-c", 'default_permissions="web"', "-c", 'permissions.web.filesystem={":minimal"="read"}']
            argv += ["--skip-git-repo-check", "--ignore-user-config", "--ignore-rules"]
            argv += ["-c", 'web_search="live"' if search else 'web_search="disabled"']
            for feature in CODEX_OFF:
                argv += ["--disable", feature]
        if effort:
            argv += ["-c", f'model_reasoning_effort="{effort}"']
        return [*argv, "-"]
    if engine == "antigravity":
        # agy ends the whole run at the first read it would have to ask about, such as .git or
        # the home folder. A path that is denied outright only fails that one read.
        soft = [str(cwd / ".git")] + [str(home) for home in [Path.home()] if not cwd.is_relative_to(home)]
        denies = ["command(*)", *(f"read_file({s})" for s in AGY_DENY_READ + soft)]
        write_denies = []
        if not search and private:
            for path in _private_targets(engine, private):
                denies.append(f"read_file({path})")
                write_denies += [f"write_file({path})", f"edit_file({path})"]
        no_edits = ["write_file(*)", "edit_file(*)", "file(*)"]
        permissions = {
            "write": {"deny": [*denies, *write_denies], "allow": [f"write_file({cwd})", f"edit_file({cwd})"]},
            "read": {"deny": [*no_edits, *denies]},
            "search": {"deny": ["read_file(*)", *no_edits, "command(*)", "mcp(*)"]},
        }[mode]
        argv = ["agy", "--model", model, "--output-format", "json", "--disable-slash-commands",
                "--settings", json.dumps({"permissions": permissions}, ensure_ascii=False)]
        if effort and not re.search(r"-(low|medium|high|xhigh|max)$", model):
            argv += ["--effort", effort]
        value = prompt.read_text(encoding="utf-8") if prompt.stat().st_size <= AGY_PROMPT_CAP else f"Read the full task in {prompt}"
        return [*argv, "-p=" + value]
    argv = ["claude", "-p", "--model", model, "--permission-mode", "acceptEdits" if mode == "write" else "dontAsk",
            "--output-format", "json"]
    if search or sealed:
        # --safe-mode also drops CLAUDE.md, skills and plugins, which may hold personal notes.
        tools = "" if sealed else "WebSearch,WebFetch"
        argv += ["--safe-mode", "--restricted", "--strict-mcp-config", "--tools", tools, "--allowedTools", tools]
    elif read:
        # --restricted ignores user/project/local settings (so no hooks from the
        # copy run) and drops command-running tools; --settings still applies.
        argv += ["--restricted", "--strict-mcp-config", "--tools", "Read,Grep,Glob",
                 "--allowedTools", "Read,Grep,Glob"]
    else:
        argv += ["--allowedTools", ",".join(["Read", "Grep", "Glob", "Edit", "Write", *shell_rules])]
    if not search and not sealed and private:
        deny = []
        for path in _private_targets(engine, private):
            # A leading // tells Claude Code the path is absolute on the filesystem.
            spec = f"/{path}/**" if path.is_dir() else f"/{path}"
            deny += [f"Read({spec})", f"Edit({spec})"]
        argv += ["--settings", json.dumps({"permissions": {"deny": deny}}, ensure_ascii=False)]
    if effort:
        argv += ["--effort", effort]
    return argv


@dataclass
class Result:
    kind: str
    text: str = ""
    diagnostic: str = ""
    tokens: dict = field(default_factory=dict)
    source: str | None = None


def token_counts(engine, data):
    if not isinstance(data, dict):
        return {}
    def count(*keys):
        for k in keys:
            value = data.get(k)
            if type(value) is int and value >= 0:
                return value
    fresh = count("input_tokens", "prompt_tokens")
    # Claude reports tokens written to the prompt cache separately; they are new input.
    created = count("cache_creation_input_tokens")
    if created is not None:
        fresh = (fresh or 0) + created
    cached = count("cache_read_input_tokens", "cached_input_tokens", "cache_read_tokens",
                   "cached_tokens")
    if cached is None and isinstance(data.get("prompt_tokens_details"), dict):
        value = data["prompt_tokens_details"].get("cached_tokens")
        cached = value if type(value) is int and value >= 0 else None
    if engine == "codex" or "prompt_tokens" in data:
        fresh = max(0, fresh - (cached or 0)) if fresh is not None else None
    return {"tokens_in": fresh, "tokens_cached": cached, "tokens_out": count("output_tokens", "completion_tokens")}


def decode(engine, rc, stdout, diagnostic, text):
    # Failures are classified from stderr, error events and error fields only.
    # The model's normal reply (`text`) is scanned only when the engine's own JSON
    # marks it as an error message (is_error, or agy status != SUCCESS).
    failed = rc != 0
    error_text = False
    tokens = {}
    if engine not in BUILTINS:
        text = stdout
    elif engine == "codex":
        totals = {}
        for line in stdout.splitlines():
            try:
                event = json.loads(line)
            except (ValueError, RecursionError):
                continue
            if not isinstance(event, dict):
                continue
            kind = event.get("type")
            if kind == "turn.completed":
                values = token_counts(engine, event.get("usage"))
                if values.get("tokens_in") is not None and values.get("tokens_out") is not None:
                    for k, v in values.items():
                        if v is not None:
                            totals[k] = totals.get(k, 0) + v
            if kind in {"error", "turn.failed"}:
                failed |= kind == "turn.failed"
                error = event if kind == "error" else event.get("error")
                if isinstance(error, dict) and isinstance(error.get("message"), str):
                    diagnostic += "\n" + error["message"]
        tokens = totals
    else:
        try:
            data = json.loads(stdout) if stdout.strip() else {}
        except (ValueError, RecursionError):
            data = {}
            failed = True
            # agy may print its error as plain text on stdout; keep only the tail.
            diagnostic += "\n" + (stdout[-AGY_STDOUT_CAP:] if engine == "antigravity" else stdout)
        if not isinstance(data, dict):
            data, failed = {}, True
        tokens = token_counts(engine, data.get("usage"))
        if engine == "antigravity":
            error_text = bool(data) and data.get("status") != "SUCCESS"
            failed |= error_text
            text = data.get("response")
        else:
            error_text = data.get("is_error") is True
            failed |= error_text
            if engine == "grok" and data:
                failed |= data.get("is_error") is not False or data.get("subtype") != "success"
            text = data.get("result")
        if isinstance(data.get("message"), str) and (failed or data.get("type") == "error"):
            diagnostic += "\n" + data["message"]
        if data.get("error") or data.get("errors"):
            diagnostic += "\n" + json.dumps(data.get("error") or data["errors"], ensure_ascii=False)
        if not isinstance(text, str):
            text = ""
    kind = "fail" if failed else "ok" if text.strip() else "empty"
    if kind != "ok":
        probe = diagnostic + ("\n" + text if error_text else "")
        kind = classify(probe) or kind
        # The partial reply is still kept for the lead in <output>.stderr.
        diagnostic = (diagnostic + "\n" + text).strip()
        text = ""
    return Result(kind, text, diagnostic, tokens)


def clean_env(repo):
    sensitive = {"SSH_AUTH_SOCK", "BASH_ENV", "ENV", "PYTHONPATH", "PYTHONHOME", "ZDOTDIR",
                 "NODE_OPTIONS", "RUBYOPT", "PERL5OPT", "CDPATH"}
    env = {k: v for k, v in os.environ.items()
           if k.upper() not in sensitive
           and not k.upper().startswith(("GIT_", "GH_", "GITHUB_", "LD_", "DYLD_", "CREW_"))
           and not re.search(r"TOKEN|SECRET|PASSWORD|PASSWD|CREDENTIAL|COOKIE|KEY|AUTH", k, re.I)}
    env["PATH"] = os.pathsep.join(p for p in os.get_exec_path(env)
                                  if os.path.isabs(p) and not (repo and Path(p).resolve().is_relative_to(repo)))
    return env


def executable(engine, program, repo, env):
    if engine in BUILTINS:
        found = shutil.which(program, path=env["PATH"])
        if not found:
            raise EngineMissing(f"找不到 {program} 程序")
        path = Path(found)
    else:
        config = Path(env.get("XDG_CONFIG_HOME") or Path.home() / ".config")
        path = config / "ai-crew/engines" / engine
    target = path.resolve()
    if repo and (path.absolute().is_relative_to(repo) or target.is_relative_to(repo)):
        raise EngineMissing(f"{engine} 的程序在仓库里，请装在仓库外")
    try:
        info = target.stat()
    except FileNotFoundError as exc:
        raise EngineMissing(f"找不到接入程序 {path}") from exc
    if not stat.S_ISREG(info.st_mode) or not os.access(target, os.X_OK):
        raise EngineMissing(f"{path} 不是可执行的普通文件")
    if engine not in BUILTINS and (info.st_uid != os.getuid() or info.st_mode & 0o022
                                   or info.st_nlink != 1):
        raise EngineMissing(f"{path} 必须归本人所有、只有本人能写，且没有硬链接")
    return str(target)


def source_fingerprint(target, env):
    home = str(Path(env.get("HOME") or Path.home()).resolve())
    xdg = str(Path(env.get("XDG_CONFIG_HOME") or Path(home) / ".config").resolve())
    return hashlib.sha256(f"{target}\0{home}\0{xdg}".encode()).hexdigest()[:16]


def source_id(pool, repo=None):
    """Identify the resolved executable and config home for `pool`, or None if missing."""
    if pool == "manual":
        return None
    env = clean_env(repo)
    program = {"antigravity": "agy"}.get(pool, pool)
    try:
        target = executable(pool, program, repo, env)
    except EngineMissing:
        return None
    return source_fingerprint(target, env)


def run_engine(person, mode, cwd, scratch, prompt, commands, timeout, repo, check_stop):
    pf, output = scratch / "prompt.md", scratch / "result"
    pf.write_text(prompt, encoding="utf-8")
    output.touch(mode=0o600)
    hidden = () if mode in {"search", "sealed"} or person.engine not in BUILTINS else private_paths(repo)
    try:
        argv = command(person, mode, cwd, pf, output, commands, hidden)
    except PrivatePathError as exc:
        return Result("skipped", diagnostic=str(exc))
    env = clean_env(repo)
    env["CREW_CHILD"] = "1"
    src = None
    try:
        argv[0] = executable(person.engine, argv[0], repo, env)
        src = source_fingerprint(argv[0], env)
        if person.engine not in BUILTINS:
            env.update(CREW_MODEL=person.model, CREW_EFFORT=person.effort,
                       CREW_MODE=mode, CREW_USAGE_FILE=str(scratch / "usage"))
        with pf.open("rb") as stdin:
            original = os.fstat(stdin.fileno())
            try:
                rc, raw, err = capture(argv, cwd, env, stdin, timeout,
                                       EVENT_CAP if person.engine == "codex" else SCRATCH_CAP, check_stop)
            finally:
                # Deleting or replacing the prompt is tampering, never "engine not found".
                try:
                    info = pf.lstat()
                except OSError as exc:
                    raise BoundaryError("引擎的提示文件被删除或替换") from exc
                if (not os.path.samestat(info, original) or info.st_nlink != 1
                        or info.st_ctime_ns != original.st_ctime_ns):
                    raise BoundaryError("引擎的提示文件被改动")
        text = ""
        if person.engine == "codex":
            try:
                text = read_result(scratch, "result")
            except OSError as exc:
                raise BoundaryError("无法安全读取引擎输出") from exc
        result = decode(person.engine, rc, raw.decode(errors="replace"), err.decode(errors="replace"), text)
        result.source = src
        if person.engine not in BUILTINS and os.path.lexists(scratch / "usage"):
            # Optional statistics: a bad file must not hide the real result.
            try:
                data = json.loads(read_result(scratch, "usage"))
                result.tokens = token_counts(person.engine, data)
                for key in ("tokens_in", "tokens_out", "tokens_cached"):
                    if type(data.get(key)) is int and data[key] >= 0:
                        result.tokens[key] = data[key]
            except (ValueError, AttributeError, RecursionError, OSError):
                result.diagnostic = (result.diagnostic + "\n接入程序写出的 token 统计不是有效的 JSON 对象").strip()
    except TimeoutError:
        return Result("timeout", diagnostic="引擎运行超时", source=src)
    except OutputLimit:
        return Result("fail", diagnostic="引擎输出超过大小上限", source=src)
    except EngineMissing as exc:
        return Result("missing", diagnostic=str(exc) or "找不到引擎程序")
    return result
