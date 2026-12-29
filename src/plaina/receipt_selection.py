"""Recover saved outputs, publications and external registrations without replay."""

from pathlib import Path
import re

from plaina.api import ApiError, detached, encode, validate_record
from plaina.serialization import Limits, SerializationError, decode_json, encode_json
from plaina.sources import SourceError, reference_definition


_REQUEST_LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=16384)


def _port(name, direction, payload, kind="json"):
    schema = {"type": "object", "required": ["kind", "value"], "additionalProperties": False,
              "properties": {"kind": {"const": kind}, "value": payload}}
    return {"id": name, "direction": direction, "type": schema,
            "mode": "value", "cardinality": "one"}


def _definition(code, entrypoint, outputs, *, input_name="request"):
    code = detached(code)
    code["entrypoint"] = entrypoint
    return {
        "ports": [
            _port(input_name, "in", {}),
            {"id": "run", "direction": "in", "type": {"type": "null"},
             "mode": "action", "cardinality": "one"},
            _port("decision", "out", {}),
            _port("ready", "out", {"type": "boolean"}),
            *outputs,
        ],
        "defaults": {},
        "state": {"schema": {"type": "object", "additionalProperties": False}, "initial": {}},
        "execution": {"behavior": "read", "effects": ["local_read"]},
        "implementation": {"kind": "python", "code": code},
    }


def receipt_selection_definition(code):
    """Declare an inert local read using a retained copy of this module."""
    return _definition(code, "execute", [_port("selection", "out", {})])


def registration_readback_definition(code):
    """Declare an execution-keyed registration check with a Capture request output."""
    return _definition(code, "execute_registration", [
        _port("value", "out", {}), _port("request", "out", {}),
    ], input_name="execution")


def publication_receipt_definition(code):
    """Declare a local read of the File and capture named by one decision."""
    ref = {"type": "object", "required": ["workspace", "object"], "additionalProperties": False,
           "properties": {"workspace": {"type": "string", "minLength": 1},
                          "object": {"type": "string", "minLength": 1}}}
    return _definition(code, "execute_publication", [
        _port("pair", "out", {}), _port("file", "out", ref, "ref"),
        _port("capture", "out", detached(ref), "capture"),
    ])


def _bounded(value, *, request=False):
    limits = _REQUEST_LIMITS if request else Limits()
    try:
        return decode_json(encode_json(value, limits=limits), limits=limits)
    except SerializationError as error:
        if error.code == "invalid_unicode":
            code = "invalid_utf8"
        elif error.code in ("byte_limit", "depth_limit", "value_limit", "number_limit"):
            code = "size_limit"
        else:
            code = "invalid_selection" if request else "integrity_error"
        raise ApiError(code, "Receipt selection requires bounded strict JSON") from None


def _json(observation, code):
    validate_record("Observation", observation, code)
    if observation["value"]["kind"] != "json":
        raise ApiError(code, "Expected a tagged JSON observation")
    return observation["value"]["value"]


def _accepted_refs(decision, lookup):
    if (type(decision) is not dict or set(decision) != {"workspace", "command_id", "receipt"}
            or decision["workspace"] != lookup["workspace"]
            or decision["command_id"] != lookup["command_id"]):
        raise ApiError("integrity_error", "Command decision does not match the lookup")
    receipt = decision["receipt"]
    if receipt is None:
        return None
    if (type(receipt) is not dict
            or set(receipt) != {"command_id", "disposition", "refs", "cursor", "error_code"}
            or receipt["command_id"] != lookup["command_id"]
            or receipt["disposition"] not in ("accepted", "rejected")
            or type(receipt["cursor"]) is not str or type(receipt["refs"]) is not dict
            or (receipt["error_code"] is not None and type(receipt["error_code"]) is not str)):
        raise ApiError("integrity_error", "Invalid command receipt summary")
    if receipt["disposition"] == "accepted" and receipt["error_code"] is None:
        return receipt["refs"]
    return None


def _selection(refs, workspace, port):
    if refs is None or set(refs) != {"execution"}:
        return None
    execution = refs["execution"]
    try:
        validate_record("Ref", execution)
    except ApiError:
        return None
    if execution["workspace"] != workspace:
        return None
    return {"execution": execution, "port": port}


