"""Explicit local presentation persistence, independent of workspace execution."""

from contextlib import contextmanager
from dataclasses import dataclass
import errno
import math
import os
from pathlib import Path
import stat
import tempfile
import uuid

from plaina.api import ApiError, DispatchRefused, detached, validate_record, validate_schema
from plaina.serialization import Limits, SerializationError, decode_json, encode_json

MAX_BYTES = 65_536
_LIMITS = Limits(max_bytes=MAX_BYTES, max_depth=8, max_values=4096)
_FORMAT = "plaina.view-state"
_VERSION = 1


class ViewStateError(ValueError):
    """A rejected operation; code/reason contain no saved or proposed values."""

    def __init__(self, code: str, reason: str) -> None:
        self.code = code
        self.reason = reason
        super().__init__(f"{code}: {reason}")


@dataclass(frozen=True)
class ViewSnapshot:
    """A revision token and detached, caller-editable presentation state."""

    revision: str | None
    state: dict


@dataclass(frozen=True)
class ViewReconciliation:
    """Read-only evidence about whether a proposed presentation was published."""

    status: str
    snapshot: ViewSnapshot


# Concrete dataclass annotations and absolute imports also support this module's
# exact bytes in the retained leaf loader, which does not register a module.
_ADAPTER_LIMITS = Limits(max_bytes=65_536, max_depth=16, max_values=16_384)
_JSON = {"type": "object", "required": ["kind", "value"],
         "additionalProperties": False,
         "properties": {"kind": {"const": "json"}, "value": {}}}
_REQUEST = {**_JSON, "properties": {
    "kind": {"const": "json"}, "value": {"type": "object"}}}


def view_state_definition(code):
    """Declare an ordinary read leaf backed by a caller-retained module capture."""
    return _read_definition(code, "execute_load", ["value"])


def workflow_tabs_definition(code):
    """Declare an opt-in reader for views keyed by root composition IDs."""
    return _read_definition(code, "execute_workflow_tabs", ["tabs", "revision", "observed"])


def _read_definition(code, entrypoint, outputs):
    code = detached(code)
    code["entrypoint"] = entrypoint
    return detached({
        "ports": [
            {"id": "run", "direction": "in", "mode": "action", "cardinality": "one",
             "type": {"type": "null"}},
            {"id": "request", "direction": "in", "mode": "value", "cardinality": "one",
             "type": _REQUEST}] + [
            {"id": name, "direction": "out", "mode": "value", "cardinality": "one",
             "type": _JSON} for name in outputs],
        "defaults": {},
        "state": {"schema": {"type": "object", "additionalProperties": False},
                  "initial": {}},
        "execution": {"behavior": "read", "effects": ["local_read"]},
        "implementation": {"kind": "python", "code": code}})


def save_definition(code):
    """Declare an explicit revision-checked presentation publication leaf."""
    result = view_state_definition(code)
    result["implementation"]["code"]["entrypoint"] = "execute_save"
    result["execution"] = {"behavior": "explicit", "effects": ["local_read", "local_commit"]}
    return result


def _adapter_json(value):
    try:
        return decode_json(encode_json(value, limits=_ADAPTER_LIMITS), limits=_ADAPTER_LIMITS)
    except SerializationError as error:
        if error.code in {"byte_limit", "depth_limit", "value_limit", "number_limit"}:
            code = "size_limit"
        elif error.code in {"invalid_unicode", "invalid_utf8"}:
            code = "invalid_utf8"
        else:
            code = "invalid_selection"
        raise ApiError(code, "Presentation observation rejected") from None


def _request(inputs, fields):
    inputs = _adapter_json(inputs)
    if type(inputs) is not dict or set(inputs) != {"request"}:
        raise ApiError("invalid_selection", "Presentation observation rejected")
    observation = inputs["request"]
    validate_record("Observation", observation, "invalid_selection")
    validate_schema(_REQUEST, observation["value"], "invalid_selection")
    request = observation["value"]["value"]
    if set(request) != fields:
        raise ApiError("invalid_selection", "Presentation observation rejected")
    request["path"] = _native_path(request["path"])
    return request


def _native_path(path):
    if type(path) is not str or not path or "\0" in path or not os.path.isabs(path):
        raise ApiError("invalid_selection", "Presentation observation rejected")
    if len(path) > 4096 or len(path.encode("utf-8", "strict")) > 16_384:
        raise ApiError("size_limit", "Presentation observation rejected")
    return os.path.normpath(os.path.abspath(path))


def _load_snapshot(path):
    try:
        return ViewStateStore(path).load()
    except ViewStateError as error:
        code = "invalid_version" if error.code == "incompatible" else "invalid_state"
        raise ApiError(code, "Saved presentation rejected") from None
    except OSError:
        raise ApiError("conflict", "Saved presentation unavailable") from None


def execute_load(context, inputs):
    """Observe the selected saved presentation without adopting or saving it."""
    path = _request(inputs, {"path"})["path"]
    snapshot = _load_snapshot(path)
    result = _adapter_json({"kind": "json", "value": {
        "path": path, "revision": snapshot.revision, "state": snapshot.state}})
    validate_record("Observation", {"value": result, "sources": []}, "invalid_result")
    return {"value": result}


