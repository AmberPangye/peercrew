from contextlib import closing, contextmanager, suppress
import os
from pathlib import Path
import select
import selectors
import shutil
import signal
import stat
import subprocess
import tempfile
import time
from uuid import uuid4

SCRATCH_CAP = 64 * 1024 * 1024
EVENT_CAP = 16 * 1024 * 1024


class BoundaryError(Exception):
    """The post-run checks cannot attest to this result."""


class OutputLimit(Exception):
    pass


class EngineMissing(Exception):
    pass


def private_info(path):
    info = path.lstat()
    if (not stat.S_ISDIR(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o700
            or info.st_uid != os.getuid()):
        raise BoundaryError("临时目录的类型、所有者或权限已变")
    return info


def check_scratch_base(repo):
    # Never create scratch inside the engine's worktree, whatever TMPDIR says.
    if repo and Path(tempfile.gettempdir()).resolve().is_relative_to(repo):
        raise ValueError("临时目录必须在工作树外（检查 TMPDIR）")


def unlock(path):
    # Review copies are read-only; make directories removable again.
    for directory, dirs, _ in os.walk(path):
        for child in dirs:
            if not os.path.islink(os.path.join(directory, child)):
                with suppress(OSError):
                    os.chmod(os.path.join(directory, child), 0o700)


def remove_tree(path):
    # Never through a link that replaced the directory: it may point anywhere.
    if path.is_dir() and not path.is_symlink():
        fd = os.open(path, os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fchmod(fd, 0o700)
            unlock(path)
            shutil.rmtree(path)
        finally:
            os.close(fd)


@contextmanager
def private_dir(repo):
    check_scratch_base(repo)
    with tempfile.TemporaryDirectory(prefix="ai-crew-", ignore_cleanup_errors=True) as name:
        path = Path(name).resolve()
        if repo and path.is_relative_to(repo):
            raise ValueError("临时目录必须在工作树外（检查 TMPDIR）")
        fd = os.open(path, os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            original = os.fstat(fd)
            if not os.path.samestat(original, private_info(path)):
                raise BoundaryError("临时目录已被替换")
            yield path
            if not os.path.samestat(original, private_info(path)):
                raise BoundaryError("临时目录已被替换")
        finally:
            # Never through a link that replaced the directory: it may point anywhere.
            with suppress(OSError):
                if os.path.samestat(original, path.lstat()):
                    os.fchmod(fd, 0o700)
                    unlock(path)
            os.close(fd)


@contextmanager
def output_directory(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        yield fd
    finally:
        os.close(fd)


def publish(path, content, directory, *, replace=True):
    # Hold the caller's directory fd across dispatch. An edited symlink in the
    # worktree must never redirect either the result or its diagnostic.
    if not os.path.samestat(os.fstat(directory), path.parent.stat()):
        raise BoundaryError("输出目录已被替换")
    name = ".dispatch-" + uuid4().hex
    fd = os.open(name, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600, dir_fd=directory)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(content if isinstance(content, bytes) else content.encode("utf-8", "backslashreplace"))
        if replace:
            os.replace(name, path.name, src_dir_fd=directory, dst_dir_fd=directory)
        else:
            os.link(name, path.name, src_dir_fd=directory, dst_dir_fd=directory, follow_symlinks=False)
    finally:
        with suppress(FileNotFoundError):
            os.unlink(name, dir_fd=directory)


@contextmanager
def exit_notice(proc):
    # Observe exit without reaping: the leader's PID pins the group ID until killpg.
    if callable(getattr(os, "waitid", None)):
        def exited():
            return os.waitid(os.P_PID, proc.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT) is not None
        yield exited
    else:
        # macOS Python 3.11/3.12. EV_ONESHOT delivers exactly one exit notification.
        # Python 3.11 kqueue has close() but no context manager; closing() covers both.
        with closing(select.kqueue()) as queue:
            event = select.kevent(proc.pid, filter=select.KQ_FILTER_PROC,
                                  flags=select.KQ_EV_ADD | select.KQ_EV_ONESHOT,
                                  fflags=select.KQ_NOTE_EXIT)
            try:
                queue.control([event], 0, 0)
            except ProcessLookupError:
                yield lambda: True
            else:
                done = False

                def exited():
                    nonlocal done
                    done = done or bool(queue.control(None, 1, 0))
                    return done
                yield exited


def wait_unreaped(exited, deadline, check_stop):
    while not exited():
        check_stop()
        if time.monotonic() >= deadline:
            raise TimeoutError
        time.sleep(0.02)


def capture(argv, cwd, env, stdin, timeout, stdout_cap, check_stop):
    # Drain both pipes while the child runs, without interpreting or publishing bytes.
    # Caps also apply to children that never close their pipes.
    buffers = [bytearray(), bytearray()]
    deadline = time.monotonic() + timeout
    try:
        proc = subprocess.Popen(argv, cwd=cwd, env=env, stdin=stdin, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, start_new_session=True)
    except FileNotFoundError as exc:
        raise EngineMissing from exc
    with proc:
        try:
            with exit_notice(proc) as exited, selectors.DefaultSelector() as sel:
                leader_done = False
                sel.register(proc.stdout, selectors.EVENT_READ, (buffers[0], stdout_cap))
                sel.register(proc.stderr, selectors.EVENT_READ, (buffers[1], SCRATCH_CAP))
                while sel.get_map():
                    check_stop()
                    if not leader_done and exited():
                        # Descendants can keep the pipes open after the leader exits.
                        leader_done = True
                        with suppress(ProcessLookupError, PermissionError):
                            os.killpg(proc.pid, signal.SIGKILL)
                    left = deadline - time.monotonic()
                    if left <= 0:
                        raise TimeoutError
                    for key, _ in sel.select(min(left, 0.1)):
                        chunk = os.read(key.fd, 65536)
                        if not chunk:
                            sel.unregister(key.fd)
                            continue
                        buf, limit = key.data
                        if len(buf) + len(chunk) > limit:
                            raise OutputLimit
                        buf.extend(chunk)
                if not leader_done:
                    wait_unreaped(exited, deadline, check_stop)
        finally:
            # The leader has not been reaped yet on any path (normal exit, timeout
            # or output limit), so its process group ID still belongs to this run.
            # macOS answers EPERM when only the unreaped leader is left.
            with suppress(ProcessLookupError, PermissionError):
                os.killpg(proc.pid, signal.SIGKILL)
            rc = proc.wait()
    return rc, *buffers


def read_result(directory, name, *, limit=SCRATCH_CAP, raw=False):
    # Codex may publish -o via an atomic rename. Pin the directory, then check
    # the accepted inode before and after reading, without following a link.
    parent = os.open(directory, os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        before = os.stat(name, dir_fd=parent, follow_symlinks=False)
        if (not stat.S_ISREG(before.st_mode) or before.st_nlink != 1
                or before.st_uid != os.getuid()):
            raise BoundaryError("引擎输出类型、所有者或链接数异常")
        fd = os.open(name, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=parent)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(fd)
            if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                    or not os.path.samestat(info, before)):
                raise BoundaryError("引擎输出被替换或有其他链接")
            if info.st_size > limit:
                raise OutputLimit
            data = stream.read(limit + 1)
            after = os.stat(name, dir_fd=parent, follow_symlinks=False)
            if (not os.path.samestat(info, after) or after.st_nlink != 1
                    or after.st_ctime_ns != info.st_ctime_ns):
                raise BoundaryError("读取期间引擎输出发生变化")
            if len(data) > limit:
                raise OutputLimit
            return data if raw else data.decode(errors="replace")
    finally:
        os.close(parent)


def check_output_paths(outputs, inputs, state):
    """Protect inputs and the usage, cooldown and hand-off records from output writes."""
    protected = {path.resolve() for path in inputs}
    state_root = state.resolve()
    seen = set()
    for path in outputs:
        resolved = path.resolve()
        if resolved in protected or resolved in seen:
            raise ValueError("输入和输出不能是同一个文件，输出、诊断和交接目录不能互相盖住")
        if any(target.is_relative_to(state_root) for target in (path, resolved)):
            raise ValueError("输出文件和诊断必须在 ai-crew 状态目录外")
        seen.add(resolved)