def _request(inputs):
    inputs = _bounded(inputs, request=True)
    if type(inputs) is not dict or set(inputs) != {"request"}:
        raise ApiError("invalid_selection", "Expected one receipt request")
    return _json(inputs["request"], "invalid_selection")


def _read_decision(context, request):
    lookup = {"kind": "command_receipt", "workspace": request["workspace"],
              "command_id": request["command_id"]}
    validate_record("ReadRequest", lookup, "invalid_selection")
    observation = _bounded(context.runtime.read(lookup))
    if type(observation) is dict and "error" in observation:
        validate_record("Failure", observation, "integrity_error")
        error = observation["error"]
        failure = ApiError(error["code"], error["message"], error["refs"])
        failure.error["evidence"] = error["evidence"]
        raise failure
    return observation, _accepted_refs(_json(observation, "integrity_error"), lookup)


def _outputs(observation, name, selection):
    return {
        "decision": observation,
        "ready": {"value": {"kind": "json", "value": selection is not None},
                  "sources": observation["sources"]},
        name: {"value": {"kind": "json", "value": selection}, "sources": observation["sources"]},
    }


def execute(context, inputs):
    """Read one decision, without probing the execution, its ports or its provider."""
    request = _request(inputs)
    if (type(request) is not dict or set(request) != {"workspace", "command_id", "port"}
            or type(request["port"]) is not str or not request["port"]):
        raise ApiError("invalid_selection", "Expected workspace, command_id and a nonempty port")
    observation, refs = _read_decision(context, request)
    selection = _selection(refs, request["workspace"], request["port"])
    return _bounded(_outputs(observation, "selection", selection))


def _inspect_snapshot(runtime, ref):
    snapshot = _bounded(runtime.inspect(ref))
    if type(snapshot) is dict and "error" in snapshot:
        validate_record("Failure", snapshot, "integrity_error")
        error = snapshot["error"]
        failure = ApiError(error["code"], error["message"], error["refs"])
        failure.error["evidence"] = error["evidence"]
        raise failure
    validate_record("Snapshot", snapshot, "integrity_error")
    return snapshot


def _publication_pair(runtime, workspace, refs):
    if refs is None or set(refs) != {"file", "capture"} or refs["file"] == refs["capture"]:
        return None
    for ref in refs.values():
        validate_record("Ref", ref, "integrity_error")
        if ref["workspace"] != workspace:
            return None
    published = _inspect_snapshot(runtime, refs["file"])
    initial = _inspect_snapshot(runtime, refs["capture"])
    body = published["body"]
    if (published["ref"] != refs["file"] or type(body) is not dict or body.get("kind") != "file"
            or body.get("owned") is not True or body.get("immutable") is not True
            or body.get("encoding") != "utf-8"):
        return None
    validate_record("Ref", body.get("owner"), "integrity_error")
    digest = body.get("sha256")
    if (body["owner"]["workspace"] != workspace or type(digest) is not str
            or not re.fullmatch("[0-9a-f]{64}", digest)
            or initial["ref"] != refs["capture"] or initial["revision"] != digest
            or initial["body"] != {"kind": "capture", "file": refs["file"], "encoding": "utf-8",
                                   "sha256": digest, "selection": None, "parent": None, "derived_from": []}):
        return None
    return refs


def execute_publication(context, inputs):
    """Verify the recorded pair by identity and metadata, without opening a path."""
    request = _request(inputs)
    if type(request) is not dict or set(request) != {"workspace", "command_id"}:
        raise ApiError("invalid_selection", "Expected workspace and command_id")
    observation, refs = _read_decision(context, request)
    pair = _publication_pair(context.runtime, request["workspace"], refs)
    outputs = _outputs(observation, "pair", pair)
    if pair is not None:
        for name, kind in (("file", "ref"), ("capture", "capture")):
            outputs[name] = {"value": {"kind": kind, "value": pair[name]}, "sources": observation["sources"]}
    return _bounded(outputs)


