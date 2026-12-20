"""Pre-report checks: saved work, progress notes, pending manual jobs, and pushed branches."""
from pathlib import Path
import stat
import subprocess

from . import ledger, manual, tables
from .repo import git, git_bytes, repo_id, run_git

FETCH_TIMEOUT = 30
PROGRESS = "进度.md"


def is_ancestor(root, ref, target):
    return run_git(root, "merge-base", "--is-ancestor", ref, target).returncode == 0


def remote_heads(root, timeout=FETCH_TIMEOUT):
    """What GitHub has now. Downloads the commits but moves no local ref, which a running job may depend on."""
    try:
        done = run_git(root, "ls-remote", "--heads", "origin", timeout=timeout)
        if done.returncode:
            return None
        heads = {}
        for line in done.stdout.decode("utf-8", "surrogateescape").splitlines():
            oid, _, ref = line.partition("\t")
            heads[ref.removeprefix("refs/heads/")] = oid
        fetch = ("fetch", "-q", "--refmap=", "--no-prune", "--no-write-fetch-head", "--no-tags", "--no-auto-maintenance",
                 "--no-recurse-submodules", "origin", *sorted(set(heads.values())))
        if heads and run_git(root, *fetch, timeout=timeout).returncode:
            return None
    except (subprocess.TimeoutExpired, OSError):
        return None
    return heads


def worktrees(root):
    done = run_git(root, "worktree", "list", "--porcelain", "-z")
    if done.returncode == 0:
        lines = done.stdout.decode("utf-8", "surrogateescape").split("\0")
    else:
        lines = git(root, "worktree", "list", "--porcelain").splitlines()
    items, current = [], {}
    for line in lines:
        if not line:
            if current:
                items.append(current)
                current = {}
            continue
        key, _, value = line.partition(" ")
        current[key] = value
    if current:
        items.append(current)
    return items


def uncommitted(path):
    return bool(git_bytes(path, "status", "--porcelain=v1", "--no-renames",
                          "--untracked-files=all", "--ignore-submodules=none", "-z"))


def current_branch(root):
    done = run_git(root, "symbolic-ref", "--short", "HEAD")
    return done.stdout.decode("utf-8", "surrogateescape").strip() if done.returncode == 0 else None


def head_timestamp(root):
    done = run_git(root, "log", "-1", "--format=%ct", "HEAD")
    text = done.stdout.decode().strip() if done.returncode == 0 else ""
    return int(text) if text else None


def check_archive(root, common, state):
    issues = []
    for wt in worktrees(root):
        if "bare" in wt or "prunable" in wt:
            continue
        path = Path(wt["worktree"])
        if not path.is_dir():
            continue
        if uncommitted(path):
            branch = wt.get("branch", "").removeprefix("refs/heads/")
            label = f"分支 {branch}" if branch else "未检出分支"
            issues.append(f"- 【存档】工作树 {path}（{label}）有没提交的改动，请提交或清理干净")

    job, job_error = None, None
    try:
        job = manual.pending(state, repo_id(common))
    except ValueError as e:
        job_error = e

    progress = common.parent / PROGRESS
    try:
        info = progress.lstat()
    except FileNotFoundError:
        info = None
    if job is not None:
        pass  # the notes wait until a manual job is handed in, see templates/AGENTS.md
    elif info is None or not stat.S_ISREG(info.st_mode):
        issues.append(f"- 【存档】主工作区的 {progress} 不存在，请先记下当前进度")
    else:
        commit_ts = head_timestamp(root)
        if commit_ts is not None and info.st_mtime < commit_ts:
            issues.append(f"- 【存档】主工作区的 {progress} 比当前分支最新提交还旧，请更新进度")

    if job_error is not None:
        issues.append(f"- 【存档】{job_error}")
    if job is not None:
        role = next((name for name, key in tables.ROLES.items() if key == job["role"]), job["role"])
        task = manual.folder(job) / manual.TASK
        issues.append(f"- 【存档】还有一份手动的「{role}」没交（任务在 {task}），"
                      "请跑 crew-cli.py done --model <型号> 交活，或跑 crew-cli.py done --cancel 取消")
    return issues


def check_push(root, branch, remote):
    issues, deletable, kept = [], [], {"main", branch}
    main = remote.get("main")
    for line in git(root, "for-each-ref", "--format=%(refname)%00%(objectname)", "refs/heads").splitlines():
        ref, oid = line.split("\0")
        name = ref.removeprefix("refs/heads/")
        if main and is_ancestor(root, oid, main):
            if name not in {"main", branch}:
                deletable.append(f"- 【可以删的】本地分支 {name} 已合进 origin/main，不需要可以删掉")
        elif not any(is_ancestor(root, oid, other) for other in remote.values()):
            kept.add(name)  # GitHub may have another branch by this name
            if main and name != "main" and name in remote and is_ancestor(root, remote[name], main):
                # Made again after a merge: a plain push could bring the old work back.
                issues.append(f"- 【推送】本地分支 {name} 还没推到 origin，GitHub 上的同名分支是另一份，请换个名字推上去")
            else:
                issues.append(f"- 【推送】本地分支 {name} 还没推到 origin，请推上去，不需要就删掉")
    for wt in worktrees(root):
        # Some apps open worktrees on no branch at all; commits made there belong to nothing.
        if "detached" in wt and not any(is_ancestor(root, wt["HEAD"], other) for other in remote.values()):
            issues.append(f"- 【推送】工作树 {wt['worktree']}（未检出分支）里有没推到 origin 的提交，请开个分支推上去")
    for name, oid in sorted(remote.items()):
        if main and name not in kept and is_ancestor(root, oid, main):
            deletable.append(f"- 【可以删的】远端分支 origin/{name} 已合进 origin/main，不需要可以删掉")
    return issues, deletable


def check(cwd, state=None, *, fetch_timeout=FETCH_TIMEOUT):
    root = Path(git(cwd, "rev-parse", "--show-toplevel").removesuffix("\n"))
    common = Path(git(root, "rev-parse", "--path-format=absolute", "--git-common-dir").removesuffix("\n"))
    state = state if state is not None else ledger.state_dir()
    has_origin = "origin" in git(root, "remote").splitlines()
    branch = current_branch(root)

    archive_issues = check_archive(root, common, state)
    push_issues, deletable = [], []
    if not has_origin:
        push_status = "没放上 GitHub，跳过"
    elif (remote := remote_heads(root, timeout=fetch_timeout)) is None:
        push_status = "没查成"
        push_issues = ["- 【推送】没连上 GitHub，不知道推没推，连上了再跑一次"]
    else:
        push_issues, deletable = check_push(root, branch, remote)
        push_status = "✗" if push_issues else "✓"
    lines = [f"收尾：存档 {'✗' if archive_issues else '✓'} 同步 没设置，跳过 推送 {push_status}",
             *archive_issues, *push_issues, *deletable]
    return "\n".join(lines), 1 if (archive_issues or push_issues) else 0


def run(cwd, state=None):
    text, code = check(cwd, state)
    print(text)
    return code
