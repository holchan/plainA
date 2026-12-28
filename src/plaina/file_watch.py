"""Explicit, read-only file observations with caller-owned baselines."""

from dataclasses import asdict, dataclass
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


def _poll_path(value):
    """Return the path to open and the separate key for baseline matching."""
    value = os.fspath(value)
    if not isinstance(value, str):
        raise TypeError("File polling requires text paths")
    if not value or len(value) > 4096 or "\x00" in value:
        raise ValueError("File polling requires nonempty paths of at most 4096 characters")
    # Do not resolve symlinks: watch the selected name, including replacements.
    absolute = os.path.abspath(value)
    normalized = os.path.normcase(absolute)
    if len(absolute) > 4096 or len(normalized) > 4096:
        raise ValueError("Normalized file polling paths must have at most 4096 characters")
    return absolute, normalized


def _signature(info):
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


class _ReadError(Exception):
    def __init__(self, code):
        self.code = code


class _ReadBudget:
    """Invocation-local allowance charged only for bytes returned by os.read."""

    def __init__(self, limit):
        self.remaining = limit

    def read(self, descriptor, requested):
        size = min(requested, self.remaining)
        chunk = os.read(descriptor, size)
        self.remaining -= len(chunk)
        return chunk


def _revision(path, max_bytes, budget):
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
                if (budget is not None and used >= before.st_size
                        and budget.remaining == 0):
                    break
                requested = min(65536, max_bytes - used + 1)
                if budget is not None:
                    if budget.remaining == 0:
                        break
                    chunk = budget.read(descriptor, requested)
                else:
                    chunk = os.read(descriptor, requested)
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
            or _signature(after) != _signature(current)):
        raise _ReadError("uncertain")
    if used != after.st_size:
        if budget is not None and budget.remaining == 0:
            raise _ReadError("total_size_limit")
        raise _ReadError("uncertain")
    return digest.hexdigest()


def poll(paths, previous=(), *, max_paths=64, max_bytes=1_048_576,
         max_total_bytes=None) -> PollResult:
    """Read selected regular files once; return observations and a new baseline.

    No baseline is mutated or stored. Pass result.state as previous on the next
    call. Errors retain the prior confirmed state, never the partial read.
    Bounds limit counts/bytes, not the latency of operating-system calls.
    """
    if type(max_paths) is not int or not 1 <= max_paths <= 256:
        raise ValueError("max_paths must be an integer within 1..256")
    if type(max_bytes) is not int or not 0 <= max_bytes <= 16_777_216:
        raise ValueError("max_bytes must be an integer within 0..16777216")
    if (max_total_bytes is not None
            and (type(max_total_bytes) is not int
                 or not 0 <= max_total_bytes <= 4_294_967_552)):
        raise ValueError("max_total_bytes must be None or an integer within 0..4294967552")
    selected = {}
    for value in _bounded(paths, max_paths):
        absolute, key = _poll_path(value)
        if key in selected:
            raise ValueError("Selected file paths must be unique after normalization")
        selected[key] = absolute
    prior = {}
    for entry in _bounded(previous, max_paths):
        if not isinstance(entry, FileState):
            raise TypeError("previous requires FileState entries")
        _, key = _poll_path(entry.path)
        if (key != entry.path or entry.path in prior
                or (entry.revision is not None
                    and (type(entry.revision) is not str
                         or re.fullmatch(r"[0-9a-f]{64}", entry.revision) is None))):
            raise ValueError("previous requires unique normalized paths and SHA-256 revisions")
        prior[entry.path] = entry.revision
    observations = []
    state = []
    budget = _ReadBudget(max_total_bytes) if max_total_bytes is not None else None
    for path, live_path in selected.items():
        old = prior.get(path)
        try:
            revision = _revision(Path(live_path), max_bytes, budget)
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


