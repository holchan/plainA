"""Bounded literal JSON type inspection for ordinary pure nodes."""

from plaina.api import ApiError, detached
from plaina.serialization import Limits, SerializationError, decode_json, encode_json

__all__ = ["value_type", "type_definition", "execute_type"]

_LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=16384)
_MESSAGE = "JSON type inspection rejected the request"


def _copy(value):
    """Validate every member and detach through the public strict codec."""
    try:
        return decode_json(encode_json(value, limits=_LIMITS), limits=_LIMITS)
    except SerializationError as error:
        if error.code in {"invalid_unicode", "invalid_utf8"}:
            code = "invalid_utf8"
        elif error.code in {"byte_limit", "depth_limit", "value_limit", "number_limit"}:
            code = "size_limit"
        else:
            code = "invalid_command"
        raise ApiError(code, _MESSAGE) from None


def value_type(value):
    """Return a JSON type label after validating the complete literal request.

    Booleans are distinct from integers; ``number`` means a finite float.
    Reference-shaped objects are data and are never resolved or coerced.
    The request envelope and the complete tagged Text result consume budget.
    """
    value = _copy({"value": value})["value"]
    label = {type(None): "null", bool: "boolean", int: "integer", float: "number",
             str: "string", list: "array", dict: "object"}[type(value)]
    return _copy({"kind": "text", "value": label})["value"]


def type_definition(code):
    """Declare an editable, stateless pure leaf using caller-retained source."""
    code = detached(code)
    code["entrypoint"] = "execute_type"
    generic = {"type": "object", "required": ["kind", "value"],
               "additionalProperties": False,
               "properties": {"kind": {"const": "json"}, "value": {}}}
    text = {"type": "object", "required": ["kind", "value"],
            "additionalProperties": False,
            "properties": {"kind": {"const": "text"}, "value": {"type": "string"}}}
    return detached({
        "ports": [
            {"id": "input", "direction": "in", "type": generic,
             "cardinality": "one", "mode": "value"},
            {"id": "run", "direction": "in", "type": {"type": "null"},
             "cardinality": "one", "mode": "action"},
            {"id": "value", "direction": "out", "type": text,
             "cardinality": "one", "mode": "value"}],
        "defaults": {},
        "state": {"schema": {"type": "object", "additionalProperties": False},
                  "initial": {}},
        "execution": {"behavior": "pure", "effects": []},
        "implementation": {"kind": "python", "code": code}})


def execute_type(context, inputs):
    """Consume a Runtime Observation and return one tagged Text label."""
    if (type(inputs) is not dict or type(inputs.get("input")) is not dict
            or type(inputs["input"].get("value")) is not dict):
        raise ApiError("invalid_command", _MESSAGE)
    tagged = inputs["input"]["value"]
    if (set(tagged) != {"kind", "value"} or type(tagged["kind"]) is not str
            or tagged["kind"] != "json"):
        raise ApiError("invalid_command", _MESSAGE)
    return {"value": {"kind": "text", "value": value_type(tagged["value"])}}
