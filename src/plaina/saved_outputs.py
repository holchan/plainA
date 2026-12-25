"""Ordinary read nodes for exact saved execution outputs."""

from plaina.api import ApiError, check_schema, detached, validate_record
from plaina.serialization import Limits, SerializationError, decode_json, encode_json


_REQUEST_LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=16384)
_KINDS = {"text", "json", "ref", "capture"}
_UNSET = object()


def _bounded_copy(value, *, selection=False):
    try:
        limits = _REQUEST_LIMITS if selection else Limits()
        encoded = encode_json(value, limits=limits)
        return decode_json(encoded, limits=limits)
    except SerializationError as error:
        if error.code == "invalid_unicode":
            code = "invalid_utf8"
        elif error.code in ("byte_limit", "depth_limit", "value_limit"):
            code = "size_limit"
        else:
            code = "invalid_selection" if selection else "invalid_result"
        raise ApiError(code, "Saved output selection or result exceeds its supported JSON boundary") from None


def _value_type(kind, payload):
    return {"type": "object", "required": ["kind", "value"],
            "additionalProperties": False,
            "properties": {"kind": {"const": kind}, "value": payload}}


def _ref_value_type(kind):
    ref = {"type": "object", "required": ["workspace", "object"],
           "additionalProperties": False,
           "properties": {"workspace": {"type": "string", "minLength": 1},
                          "object": {"type": "string", "minLength": 1}}}
    return _value_type(kind, ref)


def _json_output_type(schema):
    schema = detached(schema)
    check_schema(schema)
    if (type(schema) is not dict or schema.get("type") != "object"
            or schema.get("additionalProperties") is not False
            or set(schema.get("required", ())) != {"kind", "value"}
            or set(schema.get("properties", {})) != {"kind", "value"}):
        raise ApiError("invalid_declaration", "Expected a complete tagged JSON Value schema")
    tag = schema["properties"]["kind"]
    if type(tag) is not dict or tag.get("const") != "json":
        raise ApiError("invalid_declaration", "Saved JSON output must declare kind as constant json")
    return schema


def saved_output_definition(code, kind, *, value_schema=_UNSET):
    """Declare a typed reader for one exact saved execution output port.

    The entrypoint fixes the kind. JSON readers can pin a complete Value
    schema; Runtime checks the selected observation against the output port.
    """
    if type(kind) is not str or kind not in _KINDS:
        raise ApiError("invalid_declaration", "Unsupported saved output value kind")
    if value_schema is not _UNSET and kind != "json":
        raise ApiError("invalid_declaration", "Only saved JSON readers accept a value schema")
    output_type = {
        "text": _value_type("text", {"type": "string"}),
        "json": _value_type("json", {}) if value_schema is _UNSET else _json_output_type(value_schema),
        "ref": _ref_value_type("ref"),
        "capture": _ref_value_type("capture"),
    }[kind]
    return _read_definition(code, "execute_" + kind, output_type)


def saved_output_inventory_definition(code):
    """Declare a local read of the actual ports saved by one execution."""
    return _read_definition(code, "execute_inventory", _value_type("json", {}))


def _read_definition(code, entrypoint, output_type):
    code = detached(code)
    code["entrypoint"] = entrypoint
    definition = {
        "ports": [
            {"id": "request", "direction": "in", "type": _value_type("json", {}),
             "cardinality": "one", "mode": "value"},
            {"id": "run", "direction": "in", "type": {"type": "null"},
             "cardinality": "one", "mode": "action"},
            {"id": "value", "direction": "out", "type": output_type,
             "cardinality": "one", "mode": "value"},
        ],
        "defaults": {},
        "state": {"schema": {"type": "object", "additionalProperties": False},
                  "initial": {}},
        "execution": {"behavior": "read", "effects": ["local_read"]},
        "implementation": {"kind": "python", "code": code},
    }
    return detached(definition)


def _checked_result(result, record):
    result = _bounded_copy(result)
    if type(result) is dict and "error" in result:
        validate_record("Failure", result, "integrity_error")
        error = result["error"]
        raise ApiError(error["code"], error["message"], error["refs"])
    validate_record(record, result, "integrity_error")
    return result


def execute_inventory(context, inputs):
    """Project metadata and literal reader selections from a single snapshot."""
    inputs = _bounded_copy(inputs, selection=True)
    if type(inputs) is not dict or set(inputs) != {"request"}:
        raise ApiError("invalid_selection", "Expected one execution request")
    validate_record("Observation", inputs["request"], "invalid_selection")
    request = inputs["request"]["value"]
    if request["kind"] != "json":
        raise ApiError("invalid_selection", "Expected a tagged JSON execution reference")
    execution = request["value"]
    validate_record("Ref", execution, "invalid_selection")
    snapshot = _checked_result(context.runtime.inspect(execution), "Snapshot")
    body = snapshot["body"]
    validate_record("Execution", body, "integrity_error")
    refs = [body["target"]["node"], body["definition"]["ref"], body["closure"]]
    if body["parent"] is not None:
        refs.append(body["parent"]["execution"])
    if snapshot["ref"] != execution or any(ref["workspace"] != execution["workspace"] for ref in refs):
        raise ApiError("integrity_error", "Inconsistent execution snapshot")

    ports = []
    outputs = body["outputs"]
    if outputs is not None:
        for port in sorted(outputs):
            if not port:
                raise ApiError("integrity_error", "Saved output has an empty port ID")
            selection = {"execution": execution, "port": port}
            ports.append({"port": port, "kind": outputs[port]["value"]["kind"], "selection": selection})
    inventory = {"execution": execution, "revision": snapshot["revision"],
                 "definition": body["definition"], "status": body["status"],
                 "dispatch": body["dispatch"], "ports": ports}
    result = _bounded_copy({"value": {"kind": "json", "value": inventory}})
    for row in ports:
        _bounded_copy(row["selection"], selection=True)
    return result


def _read(context, inputs, kind):
    selection = _bounded_copy(inputs["request"]["value"]["value"], selection=True)
    if type(selection) is not dict or set(selection) != {"execution", "port"}:
        raise ApiError("invalid_selection", "Saved output selection requires execution and port")
    request = {"kind": "execution_output", **selection}
    try:
        validate_record("ReadRequest", request)
    except ApiError:
        raise ApiError("invalid_selection", "Saved output selection is not a valid execution and port") from None
    observation = _checked_result(context.runtime.read(request), "Observation")
    if observation["value"]["kind"] != kind:
        raise ApiError("invalid_result", "Saved execution output has a different value kind")
    # The leaf ABI maps output names to complete Observations.  Returning the
    # stored observation keeps its original sources; Runtime then adds the
    # consumed request and this reader definition as normal inherited evidence.
    return {"value": observation}


def execute_text(context, inputs):
    return _read(context, inputs, "text")


def execute_json(context, inputs):
    return _read(context, inputs, "json")


def execute_ref(context, inputs):
    return _read(context, inputs, "ref")


def execute_capture(context, inputs):
    return _read(context, inputs, "capture")
