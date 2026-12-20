"""Jobs a person carries to another program by hand, because scripts may not call it."""
from datetime import UTC, datetime
import json
from pathlib import Path
import tempfile

from . import guard, ledger, tables
from .process_io import output_directory, publish, remove_tree

POOL = "manual"
TASK, RESULT = "任务.md", "结果.md"
NEEDED = ("role", "candidate", "root", "output", "branch", "head", "clean", "base", "ts", "risky", "allow_tests",
          "plan", "before", "danger", "authors", "ignored", "folder_id", "parent_id")


def reviewing(job):
    return job["role"].endswith("reviewer")


def folder(job):
    return Path(job["output"] + ".手动")


def record(state, repo_id):
    return state / "manual" / f"{repo_id}.json"


def pending(state, repo_id):
    """Return the job this repository is waiting for, or None."""
    path = record(state, repo_id)
    try:
        with path.open(encoding="utf-8") as stream:
            job = json.load(stream)
            if not isinstance(job, dict) or "spec" not in job or any(job.get(key) is None for key in NEEDED):
                raise ValueError
            if reviewing(job) and job.get("copy_id") is None:
                raise ValueError
            return job
    except FileNotFoundError:
        return None
    except ValueError as e:
        raise ValueError(f"{path}：手动派活的记录读不全，已保留现场，请先找回完整记录") from e


def refuse_second(state, repo_id):
    if job := pending(state, repo_id):
        role = next(name for name, key in tables.ROLES.items() if key == job["role"])
        raise ValueError(f"还有一份手动的「{role}」没交，任务在 {folder(job) / TASK}。"
                         "做完了就跑 crew-cli.py done --model <用户用的型号>，不做了就跑 crew-cli.py done --cancel")


def identity(path):
    info = path.lstat()
    return [info.st_dev, info.st_ino]


def same_folder(path, expected):
    return path.is_dir() and not path.is_symlink() and identity(path) == expected


def hand_over(state, repo, prompt, job, fork=None):
    """Prepare the files for a person, remember the job, and print what to do."""
    refuse_second(state, repo.id)  # another dispatch may have handed one over meanwhile
    here = folder(job)
    place = here / "项目" if reviewing(job) else repo.root
    try:
        here.mkdir(mode=0o700)
    except FileExistsError as e:
        raise ValueError(f"{here} 已经有了，请挪走，或换一个输出文件名") from e
    try:
        if reviewing(job):
            guard.review_copy(repo.root, place, fork or repo.fork, job["head"])
            job["copy_id"] = identity(place)
        (here / TASK).write_text(f"{prompt}\n\n做完把要交的内容写到 {here / RESULT}\n", encoding="utf-8")
        path = record(state, repo.id)
        ledger.private_dir(state)
        ledger.private_dir(path.parent)
        job.update(folder_id=identity(here), parent_id=identity(here.parent), ts=datetime.now(UTC).isoformat())
        with output_directory(path) as directory:
            publish(path, json.dumps(job), directory)
    except BaseException:
        remove_tree(here)
        raise
    model, _, effort = job["candidate"].removeprefix(POOL + "/").partition("@")
    effort = next((f"，想多久选「{name}」" for name, key in tables.EFFORT.items() if key == effort), "")
    print(f"这一步要你帮忙，用 {model} 来做：\n"
          f"1. 打开能用 {model} 的软件，选好型号{effort}。\n"
          f"2. 在软件里打开这个文件夹：{place}\n"
          f"3. 粘贴这一句：读 {here / TASK}，照着做\n"
          "4. 做完回来说一声，再说你用的是哪个型号。等它做的时候，别在其他窗口改这个项目。")


def close(state, repo_id, job, *, keep_result):
    here = folder(job)
    if same_folder(here, job["folder_id"]):
        (here / TASK).unlink(missing_ok=True)
        if not keep_result:
            (here / RESULT).unlink(missing_ok=True)
        copy = here / "项目"
        if reviewing(job) and same_folder(copy, job["copy_id"]):
            remove_tree(copy)
        if any(here.iterdir()):
            saved = tempfile.mkdtemp(prefix=here.name + ".草稿-", dir=here.parent)
            here.rename(saved)
            print(f"留下的草稿在 {saved}")
        else:
            here.rmdir()
    record(state, repo_id).unlink()