def execute_workflow_tabs(context, inputs):
    """Resolve a pinned presentation in saved order without running its workflows."""
    request = _request(inputs, {"path", "workspace", "expected_revision"})
    expected = request["expected_revision"]
    runtime = context.runtime
    if not _revision(expected) or request["workspace"] != runtime.workspace.id:
        raise ApiError("invalid_selection", "Select the open workspace and a saved view revision")
    snapshot = _load_snapshot(request["path"])
    if snapshot.revision != expected:
        raise ApiError("conflict", "Saved view revision unavailable; reload the presentation")
    active = snapshot.state["active_tab"]
    if snapshot.state["tabs"] and active is None:
        raise ApiError("invalid_state", "Select an active workflow in the saved view")

    tabs, observed = [], []
    title_bytes = 0
    for identity in snapshot.state["tabs"]:
        ref = runtime.workspace.ref(identity)
        target = runtime.inspect(ref)
        if "error" in target:
            code = target["error"]["code"]
            if code == "capture_missing":
                code = "missing_reference"
            raise ApiError(code, "Cannot inspect a saved workflow")
        body = target["body"]
        if (body.get("kind") != "instance" or body.get("implementation_kind") != "composition"
                or body.get("owner", False) is not None or type(body.get("name")) is not str):
            raise ApiError("invalid_selection", "Saved tabs must identify top-level compositions")
        title_bytes += len(body["name"].encode("utf-8"))
        if title_bytes > _ADAPTER_LIMITS.max_bytes:
            raise ApiError("size_limit", "Workflow titles exceed the presentation budget")
        tabs.append({"id": identity, "title": body["name"]})
        observed.append({"ref": ref, "revision": target["revision"]})
    return _adapter_json({
        "tabs": {"kind": "json", "value": {"tabs": tabs, "activeId": active}},
        "revision": {"kind": "json", "value": snapshot.revision},
        "observed": {"kind": "json", "value": observed},
    })


def execute_save(context, inputs):
    """Publish only this explicit occurrence's complete revision-checked request.

    Validation and store refusals prove nonpublication. Native I/O failures do
    not: a replacement may have happened before its acknowledgement was lost.
    """
    try:
        request = _request(inputs, {"path", "expected_revision", "state"})
        expected = request["expected_revision"]
        if expected is not None and not _revision(expected):
            raise ApiError("invalid_selection", "Presentation revision rejected")
        proposed, _ = _prepare_save(request["state"], "0" * 32)
        # The actual revision has this exact width and alphabet. Preflight the
        # entire result, including the path, before the store can touch disk.
        result = _adapter_json({"kind": "json", "value": {
            "path": request["path"], "revision": "0" * 32, "state": proposed}})
        validate_record("Observation", {"value": result, "sources": []}, "invalid_result")
    except ViewStateError:
        raise DispatchRefused("invalid_state", "Presentation proposal rejected") from None
    except ApiError as error:
        raise DispatchRefused(error.error["code"], "Presentation proposal rejected") from None
    try:
        snapshot = ViewStateStore(request["path"]).save(proposed, expected_revision=expected)
    except ViewStateError as error:
        code = ("conflict" if error.code in {"busy", "conflict"} else
                "invalid_version" if error.code == "incompatible" else "invalid_state")
        raise DispatchRefused(code, "Presentation publication refused") from None
    except OSError:
        raise ApiError("dispatch_unknown", "Presentation publication requires inspection") from None
    result["value"]["revision"] = snapshot.revision
    result["value"]["state"] = snapshot.state
    return {"value": _adapter_json(result)}


def _default_state() -> dict:
    return {
        "tabs": [], "active_tab": None, "selected_node": None,
        "viewport": {"x": 0, "y": 0, "zoom": 1}, "panels": {},
    }


def _identifier(value: object) -> bool:
    return (type(value) is str and 1 <= len(value.encode("utf-8")) <= 256
            and all(ord(character) >= 32 and ord(character) != 127 for character in value))


def _revision(value: object) -> bool:
    return (type(value) is str and len(value) == 32
            and all(character in "0123456789abcdef" for character in value))


def _validate_state(state: object, code: str) -> None:
    def require(condition: bool, field: str) -> None:
        if not condition:
            raise ViewStateError(code, field)

    require(type(state) is dict and set(state) == {
        "tabs", "active_tab", "selected_node", "viewport", "panels"}, "state_fields")
    tabs = state["tabs"]
    require(type(tabs) is list and len(tabs) <= 256, "tabs")
    require(all(_identifier(tab) for tab in tabs), "tab_identifier")
    require(len(set(tabs)) == len(tabs), "duplicate_tab")
    active = state["active_tab"]
    require(active is None or (_identifier(active) and active in tabs), "active_tab")
    require(state["selected_node"] is None or _identifier(state["selected_node"]), "selected_node")
    viewport = state["viewport"]
    require(type(viewport) is dict and set(viewport) == {"x", "y", "zoom"}, "viewport")
    for axis in ("x", "y", "zoom"):
        value = viewport[axis]
        require(type(value) in (int, float) and (type(value) is int or math.isfinite(value)),
                "viewport_number")
        low, high = (0.01, 100) if axis == "zoom" else (-1_000_000_000, 1_000_000_000)
        require(low <= value <= high, "viewport_range")
    panels = state["panels"]
    require(type(panels) is dict and len(panels) <= 64, "panels")
    require(all(_identifier(key) and type(visible) is bool for key, visible in panels.items()),
            "panel_visibility")