def execute(context, inputs):
    """Observe once through the ordinary retained-source Runtime leaf ABI."""
    from plaina.api import ApiError

    if context.execution is None:
        raise ApiError("activation_required", "File observation requires an explicit occurrence")
    try:
        arguments = {}
        names = ("paths", "previous", "max_paths", "max_bytes")
        if "max_total_bytes" in inputs:
            names += ("max_total_bytes",)
        for name in names:
            tagged = inputs[name]["value"]
            if (type(tagged) is not dict or set(tagged) != {"kind", "value"}
                    or tagged["kind"] != "json"):
                raise ValueError("Expected tagged JSON inputs")
            arguments[name] = tagged["value"]
        paths, previous = arguments["paths"], arguments["previous"]
        if type(paths) is not list or type(previous) is not list:
            raise ValueError("Expected path and baseline arrays")
        if len(paths) > 256 or len(previous) > 256:
            raise ValueError("File polling path count exceeds the admission bound")
        if any(type(path) is not str or not os.path.isabs(path) for path in paths):
            raise ValueError("Expected absolute text paths")
        baseline = []
        for entry in previous:
            if (type(entry) is not dict or set(entry) != {"path", "revision"}
                    or type(entry["path"]) is not str):
                raise ValueError("Expected complete baseline records")
            baseline.append(FileState(entry["path"], entry["revision"]))
        # poll validates every bound, normalized selection and baseline before
        # its first stat/read. Never substitute an empty baseline on failure.
        result = poll(paths, baseline, max_paths=arguments["max_paths"],
                      max_bytes=arguments["max_bytes"],
                      max_total_bytes=arguments.get("max_total_bytes"))
    except (KeyError, TypeError, ValueError):
        raise ApiError("invalid_selection", "File observation requires absolute text paths, "
                       "complete normalized SHA-256 baseline records and valid count/byte bounds") from None
    return {"result": {"kind": "json", "value": {
        "observations": [asdict(item) for item in result.observations],
        "state": [asdict(item) for item in result.state],
    }}}


def _inspect_snapshot(runtime, ref, kind):
    from plaina.api import DispatchRefused, validate_record

    snapshot = runtime.inspect(ref)
    if "error" in snapshot:
        raise DispatchRefused(snapshot["error"]["code"], f"Cannot inspect the selected {kind}")
    validate_record("Snapshot", snapshot, "integrity_error")
    body = snapshot["body"]
    if snapshot["ref"] != ref or type(body) is not dict or body.get("kind") != kind:
        raise DispatchRefused("invalid_selection", f"Expected a {kind} snapshot")
    return snapshot


def _capture_wire_count(context):
    """Follow exposed inputs to the ordered bindings pinned at acceptance."""
    execution = _inspect_snapshot(context.runtime, context.execution, "execution")["body"]
    nodes = _inspect_snapshot(context.runtime, execution["closure"], "closure")["body"]["nodes"]
    node = nodes[context.instance["object"]]
    port = "captures"
    while node["instance"]["owner"] is not None:
        owner = nodes[node["instance"]["owner"]["object"]]
        graph = owner["definition"]["implementation"]
        if graph["kind"] != "composition":
            break
        child = next(key for key, ref in owner["instance"]["children"].items() if ref == node["ref"])
        target = {"child": child, "port": port}
        count = sum(binding["target"] == target for binding in graph["bindings"])
        if count:
            return count
        port = next((name for name, entries in graph["exposed"].items()
                     if any(entry["source"] == target for entry in entries)), None)
        if port is None:
            break
        node = owner
    return 0


def _capture_baseline(runtime, tagged):
    from plaina.api import DispatchRefused, validate_record

    validate_record("Value", tagged, "invalid_selection")
    if tagged["kind"] != "capture":
        raise DispatchRefused("invalid_selection", "Expected a retained capture")
    capture = tagged["value"]
    snapshot = _inspect_snapshot(runtime, capture, "capture")
    retained = snapshot["body"]
    file = retained.get("file")
    if file is None:
        raise DispatchRefused("invalid_selection", "Capture has no backing File")
    validate_record("Ref", file, "integrity_error")
    validate_record("Digest", retained.get("sha256"), "integrity_error")
    if snapshot["revision"] != retained["sha256"] or "selection" not in retained:
        raise DispatchRefused("integrity_error", "Incomplete or inconsistent capture metadata")
    selection = retained["selection"]
    if selection is not None:
        validate_record("Selection", selection, "integrity_error")
        if selection["end"] < selection["start"]:
            raise DispatchRefused("integrity_error", "Invalid capture selection")
    return file, {"capture": capture, "selection": selection, "baseline": retained["sha256"]}


