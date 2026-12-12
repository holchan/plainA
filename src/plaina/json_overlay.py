"""Bounded shallow object overrides through the ordinary pure leaf ABI."""

from plaina.api import ApiError, detached
from plaina.serialization import Limits, SerializationError, decode_json, encode_json

__all__ = ["overlay_objects", "overlay_definition", "execute_overlay"]

_LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=16384)
_MESSAGE = "JSON object overlay rejected the request"


def _copy(value):
    try:
        return decode_json(encode_json(value, limits=_LIMITS), limits=_LIMITS)
    except SerializationError as error:
        if error.code in {"invalid_utf8", "invalid_unicode"}:
            code = "invalid_utf8"
        elif error.code in {"byte_limit", "depth_limit", "value_limit", "number_limit"}:
            code = "size_limit"
        else:
            code = "invalid_command"
        raise ApiError(code, _MESSAGE) from None


def overlay_objects(base, overrides):
    """Return detached base members with complete top-level override values.

    Both complete operands are validated together, including overwritten fields.
    Keys are literal and null is a value. No nested merge or resolution occurs.
    The complete tagged result must fit the same serialization budgets.
    """
    if type(base) is not dict or type(overrides) is not dict:
        raise ApiError("invalid_command", _MESSAGE)
    if len(base) > 1024 or len(overrides) > 1024:
        raise ApiError("size_limit", _MESSAGE)
    request = _copy({"base": base, "overrides": overrides})
    result = request["base"]
    result.update(request["overrides"])
    if len(result) > 1024:
        raise ApiError("size_limit", _MESSAGE)
    return _copy({"kind": "json", "value": result})["value"]


def overlay_definition(code):
    """Declare a stateless pure overlay without reading or registering code."""
    code = detached(code)
    code["entrypoint"] = "execute_overlay"
    schema = {"type": "object", "required": ["kind", "value"],
              "additionalProperties": False,
              "properties": {"kind": {"const": "json"}, "value": {}}}
    return detached({
        "ports": [
            {"id": name, "direction": "in", "type": schema,
             "cardinality": "one", "mode": "value"}
            for name in ("base", "overrides")
        ] + [
            {"id": "run", "direction": "in", "type": {"type": "null"},
             "cardinality": "one", "mode": "action"},
            {"id": "value", "direction": "out", "type": schema,
             "cardinality": "one", "mode": "value"},
        ],
        "defaults": {},
        "state": {"schema": {"type": "object", "additionalProperties": False}, "initial": {}},
        "execution": {"behavior": "pure", "effects": []},
        "implementation": {"kind": "python", "code": code},
    })


def execute_overlay(context, inputs):
    """Consume ordinary Runtime Observations and return one tagged JSON object."""
    return {"value": {"kind": "json", "value": overlay_objects(
        inputs["base"]["value"]["value"], inputs["overrides"]["value"]["value"])}}