def _prepare_save(state, revision):
    # Shared native schema/file-budget preflight; no filesystem access.
    try:
        proposed = decode_json(encode_json(state, limits=_LIMITS), limits=_LIMITS)
        _validate_state(proposed, "invalid_state")
        encoded = encode_json({"format": _FORMAT, "version": _VERSION,
                               "revision": revision, "state": proposed}, limits=_LIMITS)
    except SerializationError as exc:
        raise ViewStateError("invalid_state", exc.code) from None
    return proposed, encoded


@contextmanager
def _writer_lock(path: Path):
    # Never unlink this file: all writers must lock the same inode across replaces.
    with path.open("a+b") as handle:
        try:
            if os.name == "nt":
                import msvcrt
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                raise ViewStateError("busy", "writer_lock") from None
            raise
        # Closing releases the OS lock, including when the process exits abruptly.
        yield


class ViewStateStore:
    """One JSON file. Construction does no I/O; operations explicitly read/write storage."""

    def __init__(self, path: str | os.PathLike[str]) -> None:
        self.path = Path(os.path.abspath(path))

    def load(self) -> ViewSnapshot:
        """Read one complete snapshot, or fresh defaults if the file is absent."""
        try:
            # A POSIX FIFO must open without a peer before we can reject its type.
            nonblocking = os.O_NONBLOCK if os.name == "posix" else 0
            with open(self.path, "rb", opener=lambda path, flags: os.open(
                    path, flags | nonblocking)) as handle:
                if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
                    raise ViewStateError("corrupt", "not_regular_file")
                data = handle.read(MAX_BYTES + 1)
        except FileNotFoundError:
            return ViewSnapshot(None, _default_state())
        try:
            document = decode_json(data, limits=_LIMITS)
        except SerializationError as exc:
            raise ViewStateError("corrupt", exc.code) from None
        if type(document) is not dict:
            raise ViewStateError("corrupt", "document")
        if type(document.get("format")) is not str or type(document.get("version")) is not int:
            raise ViewStateError("corrupt", "format_version")
        if document["format"] != _FORMAT or document["version"] != _VERSION:
            raise ViewStateError("incompatible", "format_version")
        if set(document) != {"format", "version", "revision", "state"}:
            raise ViewStateError("corrupt", "document_fields")
        if not _revision(document["revision"]):
            raise ViewStateError("corrupt", "revision")
        _validate_state(document["state"], "corrupt")
        return ViewSnapshot(document["revision"], document["state"])

    def save(self, state: dict, *, expected_revision: str | None) -> ViewSnapshot:
        """Publish a validated state only if the current revision still matches.

        None means create only. Busy writers fail immediately. OSError retains
        native I/O diagnostics; load again after an unobserved publication.
        """
        if expected_revision is not None and not _revision(expected_revision):
            raise ViewStateError("invalid_revision", "expected_revision")
        revision = uuid.uuid4().hex
        proposed, encoded = _prepare_save(state, revision)

        self.path.parent.mkdir(parents=True, exist_ok=True)
        with _writer_lock(self.path.with_name(self.path.name + ".lock")):
            current = self.load()
            if current.revision != expected_revision:
                raise ViewStateError("conflict", "revision")
            temporary = None
            try:
                descriptor, name = tempfile.mkstemp(prefix=".view-state-", suffix=".tmp",
                                                    dir=self.path.parent)
                temporary = Path(name)
                with os.fdopen(descriptor, "wb") as handle:
                    handle.write(encoded)
                    handle.flush()
                    os.fsync(handle.fileno())
                os.replace(temporary, self.path)
                temporary = None
            finally:
                if temporary is not None:
                    temporary.unlink(missing_ok=True)
        return ViewSnapshot(revision, proposed)

    def reconcile(self, state: dict, *, expected_revision: str | None) -> ViewReconciliation:
        """Classify an unacknowledged save without retrying or changing storage."""
        if expected_revision is not None and not _revision(expected_revision):
            raise ViewStateError("invalid_revision", "expected_revision")
        proposed, encoded = _prepare_save(state, "0" * 32)
        current = self.load()
        _, current_encoded = _prepare_save(current.state, "0" * 32)
        if current.revision != expected_revision and current_encoded == encoded:
            status = "applied"
        elif current.revision == expected_revision:
            status = "absent"
        else:
            status = "conflict"
        return ViewReconciliation(status, current)
