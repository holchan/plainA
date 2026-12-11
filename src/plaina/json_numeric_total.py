"""Total one decoded numeric array through the ordinary pure leaf ABI."""

from plaina.api import ApiError, detached
from plaina.math_nodes import sum_values
from plaina.serialization import Limits, SerializationError, decode_json, encode_json

__all__ = ["total_values", "total_definition", "execute_total"]

_LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=16384)
_MESSAGES = {
    "invalid_command": "Total requires an array of finite built-in numbers",
    "invalid_utf8": "Total requires strict Unicode",
    "size_limit": "Total exceeds a resource limit",
}


def _copy(value):
    try:
        return decode_json(encode_json(value, limits=_LIMITS), limits=_LIMITS)
    except SerializationError as error:
        if error.code in {"byte_limit", "depth_limit", "value_limit", "number_limit"}:
            code = "size_limit"
        elif error.code in {"invalid_unicode", "invalid_utf8"}:
            code = "invalid_utf8"
        else:
            code = "invalid_command"
        raise ApiError(code, _MESSAGES[code]) from None


def total_values(values):
    """Validate and detach the entire array, then fold left from integer zero.

    Accept at most 1024 finite built-in int/float values, excluding booleans.
    The combined request and complete tagged result use strict JSON budgets.
    No operand is coerced, sorted, skipped or modified.
    """
    request = _copy({"values": values})
    values = request["values"]
    if type(values) is not list:
        raise ApiError("invalid_command", _MESSAGES["invalid_command"])
    if len(values) > 1024:
        raise ApiError("size_limit", _MESSAGES["size_limit"])
    if any(type(value) not in (int, float) for value in values):
        raise ApiError("invalid_command", _MESSAGES["invalid_command"])
    try:
        result = sum_values(values)
    except ApiError:
        # Keep arithmetic refusals payload-free and in the leaf's error vocabulary.
        raise ApiError("invalid_command", _MESSAGES["invalid_command"]) from None
    return _copy({"kind": "json", "value": result})["value"]


def total_definition(code):
    """Return a detached pure definition; Runtime owns source publication."""
    code = detached(code)
    code["entrypoint"] = "execute_total"
    json_schema = {"type": "object", "required": ["kind", "value"],
                   "additionalProperties": False,
                   "properties": {"kind": {"const": "json"}, "value": {}}}
    number_schema = {"type": "object", "required": ["kind", "value"],
                     "additionalProperties": False,
                     "properties": {"kind": {"const": "json"},
                                    "value": {"type": "number"}}}
    return detached({
        "ports": [
            {"id": "input", "direction": "in", "mode": "value",
             "cardinality": "one", "type": json_schema},
            {"id": "run", "direction": "in", "mode": "action",
             "cardinality": "one", "type": {"type": "null"}},
            {"id": "value", "direction": "out", "mode": "value",
             "cardinality": "one", "type": number_schema},
        ],
        "defaults": {},
        "state": {"schema": {"type": "object", "additionalProperties": False}, "initial": {}},
        "execution": {"behavior": "pure", "effects": []},
        "implementation": {"kind": "python", "code": code},
    })


def execute_total(context, inputs):
    """Consume one ordinary Observation and return one tagged numeric value."""
    return {"value": {"kind": "json", "value": total_values(
        inputs["input"]["value"]["value"])}}
