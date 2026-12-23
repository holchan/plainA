"""Resolve a command decision into a request for the saved-output reader."""

from plaina.api import ApiError, detached, validate_record
from plaina.serialization import Limits, SerializationError, decode_json, encode_json


_REQUEST_LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=16384)


def _port(name, direction, payload):
    schema = {"type": "object", "required": ["kind", "value"], "additionalProperties": False,
              "properties": {"kind": {"const": "json"}, "value": payload}}
    return {"id": name, "direction": direction, "type": schema,
            "mode": "value", "cardinality": "one"}


def receipt_selection_definition(code):
    """Declare an inert local read using a retained copy of this module."""
    code = detached(code)
    code["entrypoint"] = "execute"
    return {
        "ports": [
            _port("request", "in", {}),
            {"id": "run", "direction": "in", "type": {"type": "null"},
             "mode": "action", "cardinality": "one"},
            _port("decision", "out", {}),
            _port("ready", "out", {"type": "boolean"}),
            _port("selection", "out", {}),
        ],
        "defaults": {},
        "state": {"schema": {"type": "object", "additionalProperties": False}, "initial": {}},
        "execution": {"behavior": "read", "effects": ["local_read"]},
        "implementation": {"kind": "python", "code": code},
    }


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


def _selection(decision, lookup, port):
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
    if (receipt["disposition"] != "accepted" or receipt["error_code"] is not None
            or set(receipt["refs"]) != {"execution"}):
        return None
    execution = receipt["refs"]["execution"]
    try:
        validate_record("Ref", execution)
    except ApiError:
        return None
    if execution["workspace"] != lookup["workspace"]:
        return None
    return {"execution": execution, "port": port}


def execute(context, inputs):
    """Read one decision, without probing the execution, its ports or its provider."""
    inputs = _bounded(inputs, request=True)
    if type(inputs) is not dict or set(inputs) != {"request"}:
        raise ApiError("invalid_selection", "Expected one receipt request")
    request = _json(inputs["request"], "invalid_selection")
    if (type(request) is not dict or set(request) != {"workspace", "command_id", "port"}
            or type(request["port"]) is not str or not request["port"]):
        raise ApiError("invalid_selection", "Expected workspace, command_id and a nonempty port")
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
    selection = _selection(_json(observation, "integrity_error"), lookup, request["port"])
    return _bounded({
        "decision": observation,
        "ready": {"value": {"kind": "json", "value": selection is not None},
                  "sources": observation["sources"]},
        "selection": {"value": {"kind": "json", "value": selection},
                      "sources": observation["sources"]},
    })
