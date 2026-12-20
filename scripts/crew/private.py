import os
from pathlib import Path

import guard
from .repo import git

SKIP_DIRS = {".git", "node_modules", ".venv", "venv", "__pycache__"}


def _main_worktree(root):
    # A linked worktree has a .git file rather than a directory.
    if not (root / ".git").is_file():
        return None
    try:
        common = Path(git(root, "rev-parse", "--path-format=absolute", "--git-common-dir").removesuffix("\n"))
    except (ValueError, OSError):
        return None
    if common.name != ".git":
        return None
    main = common.parent
    try:
        return main if main.is_dir() and not main.samefile(root) else None
    except OSError:
        return None


def private_paths(root):
    """Existing secret paths under home and the project (plus a linked worktree's main tree)."""
    found = set()
    home = Path(os.path.abspath(Path.home()))
    home_real = home.resolve()

    def add(path):
        try:
            if not path.exists():
                return
            path = Path(os.path.abspath(path))
            found.update((path, path.resolve()))  # the file or any folder above it may be a link
        except OSError:
            return

    def walk(tree):
        cwd = str(tree)
        try:
            tree_real = tree.resolve(strict=True)
        except (OSError, RuntimeError):
            return
        seen = {tree_real}
        for directory, dirs, files in os.walk(tree, followlinks=True):
            dirs.sort()
            kept = []
            for name in dirs:
                if name in SKIP_DIRS:
                    continue
                path = Path(directory, name)
                try:
                    is_link = path.is_symlink()
                    real = path.resolve(strict=True)
                except (OSError, RuntimeError):
                    continue
                if is_link:
                    if guard.check_path(str(path), cwd):
                        add(path)
                        continue
                    if real == home_real or real == Path(real.anchor) or tree_real.is_relative_to(real):
                        continue
                if real in seen:
                    continue
                seen.add(real)
                kept.append(name)
            dirs[:] = kept
            for name in files:
                path = Path(directory, name)
                if guard.check_path(str(path), cwd):
                    add(path)

    for rel in (*guard.HOME_DIRS, ".gnupg", *guard.HOME_FILES):
        add(home / rel)
    for path in (home / ".grok").glob("auth.json.*"):
        add(path)
    try:
        with os.scandir(home) as entries:
            for entry in entries:
                try:
                    is_dir = entry.is_dir(follow_symlinks=False)
                except OSError:
                    continue
                if not is_dir and guard.check_path(entry.path, str(home)):
                    add(Path(entry.path))
    except OSError:
        pass

    if root is not None:
        root_path = Path(os.path.abspath(root))
        walk(root_path)
        if main := _main_worktree(root_path):
            walk(main)
    return sorted(found)
