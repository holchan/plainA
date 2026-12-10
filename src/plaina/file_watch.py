"""Explicit, read-only file observations with caller-owned baselines."""

from dataclasses import dataclass
from hashlib import sha256
from itertools import islice
import os
from pathlib import Path
import re
import stat
from typing import Literal


@dataclass(frozen=True)
class FileState:
    """Last confirmed content revision, or None for confirmed absence."""

    path: str
    revision: str | None


@dataclass(frozen=True)
class Observation:
    path: str
    status: Literal["appeared", "changed", "missing", "unchanged", "error"]
    previous_revision: str | None
    current_revision: str | None
    error: str | None = None


@dataclass(frozen=True)
class PollResult:
    observations: tuple[Observation, ...]
    state: tuple[FileState, ...]


def _bounded(values, limit):
    if isinstance(values, (str, bytes, os.PathLike)):
        raise TypeError("Supply an iterable of entries, not a single path")
    entries = tuple(islice(iter(values), limit + 1))
    if len(entries) > limit:
        raise ValueError("File polling path count exceeds max_paths")
    return entries


def _path(value):
    value = os.fspath(value)
    if not isinstance(value, str):
        raise TypeError("File polling requires text paths")
    if not value or len(value) > 4096 or "\x00" in value:
        raise ValueError("File polling requires nonempty paths of at most 4096 characters")
    # Do not resolve symlinks: watch the selected name, including replacements.
    normalized = os.path.normcase(os.path.abspath(value))
    if len(normalized) > 4096:
        raise ValueError("Normalized file polling paths must have at most 4096 characters")
    return normalized


def _signature(info):
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


class _ReadError(Exception):
    def __init__(self, code):
        self.code = code


def _revision(path, max_bytes):
    try:
        initial = path.stat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(initial.st_mode):
        raise _ReadError("not_regular")
    if initial.st_size > max_bytes:
        raise _ReadError("size_limit")
    try:
        flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NONBLOCK", 0)
        descriptor = os.open(path, flags)
        try:
            before = os.fstat(descriptor)
            if not stat.S_ISREG(before.st_mode):
                raise _ReadError("not_regular")
            if _signature(initial) != _signature(before):
                raise _ReadError("uncertain")
            digest = sha256()
            used = 0
            while True:
                chunk = os.read(descriptor, min(65536, max_bytes - used + 1))
                used += len(chunk)
                if used > max_bytes:
                    raise _ReadError("size_limit")
                if not chunk:
                    break
                digest.update(chunk)
            after = os.fstat(descriptor)
        finally:
            os.close(descriptor)
        current = path.stat()
    except FileNotFoundError:
        raise _ReadError("uncertain") from None
    # Windows stat's ctime is creation time; fstat's ctime is change time.
    if (_signature(before) != _signature(after)
            or before.st_ctime_ns != after.st_ctime_ns
            or _signature(after) != _signature(current)
            or used != after.st_size):
        raise _ReadError("uncertain")
    return digest.hexdigest()


def poll(paths, previous=(), *, max_paths=64, max_bytes=1_048_576) -> PollResult:
    """Read selected regular files once; return observations and a new baseline.

    No baseline is mutated or stored. Pass result.state as previous on the next
    call. Errors retain the prior confirmed state, never the partial read.
    Bounds limit counts/bytes, not the latency of operating-system calls.
    """
    if type(max_paths) is not int or not 1 <= max_paths <= 256:
        raise ValueError("max_paths must be an integer within 1..256")
    if type(max_bytes) is not int or not 0 <= max_bytes <= 16_777_216:
        raise ValueError("max_bytes must be an integer within 0..16777216")
    selected = tuple(_path(path) for path in _bounded(paths, max_paths))
    if len(set(selected)) != len(selected):
        raise ValueError("Selected file paths must be unique after normalization")
    prior = {}
    for entry in _bounded(previous, max_paths):
        if not isinstance(entry, FileState):
            raise TypeError("previous requires FileState entries")
        if (_path(entry.path) != entry.path or entry.path in prior
                or (entry.revision is not None
                    and (type(entry.revision) is not str
                         or re.fullmatch(r"[0-9a-f]{64}", entry.revision) is None))):
            raise ValueError("previous requires unique normalized paths and SHA-256 revisions")
        prior[entry.path] = entry.revision
    observations = []
    state = []
    for path in selected:
        old = prior.get(path)
        try:
            revision = _revision(Path(path), max_bytes)
        except (OSError, _ReadError) as error:
            code = error.code if isinstance(error, _ReadError) else "unreadable"
            observations.append(Observation(path, "error", old, None, code))
            if path in prior:
                state.append(FileState(path, old))
            continue
        if path in prior and revision == old:
            status = "unchanged"
        elif revision is None:
            status = "missing"
        elif old is None:
            status = "appeared"
        else:
            status = "changed"
        observations.append(Observation(path, status, old, revision))
        state.append(FileState(path, revision))
    return PollResult(tuple(observations), tuple(state))
