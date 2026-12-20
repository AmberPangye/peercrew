"""Put the kit into the person's project. Everything is checked first: on a problem, nothing is written."""
import json
from pathlib import Path
import re
import shutil

from . import make_roster, tables
from .make_roster import PLANS, SUBSCRIPTIONS
from .repo import Repo, markdown

KIT = Path(__file__).resolve().parents[2]
PROGRAMS = ("scripts/crew-cli.py", "scripts/progress.py", "scripts/guard.py", "scripts/checkup.sh")
COPIED = (*PROGRAMS, "scripts/crew/*.py", "templates/岗位/*.md")
PLACED = {".github/workflows/crew.yml": "templates/github/crew.yml"}
HOOKS = {".claude/settings.json": "claude-code", ".codex/hooks.json": "codex", ".agents/hooks.json": "antigravity"}


def check_place(project):
    if not project.is_dir():
        raise ValueError(f"没有 {project} 这个文件夹")
    # samefile, because on a Mac the same folder can be spelled in upper or lower case.
    if (any(place.exists() and place.samefile(project) for place in (Path.home(), KIT, *KIT.parents))
            or any(folder.samefile(KIT) for folder in project.parents)):
        raise ValueError("项目要单独放一个文件夹，不能是家目录，也不能和套件互相套着")
    if not (project / ".git").exists():
        raise ValueError(f"{project} 不是项目的最上层，或者还没有 git init")
    if Repo(project).branch == "main":
        raise ValueError("现在在 main 上，请先开一个分支再装")


def check_tools(subscriptions):
    for pool in make_roster.pools(subscriptions)[0]:
        program = {"antigravity": "agy"}.get(pool, pool)
        if pool in PLANS and not shutil.which(program):
            raise ValueError(f"表 1 的会员要用到 {program}，但电脑上没有：没有这个会员就从表 1 删掉，有就先装")


def current(project, path):
    """What the project has at this path, or None. A link could lead out of the project."""
    file = project / path
    for folder in file.parents[:len(Path(path).parts) - 1]:
        if folder.is_symlink() or (folder.exists() and not folder.is_dir()):
            raise ValueError(f"{folder} 要是普通文件夹，请先挪开")
    if file.is_symlink() or (file.exists() and not file.is_file()):
        raise ValueError(f"{file} 要是普通文件，请先挪开")
    return file.read_bytes() if file.exists() else None


def merge(mine, ours):
    """Add what is missing to the person's own settings and keep the rest."""
    if type(mine) is not type(ours):
        raise ValueError
    if isinstance(mine, dict):
        return mine | {k: merge(mine[k], v) if k in mine else v for k, v in ours.items()}
    if isinstance(mine, list):
        return mine + [v for v in ours if v not in mine]
    return mine


def add_hooks(path, old, ours):
    if old is None:
        return ours
    try:
        mine = json.loads(old)
        merged = merge(mine, json.loads(ours))
    except ValueError as e:
        raise ValueError(f"看不懂项目里的 {path}，请先改好") from e
    return old if merged == mine else (json.dumps(merged, ensure_ascii=False, indent=2) + "\n").encode()


def add_lines(path, old, lines):
    text = markdown(old or b"", path)
    missing = [line for line in lines if line not in text.splitlines()]
    if not missing:
        return old
    return (text + ("\n" if text and not text.endswith("\n") else "") + "\n".join(missing) + "\n").encode()


def starters():
    """Files that are the person's own once they are in the project."""
    def kit(path):
        content = current(KIT, path)
        if content is None:
            raise ValueError(f"套件缺少文件 {path}")
        return content.decode("utf-8")
    return {
        SUBSCRIPTIONS: kit(SUBSCRIPTIONS),
        tables.RULES: re.sub(r"\[([^]]+)\]\(\.\./docs/[^)]*\)", r"\1", kit(tables.RULES)),  # docs/ stays behind
        tables.RISK: re.sub(r"^(\| `.*|下面是例子.*\n)\n", "", kit(tables.RISK), flags=re.M),
        "AGENTS.md": kit("templates/AGENTS.md"),
        "进度.md": kit("templates/进度.md"),
    }


def plan(project, today):
    """Return the files to write as {path: bytes}, and what to tell the person."""
    old, new, clashes = {}, {}, []

    def have(path):
        if path not in old:
            old[path] = current(project, path)
        return old[path]

    from .upgrade import kit_files, manifest, MANIFEST
    managed = kit_files()
    for path, content in {**managed, MANIFEST: manifest(managed)}.items():
        new[path] = content
        if have(path) not in (None, new[path]):
            clashes.append(path)
    if clashes:
        raise ValueError("项目里已经有这些文件，和套件的不一样：\n" + "\n".join(clashes))
    for path, text in starters().items():
        new[path] = text.encode() if have(path) is None else have(path)
    for path, lines in {"CLAUDE.md": ["@AGENTS.md"], "GEMINI.md": ["@AGENTS.md"],
                        ".gitignore": (KIT / ".gitignore").read_text(encoding="utf-8").splitlines()}.items():
        new[path] = add_lines(path, have(path), lines)
    for path, name in HOOKS.items():
        new[path] = add_hooks(path, have(path), (KIT / f"templates/hooks/{name}.json").read_bytes())

    subscriptions = markdown(new[SUBSCRIPTIONS], SUBSCRIPTIONS)
    vendors = have(tables.VENDORS)
    roster, notes = make_roster.make(subscriptions, markdown(have(tables.ROSTER) or b"", tables.ROSTER),
                                     None if vendors is None else markdown(vendors, tables.VENDORS), today)
    new[tables.ROSTER] = roster.encode()
    check_tools(subscriptions)
    if b"crew-cli.py" not in new["AGENTS.md"]:
        notes.append(f"项目里原来就有 AGENTS.md，没动，请把 {KIT / 'templates/AGENTS.md'} 合进去")
    return {path: data for path, data in new.items() if data != old[path]}, notes


def run(project, today):
    project = project.expanduser().resolve()
    check_place(project)
    files, notes = plan(project, today)
    from .upgrade import write
    for path, data in files.items():
        write(project / path, data)
    for path in PROGRAMS:
        (project / path).chmod(0o755)
    listed = [path for path in files if path != "进度.md"]  # git ignores it
    print("\n".join([*notes, *(["装好了，写了这些文件：", *listed] if listed else ["已经是装好的样子"])]))
    return 0
