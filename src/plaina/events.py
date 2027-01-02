"""Pure event selection and an explicit, synchronous native trigger boundary.

Changes are hints. One ordinary caller-owned state cell records observations and
command attempts; it is neither a scheduler nor a durable delivery queue.
"""

from contextvars import ContextVar
import hashlib
from pathlib import Path
import time
import uuid

from plaina.api import ApiError, DispatchRefused, detached, encode, require_capabilities, validate_record, validate_schema


MAX_BATCH = 64
MAX_COMMANDS = 128
INTERFACE_SHA256 = "e30c041e48703339a64c84fc817d5ed79d9ce14004eb0f98ff8e048f7c88dfa3"
DEFAULT_BOUNDS = {"batch": 64, "commands": 16, "bytes": 262144,
                  "milliseconds": 1000, "depth": 1}
_CEILINGS = {"batch": MAX_BATCH, "commands": 32, "bytes": 1048576,
             "milliseconds": 30000, "depth": 4}
_ACTIVE = ContextVar("plaina_event_ticks", default=())
_STRING = {"type": "string", "minLength": 1, "maxLength": 256}
_REF = {"type": "object", "required": ["workspace", "object"],
        "additionalProperties": False,
        "properties": {"workspace": _STRING, "object": _STRING}}
_HINT = {"type": "object", "required": ["ref", "revision", "kind", "command_id"],
         "additionalProperties": False,
         "properties": {"ref": _REF, "revision": _STRING, "kind": _STRING,
                        "command_id": {"anyOf": [{"type": "null"}, {"type": "string", "minLength": 1}]}}}
_SELECTOR = {"type": "object", "required": ["refs", "kinds"],
             "additionalProperties": False,
             "properties": {"refs": {"type": "array", "minItems": 1,
                                      "maxItems": MAX_BATCH, "items": _REF},
                            "kinds": {"type": "array", "minItems": 1,
                                       "maxItems": MAX_BATCH, "items": _STRING}}}
_BATCH = {"type": "object", "required": ["changes", "cursor", "reset"],
          "additionalProperties": False,
          "properties": {"changes": {"type": "array", "maxItems": MAX_BATCH,
                                      "items": _HINT},
                         "cursor": _STRING, "reset": {"type": "boolean"}}}
_CHANGES_REQUEST = {"type": "object", "required": ["cursor", "limit"],
                    "additionalProperties": False,
                    "properties": {"cursor": {"anyOf": [{"type": "null"}, _STRING]},
                                   "limit": {"type": "integer", "minimum": 1,
                                             "maximum": MAX_BATCH}}}
STATE_SCHEMA = {
    "type": "object", "required": ["version", "cursor", "observed", "commands"],
    "additionalProperties": False,
    "properties": {
        "version": {"const": 1},
        "cursor": {"anyOf": [{"type": "null"}, _STRING]},
        "observed": {"type": "array", "maxItems": MAX_BATCH, "items": {
            "type": "object", "required": ["ref", "revision"],
            "additionalProperties": False,
            "properties": {"ref": _REF, "revision": _STRING,
                           "state_revision": _STRING, "graph_revision": _STRING}}},
        "commands": {"type": "object", "maxProperties": MAX_COMMANDS,
                     "additionalProperties": {
                         "type": "object", "required": ["fingerprint", "status", "receipt"],
                         "additionalProperties": False,
                         "properties": {
                             "fingerprint": {"type": "string", "pattern": "^[0-9a-f]{64}$"},
                             "status": {"enum": ["pending", "accepted", "rejected"]},
                             "receipt": {"anyOf": [{"type": "null"}, {"type": "object"}]}}}}}}


def initial_state():
    return {"version": 1, "cursor": None, "observed": [], "commands": {}}


def _key(ref):
    return ref["workspace"], ref["object"]


def _stamp(snapshot):
    result = {"ref": snapshot["ref"], "revision": snapshot["revision"]}
    for name in ("state_revision", "graph_revision"):
        if name in snapshot["body"]:
            result[name] = snapshot["body"][name]
    return result