def _observe_captures(context, inputs, port):
    from plaina.api import DispatchRefused, validate_record

    if context.execution is None:
        raise DispatchRefused("activation_required", "File observation requires an explicit occurrence")
    if type(inputs) is not dict or set(inputs) != {port, "max_bytes"}:
        raise DispatchRefused("invalid_selection", "Supply retained captures and a byte limit")
    single = port == "capture"
    for name, kind in ((port, "capture" if single else "json"), ("max_bytes", "json")):
        validate_record("Observation", inputs[name], "invalid_selection")
        if inputs[name]["value"]["kind"] != kind:
            raise DispatchRefused("invalid_selection", "Expected tagged captures and a JSON byte limit")
    value = inputs[port]["value"]
    captures = [value] if single else value["value"]
    if type(captures) is not list or not 1 <= len(captures) <= 16:
        raise DispatchRefused("invalid_selection", "Connect 1 to 16 retained captures")
    if not single and _capture_wire_count(context) != len(captures):
        raise DispatchRefused("invalid_selection", "Connect capture wires instead of a literal setting")
    limit = inputs["max_bytes"]["value"]["value"]
    rows = []
    file = None
    for tagged in captures:
        ref, row = _capture_baseline(context.runtime, tagged)
        if file is not None and file != ref:
            raise DispatchRefused("invalid_selection", "Select captures of the same registered File")
        file = ref
        rows.append(row)
    snapshot = _inspect_snapshot(context.runtime, file, "file")
    metadata = snapshot["body"]
    path = metadata.get("path")
    if metadata.get("owned") is not False or type(path) is not str or not os.path.isabs(path):
        raise DispatchRefused("invalid_selection", "Capture requires an external File")
    try:
        previous = [FileState(_poll_path(path)[1], rows[0]["baseline"])] if single else []
        result = poll([path], previous, max_paths=1, max_bytes=limit, max_total_bytes=limit)
    except (TypeError, ValueError):
        raise DispatchRefused("invalid_selection", "Invalid File path, digest or byte limit") from None
    return {"file": file, "file_revision": snapshot["revision"],
            "observation": {**asdict(result.observations[0]), "path": path}}, rows


def execute_capture_watch(context, inputs):
    """Compare a retained capture with its own external File, without recapturing."""
    current, rows = _observe_captures(context, inputs, "capture")
    return {"result": {"kind": "json", "value": {**current, **rows[0]}}}


def execute_capture_review(context, inputs):
    """Compare each wired baseline to the same whole-File observation."""
    current, rows = _observe_captures(context, inputs, "captures")
    observation = current["observation"]
    digest = observation["current_revision"]
    for row in rows:
        if digest is None:
            row["comparison"] = observation["status"]
        else:
            row["comparison"] = "unchanged" if digest == row["baseline"] else "changed"
    return {"result": {"kind": "json", "value": {**current, "rows": rows}}}


def file_watch_definition(code: dict, *, include_max_total_bytes=False) -> dict:
    """Declare an explicit stateless observer from a retained copy of this module.

    Runtime validates the caller's source capture, source digest and artifact
    identity. All inputs are required resolved ports or instance settings.
    """
    if type(include_max_total_bytes) is not bool:
        raise ValueError("include_max_total_bytes must be a boolean")
    names = ("paths", "previous", "max_paths", "max_bytes")
    if include_max_total_bytes:
        names += ("max_total_bytes",)
    return _watch_definition(code, "execute", names)


def capture_watch_definition(code: dict) -> dict:
    """Declare a single-File observer with a retained capture as its baseline."""
    return _watch_definition(code, "execute_capture_watch", ("capture", "max_bytes"))


def capture_review_definition(code: dict) -> dict:
    """Declare an ordered review of up to 16 captures of one external File."""
    return _watch_definition(code, "execute_capture_review", ("captures", "max_bytes"))


def _watch_definition(code, entrypoint, names):
    from plaina.api import detached

    code = detached(code)
    code["entrypoint"] = entrypoint
    json_type = {"type": "object", "required": ["kind", "value"],
                 "additionalProperties": False,
                 "properties": {"kind": {"const": "json"}, "value": {}}}
    capture_type = detached(json_type)
    capture_type["properties"] = {"kind": {"const": "capture"}, "value": {
        "type": "object", "required": ["workspace", "object"], "additionalProperties": False,
        "properties": {"workspace": {"type": "string", "minLength": 1},
                       "object": {"type": "string", "minLength": 1}}}}
    return {
        "ports": [{"id": "run", "direction": "in", "mode": "action",
                   "cardinality": "one", "type": {"type": "null"}}]
                 + [{"id": name, "direction": "in", "mode": "value",
                     "cardinality": "many" if name == "captures" else "one",
                     "type": capture_type if name in ("capture", "captures") else detached(json_type)}
                    for name in names]
                 + [{"id": "result", "direction": "out", "mode": "value",
                     "cardinality": "one", "type": detached(json_type)}],
        "defaults": {},
        "state": {"schema": {"type": "object", "additionalProperties": False}, "initial": {}},
        "execution": {"behavior": "explicit", "effects": ["local_read"]},
        "implementation": {"kind": "python", "code": code},
    }
