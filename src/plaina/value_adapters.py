"""Explicit, noncoercing bridges between generic JSON and typed value ports."""

from plaina.api import ApiError, detached, validate_record
from plaina.serialization import Limits, SerializationError, decode_json, encode_json

__all__ = ["adapt_value", "adapter_definition"]

_LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=16384)
_BRIDGE_LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=32768)
_BRIDGES = (
    "json_to_octets", "octets_to_json", "json_to_ref", "ref_to_json",
    "json_to_capture", "capture_to_json",
)
_OPERATIONS = (
    "json_to_text", "text_to_json", "json_to_number", "number_to_json",
    "json_to_boolean", "boolean_to_json", "json_to_string_map", "string_map_to_json",
) + _BRIDGES


def _family(operation):
    if type(operation) is not str or operation not in _OPERATIONS:
        raise ApiError("invalid_declaration", "Unknown value adapter operation")
    return operation.removeprefix("json_to_").removesuffix("_to_json")


def _checked_copy(value, limits):
    # Validate the entire original object before detaching: a codec must not
    # normalize subclasses, overlook unused fields or mask a later invalid value.
    try:
        return decode_json(encode_json(value, limits=limits), limits=limits)
    except SerializationError as error:
        if error.code in ("byte_limit", "depth_limit", "value_limit", "number_limit"):
            code = "size_limit"
        elif error.code in ("invalid_unicode", "invalid_utf8"):
            code = "invalid_utf8"
        else:
            code = "invalid_command"
        raise ApiError(code, "Value adapter rejected: " + code) from None


def _checked_value(value, limits=_LIMITS):
    result = _checked_copy(value, limits)
    # Keep the public Value contract and Runtime's existing bounds as well.
    validate_record("Value", result)
    return result


def adapt_value(value, operation):
    """Return a detached tagged Value after a checked representation change.

    Text, Ref and Capture bridges change only the tag. Other bridges keep
    the JSON tag and payload while changing the declared port schema.
    No operation parses strings, coerces values or resolves references.
    """
    family = _family(operation)
    if operation in _BRIDGES:
        return _adapt_bridge(value, family, operation.startswith("json_to_"))
    value = _checked_value(value)
    expected_kind = "text" if operation == "text_to_json" else "json"
    payload = value["value"]
    admissible = (
        type(payload) is str if family == "text" else
        type(payload) in (int, float) if family == "number" else
        type(payload) is bool if family == "boolean" else
        type(payload) is dict
        and all(type(key) is str and type(item) is str for key, item in payload.items())
    )
    if value["kind"] != expected_kind or not admissible:
        raise ApiError("invalid_command", "Value adapter requires its declared payload family")
    return _checked_value({"kind": "text" if operation == "json_to_text" else "json",
                           "value": payload})


def _adapt_bridge(value, family, narrowing):
    value = _checked_value(value, _BRIDGE_LIMITS)
    typed_kind = "json" if family == "octets" else family
    if value["kind"] != ("json" if narrowing else typed_kind):
        raise ApiError("invalid_command", "Value adapter requires its declared payload family")
    payload = value["value"]
    if family == "octets":
        if (type(payload) is not list
                or any(type(item) is not int or not 0 <= item <= 255 for item in payload)):
            raise ApiError("invalid_command", "Value adapter requires integer octets")
        if len(payload) > 16384:
            raise ApiError("size_limit", "Value adapter rejected: size_limit")
    else:
        validate_record("Ref", payload)
    return _checked_value({"kind": typed_kind if narrowing else "json", "value": payload},
                          _BRIDGE_LIMITS)


def _value_type(kind, payload):
    return {"type": "object", "required": ["kind", "value"],
            "additionalProperties": False,
            "properties": {"kind": {"const": kind}, "value": payload}}