def _hint_revision(snapshot, kind):
    if kind in ("state", "graph"):
        return snapshot["body"].get(kind + "_revision")
    return snapshot["revision"]


def _validate_selection(schema, value, message):
    try:
        validate_schema(schema, value, "invalid_selection")
    except ApiError as error:
        if error.error["code"] != "invalid_selection":
            raise
        raise ApiError("invalid_selection", message) from None


def _selector(selector):
    _validate_selection(_SELECTOR, selector, "Selector requires nonempty bounded refs and kinds")
    refs = {_key(ref) for ref in selector["refs"]}
    if len(refs) != len(selector["refs"]) or len(set(selector["kinds"])) != len(selector["kinds"]):
        raise ApiError("invalid_selection", "Selector entries must be unique")
    return refs, set(selector["kinds"])


def match(event, selector):
    """Match exact selected references/kinds, without interpreting a hint as truth."""
    refs, kinds = _selector(selector)
    _validate_selection(_HINT, event, "Event requires ref, revision, kind and nullable command_id")
    return _key(event["ref"]) in refs and event["kind"] in kinds


def project(event, fields):
    """Select raw fields without formatting, mutating or executing their contents."""
    _validate_selection(_HINT, event, "Event requires ref, revision, kind and nullable command_id")
    if (type(fields) is not list or not fields or len(fields) > 4
            or any(type(field) is not str or field not in event for field in fields)
            or len(set(fields)) != len(fields)):
        raise ApiError("invalid_selection", "Project requires unique hint field names")
    return detached({field: event[field] for field in fields})


def select(batch, selector):
    """Return selected raw hints. Reset stays visible and never creates events."""
    refs, kinds = _selector(selector)
    _validate_selection(_BATCH, batch, "Batch requires bounded changes, a cursor and a boolean reset")
    if len(encode(batch)) > 262144:
        raise ApiError("size_limit", "Event batch exceeds the pure selection byte bound")
    return detached({**batch, "changes": [event for event in batch["changes"]
                     if _key(event["ref"]) in refs and event["kind"] in kinds]})


def changes(runtime, request):
    """Read one bounded hint page; the caller alone owns cursor progression."""
    _validate_selection(_CHANGES_REQUEST, request, "Changes requires exactly cursor and limit")
    # JSON Schema also admits integral floats; this boundary requires Python int.
    if type(request["limit"]) is not int:
        raise ApiError("invalid_selection", "Change limit must be a built-in integer")
    result = runtime.changes(request["cursor"], request["limit"])
    if type(result) is dict and "error" in result:
        validate_record("Failure", result, "invalid_result")
        _require(result)
    validate_schema(_BATCH, result, "invalid_result")
    if len(result["changes"]) > request["limit"]:
        raise ApiError("size_limit", "Change boundary exceeded the requested batch bound")
    if len(encode(result)) > 262144:
        raise ApiError("size_limit", "Event batch exceeds the selection byte bound")
    return detached(result)


class _Budget:
    def __init__(self, bounds, clock):
        self.bounds = dict(DEFAULT_BOUNDS)
        if type(bounds) is not dict or set(bounds) - set(_CEILINGS):
            raise ApiError("invalid_selection", "Unknown trigger bound")
        self.bounds.update(bounds)
        for name, ceiling in _CEILINGS.items():
            value = self.bounds[name]
            if type(value) is not int or not 1 <= value <= ceiling:
                raise ApiError("invalid_selection", "Trigger bounds must be positive bounded integers")
        self.clock = clock
        self.deadline = clock() + self.bounds["milliseconds"] / 1000
        self.used = 0

    def check(self, value=None):
        if self.clock() >= self.deadline:
            raise ApiError("deadline", "Trigger deadline stops new admission")
        if value is not None:
            self.used += len(encode(value))
            if self.used > self.bounds["bytes"]:
                raise ApiError("size_limit", "Trigger cumulative JSON byte bound exceeded")
        return value


def _require(result):
    if result.get("error") is not None:
        error = result["error"]
        raise ApiError(error["code"], error["message"], error["refs"])
    return result


