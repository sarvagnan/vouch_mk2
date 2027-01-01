"""Collect the files an evidence command says it read, as Git sees them (D-64).

The list is the command's claim. Only a file whose exact project-relative name Git tracks is
ever opened; every other listed path is counted without reading it.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from functools import lru_cache

from vouch_mk2.core.model import ReadsReport
from vouch_mk2.git_merge import _git_output
from vouch_mk2.io import open_report
from vouch_mk2.store.errors import PathError, StoreError
from vouch_mk2.store.paths import RelPath


MAX_LISTED_PATHS = 1_000_000
_SPLIT_BYTES = 1024 * 1024
# No supported system opens a longer path, and resolving one in a single pass would take
# quadratic time.
_MAX_PATH_BYTES = 4096
_CACHED_DIRECTORIES = 10_000
_COMPONENT = re.compile(r"[^/]+")


@dataclass(frozen=True, slots=True)
class GitProject:
    """A resolved project directory inside a Git work tree."""

    root: str
    environment: dict[str, str]

    def names(self, *options: bytes) -> frozenset[str]:
        """The project-relative names ``git ls-files`` lists with these options."""
        output = _git_output(
            self.root, b"ls-files", b"-z", *options, environment=self.environment,
        )
        return frozenset(os.fsdecode(name) for name in output.split(b"\0") if name)


@dataclass(frozen=True, slots=True)
class ClassifiedReads:
    """Distinct listed files: sorted names for those Git reports, counts for the rest."""

    tracked: tuple[str, ...]
    untracked: tuple[str, ...]
    ignored: int
    outside: int
    store: int
    unreadable: int


def open_git_project(project: str) -> GitProject:
    """Resolve ``project`` and require it to be a directory in a Git work tree."""
    # Checked as given: resolving first would turn "" and "missing/.." into directories.
    if not os.path.isdir(project):
        raise StoreError(f"project {project!r} is not a directory")
    root = os.path.realpath(project)
    # A caller's GIT_DIR or GIT_INDEX_FILE would describe some other set of tracked files.
    # CI passes safe.directory through GIT_CONFIG*, so those stay.
    selecting = {
        os.fsdecode(name)
        for name in _git_output(root, b"rev-parse", b"--local-env-vars").split()
        if not name.startswith(b"GIT_CONFIG")
    }
    environment = {
        name: value for name, value in os.environ.items() if name not in selecting
    }
    inside = _git_output(
        root, b"rev-parse", b"--is-inside-work-tree", environment=environment,
    )
    if inside != b"true\n":
        raise StoreError(f"project {project!r} is not inside a Git work tree")
    return GitProject(root, environment)


def read_listed_paths(path: str, *, max_bytes: int) -> frozenset[bytes]:
    """Read the distinct NUL-terminated paths of a reads report."""
    with open_report(path, "reads report", max_bytes) as fd:
        with os.fdopen(fd, "rb", closefd=False) as stream:
            data = stream.read(max_bytes + 1)
    if len(data) > max_bytes:
        raise StoreError(f"reads report exceeds the {max_bytes}-byte artifact bound")
    if not data.endswith(b"\0"):
        raise StoreError("reads report must hold at least one path, each ended by a NUL byte")
    paths: set[bytes] = set()
    start = 0
    while start < len(data):
        # Split a bounded piece at a time: a report may repeat a short path millions of times.
        end = data.find(b"\0", start + _SPLIT_BYTES)
        if end == -1:
            end = len(data) - 1
        paths.update(data[start:end].split(b"\0"))
        if len(paths) > MAX_LISTED_PATHS:
            raise StoreError(f"reads report lists more than {MAX_LISTED_PATHS} distinct paths")
        start = end + 1
    if b"" in paths:
        raise StoreError("reads report contains an empty path")
    return frozenset(paths)


def _resolve_overlong(path: str) -> str:
    """Resolve an absolute path as ``os.path.realpath`` does, in linear time."""
    resolved = "/"
    start = 0
    while start < len(path):
        if len(resolved) <= _MAX_PATH_BYTES:
            end = path.find("/", start + _MAX_PATH_BYTES)
            if end == -1:
                end = len(path)
            resolved = os.path.realpath(os.path.join(resolved, path[start:end].lstrip("/")))
            start = end + 1
            continue
        # Nothing this deep exists, so no name here is a link until ".." leads back up.
        shorter = resolved
        climbs = 0
        while len(shorter) > _MAX_PATH_BYTES:
            shorter = os.path.dirname(shorter)
            climbs += 1
        depth = 0
        for component in _COMPONENT.finditer(path, start):
            name = component.group()
            if name == "..":
                depth -= 1
            elif name != ".":
                depth += 1
            if depth == -climbs:
                resolved = shorter
                start = component.end()
                break
        else:
            return os.path.normpath(os.path.join(resolved, path[start:].lstrip("/")))
    return resolved


def _resolve(path: str, real_directory: Callable[[str], str]) -> str:
    """Resolve symlinks, reusing ``real_directory``'s answers for files that share one."""
    if len(path) > _MAX_PATH_BYTES:
        return _resolve_overlong(path)
    parent, name = os.path.split(path)
    if name in {"", ".", ".."}:
        return os.path.realpath(path)
    path = os.path.join(real_directory(parent), name)
    return os.path.realpath(path) if os.path.islink(path) else path


