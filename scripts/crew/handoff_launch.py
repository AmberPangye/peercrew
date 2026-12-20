"""Load this bootstrap ONLY from the host's independently trusted installation.

Call once in a fresh python -I -S -B process. The host pins the read-only
reference installation, project root and adapter. None come from the packet.
"""
from hashlib import sha256
from importlib.util import spec_from_loader
from pathlib import Path
import stat
import sys


def sources(root):
    scripts = root / "scripts"
    package = scripts / "crew"
    if scripts.is_symlink() or package.is_symlink():
        raise PermissionError
    paths = [scripts / "crew-cli.py", scripts / "guard.py", *package.glob("*.py")]
    result = {}
    for path in paths:
        if not stat.S_ISREG(path.lstat().st_mode):
            raise PermissionError
        name = path.stem if path.parent == scripts else "crew." + path.stem
        result["crew" if name == "crew.__init__" else name] = path.read_bytes()
    return result


class Verified:
    """Serve verified bytes directly, ignoring ambient .pyc, extensions and paths."""
    def __init__(self, code):
        self.code = code

    def find_spec(self, fullname, path=None, target=None):
        if fullname in self.code:
            return spec_from_loader(fullname, self, is_package=fullname == "crew")
        if fullname.startswith("crew."):
            raise ImportError(fullname)

    def create_module(self, spec):
        return None

    def exec_module(self, module):
        name = module.__name__
        module.__file__ = "<verified>/" + name
        exec(compile(self.code[name], module.__file__, "exec"), vars(module))


def launch(project, reference, argv, host=None, *, external=False):
    """reference is the host-pinned installation root, never a local manifest."""
    try:
        project, reference = Path(project).resolve(strict=True), Path(reference).resolve(strict=True)
        if (not sys.flags.isolated or not sys.flags.no_site or reference.is_relative_to(project)
                or Path.cwd().resolve() != project or sys.version_info < (3, 11)
                or any(n in {"guard", "crew"} or n.startswith("crew.") for n in sys.modules)):
            raise PermissionError
        baseline = sources(reference)
        code = baseline if external else sources(project)
        if (baseline.keys() != code.keys() or "crew" not in code or
                any(sha256(code[k]).digest() != sha256(v).digest() for k, v in baseline.items())):
            raise PermissionError
    except (OSError, RuntimeError):
        print("未核验，停止自动接手", file=sys.stderr)
        return 3
    sys.meta_path.insert(0, Verified(code))
    import importlib
    entry = importlib.import_module("crew-cli")
    return entry.main(["handoff", *argv], entry.datetime.now(entry.UTC), host=host)
