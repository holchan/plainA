"""Explicit, noncoercing bridges between generic JSON and typed value ports."""

from plaina.api import ApiError, detached, validate_record
from plaina.serialization import Limits, SerializationError, decode_json, encode_json

__all__ = ["adapt_value", "adapter_definition"]

_LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=16384)
_OPERATIONS = (
    "json_to_text", "text_to_json", "json_to_number", "number_to_json",
    "json_to_boolean", "boolean_to_json", "json_to_string_map", "string_map_to_json",
)


def _operation(operation):
    if type(operation) is not str or operation not in _OPERATIONS:
        raise ApiError("invalid_declaration", "Unknown value adapter operation")


def _checked_value(value):
    # Validate the entire original object before detaching: a codec must not
    # normalize subclasses, overlook unused fields or mask a later invalid value.
    try:
        result = decode_json(encode_json(value, limits=_LIMITS), limits=_LIMITS)
    except SerializationError as error:
        if error.code in ("byte_limit", "depth_limit", "value_limit", "number_limit"):
            code = "size_limit"
        elif error.code in ("invalid_unicode", "invalid_utf8"):
            code = "invalid_utf8"
        else:
            code = "invalid_command"
        raise ApiError(code, "Value adapter rejected: " + code) from None
    # Keep the public Value contract and Runtime's existing bounds as well.
    validate_record("Value", result)
    return result


def adapt_value(value, operation):
    """Return a detached tagged Value after a checked representation change.

    Text bridges change only the tag. Number, boolean and string-map bridges
    keep the JSON tag and payload; their declarations change the port schema.
    No operation parses strings, coerces values or resolves references.
    """
    _operation(operation)
    value = _checked_value(value)
    expected_kind = "text" if operation == "text_to_json" else "json"
    payload = value["value"]
    family = {"json_to_text": "text", "text_to_json": "text",
              "json_to_number": "number", "number_to_json": "number",
              "json_to_boolean": "boolean", "boolean_to_json": "boolean",
              "json_to_string_map": "string_map", "string_map_to_json": "string_map"}[operation]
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


def _value_type(kind, payload):
    return {"type": "object", "required": ["kind", "value"],
            "additionalProperties": False,
            "properties": {"kind": {"const": kind}, "value": payload}}


def adapter_definition(code, operation):
    """Construct a detached pure declaration; publication belongs to Runtime."""
    _operation(operation)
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
    }
    narrowing = operation.startswith("json_to_")
    family = {"json_to_text": "text", "text_to_json": "text",
              "json_to_number": "number", "number_to_json": "number",
              "json_to_boolean": "boolean", "boolean_to_json": "boolean",
              "json_to_string_map": "string_map", "string_map_to_json": "string_map"}[operation]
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


def _execute(inputs, operation):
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
