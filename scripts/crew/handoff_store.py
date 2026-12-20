"""One-shot private snapshots. The login home anchors a separate 0700 subtree."""
from contextlib import contextmanager, suppress
import os
from pathlib import Path
import re
import stat
from uuid import uuid4

from . import ledger
from .process_io import publish

LIMIT = 65536
NAME = re.compile(r"[a-f0-9]{32}\.json")


@contextmanager
def directory(repo, create=False):
    home = Path.home()
    root = home / ".ai-crew-handoff"
    folder = root / "v1"
    state = ledger.state_dir().resolve()
    target = root.resolve()
    if (not home.is_absolute() or state.is_relative_to(target)
            or any(target.is_relative_to(p.resolve()) for p in (repo.root, repo.common, state))):
        raise PermissionError
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open(home, flags)
    try:
        info = os.fstat(fd)
        if info.st_uid != os.getuid() or info.st_mode & 0o022:
            raise PermissionError
        for path in (root, folder):
            if create:
                with suppress(FileExistsError):
                    os.mkdir(path.name, 0o700, dir_fd=fd)
            child = os.open(path.name, flags, dir_fd=fd)
            os.close(fd)
            fd = child
            info = os.fstat(fd)
            if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
                raise PermissionError
        yield folder, fd
    finally:
        os.close(fd)


def identity(info):
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
            or info.st_nlink != 1 or stat.S_IMODE(info.st_mode) != 0o600):
        raise PermissionError
    return info.st_dev, info.st_ino, info.st_nlink, info.st_ctime_ns


def checked(fd, name, inspect):
    """inspect returns (result, consume). Keep the file open through deletion."""
    if not NAME.fullmatch(name):
        raise PermissionError

    def entry():
        return identity(os.stat(name, dir_fd=fd, follow_symlinks=False))

    before = entry()
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    with os.fdopen(os.open(name, flags, dir_fd=fd), "rb") as file:
        def confirm():
            if identity(os.fstat(file.fileno())) != before or entry() != before:
                raise PermissionError

        confirm()
        raw = file.read(LIMIT + 1)
        confirm()
        result, consume = inspect(raw)
        if consume:
            confirm()
            os.unlink(name, dir_fd=fd)
        return result


def consume(repo, path, inspect):
    with directory(repo) as (folder, fd):
        if re.fullmatch(r"[a-fA-F0-9]{32}", os.fspath(path)):
            return checked(fd, str(path).lower() + ".json", inspect)
        path = Path(path)
        if path.parent != folder:
            raise PermissionError
        return checked(fd, path.name, inspect)


def save(repo, raw, expired, output_size):
    with directory(repo, True) as (folder, fd):
        for name in os.listdir(fd):
            if NAME.fullmatch(name):
                with suppress(FileNotFoundError, ValueError, TypeError, KeyError, AttributeError,
                              RecursionError, OverflowError):
                    checked(fd, name, lambda data: (None, expired(data)))
        path = folder / (uuid4().hex + ".json")
        if output_size(str(path)) > LIMIT:
            raise ValueError
        publish(path, raw, fd, replace=False)
        return str(path)


def cancel(repo, path, validate):
    """A trusted host can discard a pending snapshot without reading its content back."""
    def discard(raw):
        validate(raw)
        return None, True
    consume(repo, path, discard)