class _InvalidCommands(ApiError):
    """Distinguish corrupt retained evidence from an unknown fresh invocation."""


def _validate_commands(commands):
    try:
        for identity, entry in commands.items():
            if not identity:
                raise ApiError("invalid_state", "Empty command identity")
            receipt = entry["receipt"]
            if entry["status"] == "pending":
                if receipt is not None:
                    raise ApiError("invalid_state", "Pending command has a receipt")
            else:
                validate_record("Receipt", receipt, "invalid_state")
                if receipt["command_id"] != identity or receipt["disposition"] != entry["status"]:
                    raise ApiError("invalid_state", "Contradictory command receipt")
    except ApiError:
        raise _InvalidCommands("invalid_state", "Trigger command ledger is inconsistent; inspect and correct the owner state") from None


def _cell(runtime, owner, budget):
    snapshot = _require(budget.check(runtime.inspect(owner)))
    state = snapshot["body"]["state"]
    validate_schema(STATE_SCHEMA, state)
    if len(encode(state)) > 65536:
        raise ApiError("size_limit", "Trigger state cell exceeds 64 KiB")
    _validate_commands(state["commands"])
    keys = [_key(item["ref"]) for item in state["observed"]]
    if len(set(keys)) != len(keys):
        raise ApiError("invalid_state", "Trigger observations must have unique references")
    return snapshot, detached(state)


def _save(runtime, owner, snapshot, state, budget):
    validate_schema(STATE_SCHEMA, state)
    if len(encode(state)) > 65536:
        raise ApiError("size_limit", "Trigger state cell is full; reconcile before changing ownership")
    _validate_commands(state["commands"])
    command = {"id": "events-state-" + uuid.uuid4().hex, "op": "state.compare_set",
               "args": {"instance": owner, "expected_revision": snapshot["body"]["state_revision"],
                        "value": state}}
    budget.check(command)
    return _require(budget.check(runtime.invoke(command)))


def _authorizations(authorizations, selected, excluded, budget):
    if type(authorizations) is not list or len(authorizations) > budget.bounds["commands"]:
        raise ApiError("size_limit", "Too many authorized commands for one tick")
    ids = set()
    targets = set()
    for authorization in authorizations:
        if type(authorization) is not dict or set(authorization) != {"source", "command"}:
            raise ApiError("invalid_selection", "Authorization requires source and exact command")
        validate_record("Ref", authorization["source"])
        command = authorization["command"]
        validate_record("Command", command)
        if (command["op"] != "execution.submit" or command["args"]["parent"] is not None
                or "clear_draft" in command["args"]):
            raise ApiError("unsupported_operation", "Trigger accepts selected root submissions only")
        target = _key(command["args"]["target"]["node"])
        if _key(authorization["source"]) not in selected or target in excluded:
            raise ApiError("invalid_selection", "Authorization is outside the selected source or targets itself")
        if command["id"] in ids:
            raise ApiError("invalid_selection", "Each command identity must occur once per tick")
        ids.add(command["id"])
        targets.add(target)
    if targets & selected:
        raise ApiError("invalid_selection", "Selected references must exclude all authorized targets")


def tick(runtime, owner, selector, authorizations, *, bounds=None, clock=time.monotonic):
    """Explicitly inspect one hint batch and submit only caller-authored commands.

    A pending record fences a fixed command id even if invoke raised or the host
    crashed. Inspect/reconcile it explicitly; this function never retries it.
    """
    budget = _Budget({} if bounds is None else bounds, clock)
    budget.check(require_capabilities(runtime, INTERFACE_SHA256,
                                     ("state.compare_set", "execution.submit")))
    owner, selector, authorizations = detached([owner, selector, authorizations])
    validate_record("Ref", owner)
    selected, _ = _selector(selector)
    active = _ACTIVE.get()
    if len(active) >= budget.bounds["depth"] or _key(owner) in active:
        raise ApiError("depth_limit", "Recursive trigger admission refused")
    excluded = set(active) | {_key(owner)}
    if selected & excluded:
        raise ApiError("invalid_selection", "Selected references must exclude trigger owners")
    budget.check([owner, selector, authorizations])
    _authorizations(authorizations, selected, excluded, budget)
    token = _ACTIVE.set(active + (_key(owner),))
    try:
        return _tick(runtime, owner, selector, authorizations, budget)
    finally:
        _ACTIVE.reset(token)


