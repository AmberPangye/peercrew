"""Preview and update only files whose installed contents are known."""
import hashlib
import json
import os
import re
from pathlib import Path
import shutil
import tempfile

from . import guard, install, ledger, manual, tables
from .repo import Repo, markdown

MANIFEST = "scripts/crew/manifest.json"


def digest(data):
    return hashlib.sha256(data).hexdigest()


def kit_files():
    kit = install.KIT
    sources = {f.relative_to(kit).as_posix(): f.relative_to(kit).as_posix()
               for pattern in install.COPIED for f in sorted(kit.glob(pattern))}
    sources.update(install.PLACED)
    files = {}
    for path, source in sources.items():
        content = install.current(kit, source)
        if content is None:
            raise ValueError(f"套件缺少文件 {source}")
        files[path] = content
    return files


def manifest(files):
    body = {path: digest(files[path]) for path in sorted(files)}
    rules = {k: digest(v.encode()) for k, v in install.starters().items() if k in ("AGENTS.md", tables.RULES)}
    lines = {k: sorted({digest(line.encode()) for line in text.splitlines() if line.strip()})
             for k, text in install.starters().items() if k in rules}
    obj = {"format": 1, "files": body, "rules": rules, "rule_lines": lines}
    return (json.dumps(obj, ensure_ascii=False, indent=2) + "\n").encode()


def write(file, data):
    file.parent.mkdir(parents=True, exist_ok=True)
    stream = tempfile.NamedTemporaryFile(dir=file.parent, delete=False)
    draft = Path(stream.name)
    try:
        with stream:
            stream.write(data)
        if file.exists():
            shutil.copymode(file, draft)
        os.replace(draft, file)
    finally:
        draft.unlink(missing_ok=True)


def upgrade(project, apply=False):
    from .dispatch import check_not_child, write_lock
    check_not_child()
    project = Path(project).expanduser().resolve()
    install.check_place(project)
    repo = Repo(project)
    with write_lock(repo):
        if apply:
            manual.refuse_second(ledger.state_dir(), repo.id)
        return plan(repo, apply)


def plan(repo, apply):
    project = repo.root
    raw = install.current(project, MANIFEST)
    if raw is None:
        raise ValueError("旧版没有清单，请人工比对原版、项目版和新版，确认后再安装")
    try:
        data = json.loads(raw)
    except ValueError as exc:
        raise ValueError("套件清单损坏") from exc
    if (not isinstance(data, dict) or type(data.get("format")) is not int or data["format"] != 1
            or not isinstance(data.get("files"), dict)
            or not all(isinstance(v, str) and len(v) == 64 for v in data["files"].values())):
        raise ValueError("套件清单无法识别")
    recorded = data["files"]
    for name, checksum in recorded.items():
        path = Path(name)
        if (not name or path.is_absolute() or path.as_posix() != name or ".." in path.parts
                or any(part.casefold() == ".git" for part in path.parts)
                or not (name in install.PROGRAMS or name in install.PLACED
                        or (path.parent == Path("scripts/crew") and path.suffix == ".py")
                        or (path.parent == Path("templates/岗位") and path.suffix == ".md"))
                or not re.fullmatch("[0-9a-f]{64}", checksum)):
            raise ValueError("套件清单路径或摘要无效，请人工比对")
    previous = data.get("rule_lines", {})
    if not isinstance(previous, dict) or not {"AGENTS.md", tables.RULES} <= previous.keys():
        raise ValueError("旧清单缺少规则行摘要，请先人工比对原版、项目版和新版")
    if (not isinstance(data.get("rules"), dict)
            or any(not isinstance(v, list) or not all(isinstance(x, str) for x in v) for v in previous.values())):
        raise ValueError("套件规则清单损坏")
    tracked = set(repo.git("ls-files", "-z").split("\0"))
    wanted = kit_files()
    target = manifest(wanted)
    print(f"恢复点 {repo.head}，套件 {digest(raw)} → {digest(target)}")
    clashes = []
    changes = {}
    for path, new in wanted.items():
        old = install.current(project, path)
        if old == new and path in tracked and path in recorded:
            continue
        if old is None and path not in recorded:
            print(f"新增 {path}  {digest(new)}")
        elif old is not None and path in tracked and recorded.get(path) == digest(old):
            print(f"更新 {path}  {digest(old)} → {digest(new)}，原权限 {(project / path).stat().st_mode & 0o777:o}")
        else:
            clashes.append(path)
            continue
        changes[path] = new
    for path in sorted(recorded.keys() - wanted.keys()):
        old = install.current(project, path)
        if old is not None and (path not in tracked or digest(old) != recorded[path]):
            clashes.append(path)
        print("旧版文件保留，请人工核实", path)
    own = install.starters()
    for path in ("AGENTS.md", tables.RULES):
        local = install.current(project, path)
        if local is not None and data.get("rules", {}).get(path) == digest(own[path].encode()):
            continue  # local customization, unchanged upstream template
        have = set(markdown(local or b"", path).splitlines())
        known = set(previous.get(path, [])) if local is not None else set()
        extra = [line for line in own[path].splitlines() if line.strip() and line not in have
                 and digest(line.encode()) not in known]
        if extra:
            print(f"{path} 请逐条核对新版规则，保留项目自定义内容")
            print("\n".join(extra))
            clashes.append(path)
    print("保留项目订阅、排班、危险清单、钩子、进度和本机账本")
    if clashes:
        raise ValueError("冲突未处理，未写入：" + "、".join(clashes))
    if not apply:
        print("只读预览，确认后在干净的升级分支加 --apply")
        return 0
    for marker in ("MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "rebase-merge", "rebase-apply", "sequencer"):
        location = repo.git("rev-parse", "--git-path", marker).rstrip("\n")
        if os.path.lexists(project / location):
            raise ValueError("Git 操作尚未结束，请先完成或取消后再升级")
    if MANIFEST not in tracked or repo.uncommitted() or guard.hidden_index(project):
        raise ValueError("请先提交清单并确认工作树和索引干净")
    if raw != target:
        changes[MANIFEST] = target
    if Repo(project).head != repo.head or Repo(project).branch != repo.branch:
        raise ValueError("升级前项目已变化，请重新预览")
    for path, content in changes.items():
        old = install.current(project, path)
        if path == MANIFEST:
            matches = old == raw
        else:
            matches = old is None if path not in recorded else old is not None and digest(old) == recorded[path]
        if not matches:
            raise ValueError(f"{path} 在预览后变化，升级中止，请按恢复点核实")
        write(project / path, content)
        if path in install.PROGRAMS:
            (project / path).chmod(0o755)
    print(f"已写入 {len(changes)} 个文件。回退时按恢复点逐项还原，新增文件核对摘要后移走。")
    return 0