def adapter_definition(code, operation):
    """Construct a detached pure declaration; publication belongs to Runtime."""
    family = _family(operation)
    validate_record("Code", code, "invalid_declaration")
    code = detached(code)
    code["entrypoint"] = "execute_" + operation
    generic = _value_type("json", {})
    shapes = {
        "text": _value_type("text", {"type": "string"}),
        "number": _value_type("json", {"type": "number"}),
        "boolean": _value_type("json", {"type": "boolean"}),
        "string_map": _value_type("json", {
            "type": "object", "additionalProperties": {"type": "string"}}),
        "octets": _value_type("json", {"type": "array", "items": {
            "type": "integer", "minimum": 0, "maximum": 255}}),
    }
    ref = {"type": "object", "required": ["workspace", "object"],
           "additionalProperties": False, "properties": {
               "workspace": {"type": "string", "minLength": 1},
               "object": {"type": "string", "minLength": 1}}}
    shapes.update({kind: _value_type(kind, ref) for kind in ("ref", "capture")})
    narrowing = operation.startswith("json_to_")
    source, target = (generic, shapes[family]) if narrowing else (shapes[family], generic)
    return detached({
        "ports": [
            {"id": "input", "direction": "in", "mode": "value",
             "cardinality": "one", "type": source},
            {"id": "run", "direction": "in", "mode": "action",
             "cardinality": "one", "type": {"type": "null"}},
            {"id": "value", "direction": "out", "mode": "value",
             "cardinality": "one", "type": target},
        ],
        "defaults": {},
        "state": {"schema": {"type": "object", "additionalProperties": False}, "initial": {}},
        "execution": {"behavior": "pure", "effects": []},
        "implementation": {"kind": "python", "code": code},
    })


def _validate_bridge_source(source):
    validate_record("Source", source)
    if "sha256" in source:
        digest = source["sha256"]
        if len(digest) != 64 or any(character not in "0123456789abcdef" for character in digest):
            raise ApiError("invalid_command", "Value adapter requires a valid Source digest")
    if "selection" in source:
        start, end = source["selection"]["start"], source["selection"]["end"]
        if type(start) is not int or type(end) is not int or not 0 <= start <= end:
            raise ApiError("invalid_command", "Value adapter requires a valid Source selection")


def _execute(inputs, operation):
    if operation in _BRIDGES:
        inputs = _checked_copy(inputs, _BRIDGE_LIMITS)
        if type(inputs) is not dict or set(inputs) != {"input"}:
            raise ApiError("invalid_command", "Value adapter requires one input Observation")
        validate_record("Observation", inputs["input"])
        for source in inputs["input"]["sources"]:
            _validate_bridge_source(source)
        return _checked_copy({"value": adapt_value(inputs["input"]["value"], operation)},
                             _BRIDGE_LIMITS)
    try:
        value = inputs["input"]["value"]
    except (KeyError, TypeError):
        raise ApiError("invalid_command", "Value adapter requires an input Observation") from None
    return {"value": adapt_value(value, operation)}


def execute_json_to_text(context, inputs):
    return _execute(inputs, "json_to_text")


def execute_text_to_json(context, inputs):
    return _execute(inputs, "text_to_json")


def execute_json_to_number(context, inputs):
    return _execute(inputs, "json_to_number")


def execute_number_to_json(context, inputs):
    return _execute(inputs, "number_to_json")


def execute_json_to_boolean(context, inputs):
    return _execute(inputs, "json_to_boolean")


def execute_boolean_to_json(context, inputs):
    return _execute(inputs, "boolean_to_json")


def execute_json_to_string_map(context, inputs):
    return _execute(inputs, "json_to_string_map")


def execute_string_map_to_json(context, inputs):
    return _execute(inputs, "string_map_to_json")


def execute_json_to_octets(context, inputs):
    return _execute(inputs, "json_to_octets")


def execute_octets_to_json(context, inputs):
    return _execute(inputs, "octets_to_json")


def execute_json_to_ref(context, inputs):
    return _execute(inputs, "json_to_ref")


def execute_ref_to_json(context, inputs):
    return _execute(inputs, "ref_to_json")


def execute_json_to_capture(context, inputs):
    return _execute(inputs, "json_to_capture")


def execute_capture_to_json(context, inputs):
    return _execute(inputs, "capture_to_json")