def _check_registration_pin(runtime, closure, owner, pin):
    captured = _inspect_snapshot(runtime, closure)
    body = captured["body"]
    if (captured["ref"] != closure or type(body) is not dict or body.get("kind") != "closure"
            or type(body.get("nodes")) is not dict):
        raise ApiError("integrity_error", "Invalid registration closure")
    node = body["nodes"].get(owner["object"])
    instance = node.get("instance") if type(node) is dict else None
    if (type(instance) is not dict or node.get("ref") != owner or instance.get("kind") != "instance"
            or instance.get("definition") != pin or instance.get("implementation_kind") != "python"):
        raise ApiError("integrity_error", "Registration target differs from its execution pin")
    definition = _inspect_snapshot(runtime, pin["ref"])
    declared = definition["body"]
    validate_record("Definition", declared, "integrity_error")
    if (definition["ref"] != pin["ref"] or definition["revision"] != pin["revision"]
            or encode(declared) != encode(node.get("definition"))):
        raise ApiError("integrity_error", "Registration definition differs from its execution pin")
    code = declared["implementation"].get("code")
    if (code is None or code["source"]["workspace"] != owner["workspace"]
            or encode(declared) != encode(reference_definition(code))):
        raise ApiError("invalid_selection", "Expected the pinned File reference action")


def _registration_action(runtime, execution):
    snapshot = _inspect_snapshot(runtime, execution)
    action = snapshot["body"]
    validate_record("Execution", action, "invalid_selection")
    owner = action["target"]["node"]
    refs = (owner, action["definition"]["ref"], action["closure"])
    if snapshot["ref"] != execution or any(ref["workspace"] != execution["workspace"] for ref in refs):
        raise ApiError("integrity_error", "Registration execution references do not match")
    inputs = _bounded(action["inputs"], request=True)
    if (action["target"]["port"] != "run" or set(inputs) != {"path"}
            or inputs["path"]["value"]["kind"] != "text"):
        raise ApiError("invalid_selection", "Expected a File reference action with one Text path")
    path = inputs["path"]["value"]["value"]
    if len(path) > 4096 or "\x00" in path or not Path(path).is_absolute():
        raise ApiError("invalid_selection", "Expected an absolute registration path")
    _check_registration_pin(runtime, action["closure"], owner, action["definition"])
    return action, owner, path


def execute_registration(context, inputs):
    """Read independent dispatch, command and FileStore evidence for one occurrence."""
    inputs = _bounded(inputs, request=True)
    if type(inputs) is not dict or set(inputs) != {"execution"}:
        raise ApiError("invalid_selection", "Expected only the registration execution")
    execution = _json(inputs["execution"], "invalid_selection")
    validate_record("Ref", execution, "invalid_selection")
    action, owner, path = _registration_action(context.runtime, execution)
    command_id = "reference:" + execution["object"]
    lookup = {"workspace": execution["workspace"], "command_id": command_id}
    decision, accepted = _read_decision(context, lookup)
    receipt = decision["value"]["value"]["receipt"]
    try:
        registered = context.runtime.sources.reference_result(command_id, owner=owner, path=path)
    except SourceError as error:
        raise ApiError(error.error["code"], "Cannot verify the original File registration",
                       error.error["refs"]) from error
    if registered is not None:
        if type(registered) is not dict or set(registered) != {"file"}:
            raise ApiError("integrity_error", "Invalid registration result")
        validate_record("Ref", registered["file"], "integrity_error")
        if (registered["file"]["workspace"] != execution["workspace"]
                or (receipt and receipt["disposition"] == "accepted" and accepted != registered)):
            raise ApiError("integrity_error", "File registration evidence disagrees")
    report = {"execution": execution, "target": action["target"], "definition": action["definition"],
              "status": action["status"], "dispatch": action["dispatch"], "command_id": command_id,
              "inner_disposition": receipt["disposition"] if receipt else None,
              "registration": "registered" if registered else "unknown"}
    values = {"value": report, "ready": registered is not None}
    if registered is not None:
        values["request"] = registered
    sources = [{"kind": "definition", **action["definition"]}]
    outputs = {name: {"value": {"kind": "json", "value": value}, "sources": sources}
               for name, value in values.items()}
    return _bounded({"decision": decision, **outputs})
