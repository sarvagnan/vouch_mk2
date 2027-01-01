"""List the files a Python process opens for reading, for `record-evidence --reads-report`.

Put this directory on PYTHONPATH and name the report in READS_OUT. Child Python processes that
inherit both append to the same file. Each entry is an absolute path ended by a NUL byte, as
Python's `open` audit event shows it, whether or not the open succeeds. An imported module is
listed as the file Python opened, so run with PYTHONDONTWRITEBYTECODE=1 and an empty
PYTHONPYCACHEPREFIX to see sources instead of cached bytecode.

It never prints, blocks or raises: a recorder must not change the command it runs in.
"""

import os
import sys


def _install(out):
    # type: (str) -> None
    """Create the report if needed, then append to it from an audit hook."""
    append = os.O_WRONLY | os.O_APPEND | os.O_NONBLOCK | os.O_NOCTTY
    # Children may run in another directory. Not abspath: it would drop a symlink before "..".
    target = os.fsencode(out)
    if not target.startswith(b"/"):
        target = os.getcwdb() + b"/" + target
    try:
        fd = os.open(target, append | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        fd = os.open(target, append)
    else:
        # A umask may have taken away the permission later opens need.
        os.fchmod(fd, 0o600)
    os.close(fd)
    os.environ["READS_OUT"] = os.fsdecode(target)
    seen = set()

    def record(event, arguments):
        # type: (str, tuple) -> None
        if event != "open":
            return
        try:
            path, mode, flags = arguments
            # This also skips the hook's own opens, which only write.
            if isinstance(path, int) or flags & os.O_ACCMODE == os.O_WRONLY:
                return
            name = os.fsencode(path)
            if not name or b"\0" in name:
                return
            if not name.startswith(b"/"):
                # Only os.open has no mode, and it may be relative to a directory descriptor.
                if mode is None:
                    return
                name = os.getcwdb() + b"/" + name
            if name in seen:
                return
            # Opened each time: the command may close or reuse any descriptor held here.
            fd = os.open(target, append)
            try:
                os.write(fd, name + b"\0")
            finally:
                os.close(fd)
            seen.add(name)
        except Exception:
            pass

    sys.addaudithook(record)


def _is_this_file(path):
    # type: (str) -> bool
    try:
        return os.path.samefile(path, __file__)
    except (OSError, ValueError):
        return False


def _run_shadowed_sitecustomize():
    # type: () -> None
    """Run the sitecustomize this one hides; some Python installations depend on theirs."""
    from importlib.machinery import PathFinder
    from importlib.util import module_from_spec

    # By identity: another spelling of this directory would run this file again, without end.
    others = [
        entry for entry in sys.path
        if not _is_this_file(os.path.join(entry, "sitecustomize.py"))
    ]
    spec = PathFinder.find_spec("sitecustomize", others)
    if spec is not None and spec.loader is not None:
        module = module_from_spec(spec)
        sys.modules["sitecustomize"] = module
        spec.loader.exec_module(module)


if os.environ.get("READS_OUT") and hasattr(sys, "addaudithook"):
    try:
        _install(os.environ["READS_OUT"])
    except Exception:
        pass
_run_shadowed_sitecustomize()