def _tick(runtime, owner, selector, authorizations, budget):
    try:
        snapshot, state = _cell(runtime, owner, budget)
    except _InvalidCommands as error:
        raise DispatchRefused(error.error["code"], error.error["message"]) from None
    for authorization in authorizations:
        command = authorization["command"]
        prior = state["commands"].get(command["id"])
        if prior and prior["fingerprint"] != hashlib.sha256(encode(command)).hexdigest():
            raise ApiError("command_conflict", "Command identity was already used for different contents")
    batch = _require(budget.check(runtime.changes(state["cursor"], budget.bounds["batch"])))
    if len(batch.get("changes", [])) > budget.bounds["batch"]:
        raise ApiError("size_limit", "Change boundary exceeded the requested batch bound")
    selection = select(batch, selector)
    refs = {_key(event["ref"]): event["ref"] for event in selection["changes"]}
    if batch["reset"]:
        refs = {_key(ref): ref for ref in selector["refs"]}
    truth = {key: _require(budget.check(runtime.inspect(ref))) for key, ref in refs.items()}
    observed = {_key(item["ref"]): item for item in state["observed"]}
    observed.update({key: _stamp(item) for key, item in truth.items()})
    state["observed"] = list(observed.values())
    state["cursor"] = batch["cursor"]
    # Observing/advancing and reserving/submitting are deliberately separate CASes.
    _save(runtime, owner, snapshot, state, budget)
    if batch["reset"]:
        return {"status": "reset", "cursor": batch["cursor"], "commands": []}
    current = {_key(event["ref"]) for event in selection["changes"]
               if event["revision"] == _hint_revision(truth[_key(event["ref"])], event["kind"])}
    results = []
    for authorization in authorizations:
        if _key(authorization["source"]) not in current:
            continue
        command = authorization["command"]
        snapshot, state = _cell(runtime, owner, budget)
        fingerprint = hashlib.sha256(encode(command)).hexdigest()
        prior = state["commands"].get(command["id"])
        if prior is not None:
            if prior["fingerprint"] != fingerprint:
                raise ApiError("command_conflict", "Command identity was already used for different contents")
            results.append({"id": command["id"], "status": prior["status"], "receipt": prior["receipt"]})
            continue
        if len(state["commands"]) == MAX_COMMANDS:
            raise ApiError("size_limit", "Command ledger is full; entries are never silently evicted")
        # Reinspect at the consequence boundary. A changed hint is not permission.
        source = _require(budget.check(runtime.inspect(authorization["source"])))
        if _stamp(source) != _stamp(truth[_key(authorization["source"])]):
            continue
        target = _require(budget.check(runtime.inspect(command["args"]["target"]["node"])))
        if target["body"]["definition"]["revision"] != command["args"]["expected_definition"]:
            raise ApiError("conflict", "Authorized target definition has changed")
        state["commands"][command["id"]] = {"fingerprint": fingerprint, "status": "pending", "receipt": None}
        _save(runtime, owner, snapshot, state, budget)
        try:
            budget.check(command)
            receipt = budget.check(runtime.invoke(command))
            validate_record("Receipt", receipt, "invalid_result")
            if receipt["command_id"] != command["id"]:
                raise ApiError("invalid_result", "Receipt does not acknowledge the submitted command", [owner])
            snapshot, state = _cell(runtime, owner, budget)
            pending = state["commands"].get(command["id"])
            if pending is None or pending["fingerprint"] != fingerprint or pending["status"] != "pending":
                raise ApiError("conflict", "Pending command observation changed during submission")
            state["commands"][command["id"]] = {"fingerprint": fingerprint,
                "status": receipt["disposition"], "receipt": receipt}
            _save(runtime, owner, snapshot, state, budget)
        except _InvalidCommands:
            raise
        except Exception:
            raise ApiError("dispatch_unknown", "Pending command has no verified matching acknowledgement; inspect executions and the sink before any retry", [owner]) from None
        results.append({"id": command["id"], "status": receipt["disposition"], "receipt": receipt})
    return {"status": "observed", "cursor": batch["cursor"], "commands": results}


