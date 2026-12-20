import hashlib
import os
from pathlib import Path
import subprocess
import sys

from . import ledger
from .tables import RISK, danger


def run_git(root, *args, input_data=None, configured_hooks=False, literal=True, timeout=None):
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_NO_REPLACE_OBJECTS="1", GIT_TERMINAL_PROMPT="0")
    hooks = [] if configured_hooks else ["-c", "core.hooksPath=/dev/null"]
    pathspecs = ["--literal-pathspecs"] if literal else []
    cmd = ["git", "--no-pager", "--no-optional-locks", *pathspecs, *hooks,
           "-c", "core.fsmonitor=false", *(arg.encode("utf-8", "surrogateescape") for arg in args)]
    cwd = os.fspath(root)
    if isinstance(cwd, str):
        cwd = cwd.encode("utf-8", "surrogateescape")
    return subprocess.run(cmd, cwd=cwd, env=env, input=input_data,
                          stdin=subprocess.DEVNULL if input_data is None else None,
                          capture_output=True, timeout=timeout)


def git_bytes(root, *args, input_data=None, configured_hooks=False, literal=True):
    done = run_git(root, *args, input_data=input_data, configured_hooks=configured_hooks, literal=literal)
    if done.returncode:
        raise ValueError(f"Git 无法完成 {args[0]}，请检查当前仓库、分支和提交历史是否完整")
    return done.stdout


def git(root, *args):
    return git_bytes(root, *args).decode("utf-8", "surrogateescape")


def repo_id(common):
    text = str(common)
    if sys.platform == "darwin":
        text = text.casefold()
    return hashlib.sha256(text.encode("utf-8", "surrogateescape")).hexdigest()[:16]


def markdown(raw, path):
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError as e:
        line = raw[:e.start].count(b"\n") + 1
        raise ValueError(f"{path} 第 {line} 行：文字读不出来，请保存为 UTF-8") from e


class Repo:
    def __init__(self, cwd, *, load_base=True):
        self.root = Path(git(cwd, "rev-parse", "--show-toplevel").removesuffix("\n"))
        self.local = not self.git("remote").strip()
        self.base_ref = "refs/heads/main" if self.local else "refs/remotes/origin/main"
        if load_base:
            try:
                self.base = self.git("show-ref", "--verify", "--hash", self.base_ref).strip()
            except ValueError as e:
                raise ValueError("请先建好本地 main 分支" if self.local else "找不到 origin/main，请先 git fetch origin") from e
        try:
            self.branch = self.git("symbolic-ref", "HEAD").strip().removeprefix("refs/heads/")
        except ValueError as e:
            raise ValueError("当前没有检出分支，请先切换到工作分支再派活") from e
        common = self.git("rev-parse", "--path-format=absolute", "--git-common-dir").removesuffix("\n")
        self.common = Path(common)
        self.id = repo_id(common)
        if load_base:
            self.head = self.git("rev-parse", "HEAD").strip()
            self.fork = self.git("merge-base", self.base, self.head).strip()

    def git(self, *args):
        return git(self.root, *args)

    def file_at(self, ref, path):
        entry = self.git("ls-tree", "-z", ref, "--", path)
        if not entry:
            return None
        if not entry.startswith(("100644 blob ", "100755 blob ")):
            raise ValueError(f"{path}：请在仓库里放普通文件")
        return markdown(self.git("cat-file", "blob", f"{ref}:{path}").encode("utf-8", "surrogateescape"), path)

    def trusted(self, path):
        return self.file_at(self.base, path)

    def danger(self, head=None, *, worktree=True):
        work = None
        if worktree:
            path = Path(os.fsdecode(str(self.root / RISK).encode("utf-8", "surrogateescape")))
            if path.parent.is_symlink() or path.is_symlink() or (path.exists() and not path.is_file()):
                raise ValueError(f"{RISK}：请改成仓库内的普通文件")
            work = markdown(path.read_bytes(), RISK) if path.exists() else None
        result = {"code": set(), "tests": set(), "person": set()}
        for data in (self.trusted(RISK), self.file_at(head or "HEAD", RISK), work):
            if data is not None:
                for group, patterns in danger(data).items():
                    result[group].update(patterns)
        return result

    def uncommitted(self):
        status = self.git("status", "--porcelain=v1", "--no-renames", "--untracked-files=all", "--ignore-submodules=none", "-z")
        return [entry[3:] for entry in status.split("\0") if entry]  # 每项开头是两个状态字符和空格

    def changes(self, head=None, fork=None, *, worktree=True):
        diff = self.git("diff", "--no-renames", "--name-only", "-z", "--no-ext-diff", "--ignore-submodules=none",
                        fork or self.fork, head or "HEAD", "--")
        return diff.split("\0")[:-1] + (self.uncommitted() if worktree else [])

    def authors(self, state, vendor_of, lead=None, *, head=None, worktree=True):
        authors = set()
        fmt = "%H%x00%(trailers:key=Implemented-By,valueonly,separator=%x0a)"
        fields = self.git("log", "--no-show-signature", "--encoding=UTF-8", "-z", "--format=" + fmt,
                          f"{self.base}..{head or 'HEAD'}").split("\0")
        for commit, trailers in zip(fields[::2], fields[1::2]):
            if not trailers.strip():
                raise ValueError(f"提交 {commit[:12]} 缺尾注，请在提交说明末尾补上 Implemented-By: 厂商/型号")
            for model in trailers.split("\n"):
                try:
                    authors.add(vendor_of(model.strip()))
                except ValueError as e:
                    raise ValueError(f"提交 {commit[:12]} 的 Implemented-By 尾注有问题：{e}") from e
        for _, row in ledger.records(state, self.id, self.branch):
            if row["wrote"]:
                authors.add(vendor_of(row["model"]))
        if worktree and self.uncommitted() and not lead:
            raise ValueError("工作树有未提交改动，请用 --lead 型号说明是哪家主导写的")
        if lead:
            authors.add(vendor_of(lead))
        return authors