def _identity(path: str) -> tuple[int, int] | None:
    try:
        info = os.stat(path)
    except OSError:
        return None
    return info.st_dev, info.st_ino


def classify_reads(
    listed: Iterable[bytes], project: GitProject, *, directory: str, store_root: str,
) -> ClassifiedReads:
    """Sort each distinct resolved path into the first class that applies to it.

    Call it after the command exited, so that Git's lists describe the files it left, and in
    ``directory``, from which the command ran.
    """
    tracked_names = project.names()
    untracked_names = project.names(b"--others", b"--exclude-standard")
    project_info = os.stat(project.root)
    project_identity = project_info.st_dev, project_info.st_ino
    store_info = os.stat(store_root)
    store_identity = store_info.st_dev, store_info.st_ino
    identity = lru_cache(maxsize=_CACHED_DIRECTORIES)(_identity)
    real_directory = lru_cache(maxsize=_CACHED_DIRECTORIES)(os.path.realpath)

    def locate(path: str) -> tuple[str | None, bool]:
        """The project-relative name, if any, and whether the path is below the store."""
        relative: str | None = None
        in_store = False
        below: list[str] = []
        while True:
            found = identity(path)
            if found == project_identity and relative is None:
                relative = "/".join(reversed(below))
            if found == store_identity and below:
                in_store = True
            parent, name = os.path.split(path)
            if parent == path:
                return relative, in_store
            below.append(name)
            path = parent

    tracked: set[str] = set()
    untracked: set[str] = set()
    ignored: set[str] = set()
    outside: set[str] = set()
    store: set[str] = set()
    unreadable: set[str] = set()
    for item in listed:
        listed_path = os.fsdecode(item)
        # Asked of the path exactly as listed. Resolving can turn one the system refuses, such
        # as "missing/../file", into the name of a file the command never reached, and putting
        # the directory first can make one it accepts too long.
        try:
            info = os.stat(listed_path)
        except OSError:
            info = None
        path = _resolve(os.path.join(directory, listed_path), real_directory)
        # An overlong path cannot exist, and its start already tells where it is.
        relative, in_store = locate(path[:_MAX_PATH_BYTES])
        if relative is None:
            outside.add(path)
            continue
        relative += path[_MAX_PATH_BYTES:]
        if in_store:
            store.add(relative)
        elif info is None or identity(path) != (info.st_dev, info.st_ino):
            unreadable.add(relative)
        elif stat.S_ISDIR(info.st_mode):
            continue
        elif relative in tracked_names:
            (tracked if stat.S_ISREG(info.st_mode) else unreadable).add(relative)
        elif relative in untracked_names:
            untracked.add(relative)
        else:
            ignored.add(relative)
    return ClassifiedReads(
        tracked=tuple(sorted(tracked)), untracked=tuple(sorted(untracked)),
        ignored=len(ignored), outside=len(outside), store=len(store),
        unreadable=len(unreadable),
    )


def _content_digest(path: str) -> str | None:
    """Hash a regular file without following a symlink or blocking; None if it cannot be read."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return None
        with os.fdopen(fd, "rb", closefd=False) as stream:
            return hashlib.file_digest(stream, "sha256").hexdigest()
    except OSError:
        return None
    finally:
        os.close(fd)


def hash_tracked_reads(reads: ClassifiedReads, project: GitProject) -> ReadsReport:
    """Hash the tracked files; one Vouch cannot name or read is counted as unreadable."""
    files: dict[str, str] = {}
    for name in reads.tracked:
        try:
            RelPath.parse(name)
        except PathError:
            continue
        digest = _content_digest(os.path.join(project.root, name))
        if digest is not None:
            files[name] = digest
    return {
        "files": files,
        "unlisted": {
            "ignored": reads.ignored,
            "outside": reads.outside,
            "store": reads.store,
            "unreadable": reads.unreadable + len(reads.tracked) - len(files),
            "untracked": len(reads.untracked),
        },
    }


def shown_name(name: str) -> str:
    """A name that stays on one line: a JSON string when it has a non-printable character."""
    return name if name.isprintable() else json.dumps(name)


__all__ = [
    "ClassifiedReads",
    "GitProject",
    "MAX_LISTED_PATHS",
    "classify_reads",
    "hash_tracked_reads",
    "open_git_project",
    "read_listed_paths",
    "shown_name",
]