def event_definition(code, operation):
    """Declare ordinary leaves using a retained source/digest/installed artifact."""
    inputs = {"select": ["batch", "selector"], "match": ["event", "selector"],
              "project": ["event", "fields"], "inspect": ["ref"],
              "changes": ["request"], "tick": ["request"]}
    if operation not in inputs:
        raise ApiError("invalid_declaration", "Unknown event operation")
    code = detached(code)
    code["entrypoint"] = "execute_" + operation
    validate_record("Code", code, "invalid_declaration")
    json_type = {"type": "object", "required": ["kind", "value"],
                 "properties": {"kind": {"const": "json"}, "value": {}}}
    ports = [{"id": name, "direction": "in", "mode": "value", "cardinality": "one",
              "type": detached(json_type)}
             for name in inputs[operation]]
    ports.append({"id": "value", "direction": "out", "mode": "value", "cardinality": "one", "type": detached(json_type)})
    behavior = "read" if operation in ("inspect", "changes") else "pure"
    state = {"schema": {"type": "object", "additionalProperties": False}, "initial": {}}
    effects = ["local_read"] if operation in ("inspect", "changes") else []
    if operation in ("tick", "changes"):
        ports.insert(0, {"id": "run", "direction": "in", "mode": "action", "cardinality": "one", "type": {"type": "null"}})
    else:
        ports.append({"id": "run", "direction": "in", "mode": "action", "cardinality": "one", "type": {"type": "null"}})
    if operation == "tick":
        behavior, effects = "explicit", ["local_read", "local_commit", "inference"]
        state = {"schema": detached(STATE_SCHEMA), "initial": initial_state()}
    return {"ports": ports, "defaults": {}, "execution": {"behavior": behavior, "effects": effects},
            "state": state, "implementation": {"kind": "python", "code": code}}


def _installed(context):
    # Captured leaves delegate to the matching installed module so recursive
    # library/node calls share one foreground depth guard, never a second loop.
    from plaina import events
    definition = _require(context.runtime.inspect(context.definition["ref"]))["body"]
    expected = definition["implementation"]["code"]["sha256"]
    if hashlib.sha256(Path(events.__file__).read_bytes()).hexdigest() != expected:
        raise ApiError("integrity_error", "Installed event source differs from captured declaration")
    return events


def execute_select(context, inputs):
    return {"value": {"kind": "json", "value": _installed(context).select(
        inputs["batch"]["value"]["value"], inputs["selector"]["value"]["value"])}}


def execute_match(context, inputs):
    return {"value": {"kind": "json", "value": _installed(context).match(
        inputs["event"]["value"]["value"], inputs["selector"]["value"]["value"])}}


def execute_project(context, inputs):
    return {"value": {"kind": "json", "value": _installed(context).project(
        inputs["event"]["value"]["value"], inputs["fields"]["value"]["value"])}}


def execute_inspect(context, inputs):
    _installed(context)
    return {"value": {"kind": "json", "value": _require(context.runtime.inspect(inputs["ref"]["value"]["value"]))}}


def execute_changes(context, inputs):
    return {"value": {"kind": "json", "value": _installed(context).changes(
        context.runtime, inputs["request"]["value"]["value"])}}


def execute_tick(context, inputs):
    request = inputs["request"]["value"]["value"]
    if (type(request) is not dict or not {"selector", "authorizations"} <= set(request)
            or set(request) - {"selector", "authorizations", "bounds"}):
        raise ApiError("invalid_selection", "Tick requires selector, authorizations and optional bounds")
    result = _installed(context).tick(context.runtime, context.instance, request["selector"],
                                    request["authorizations"], bounds=request.get("bounds"))
    return {"value": {"kind": "json", "value": result}}
