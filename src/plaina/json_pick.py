"""Bounded selection of literal object fields through the ordinary pure leaf ABI."""

from plaina.api import ApiError, detached
from plaina.serialization import Limits, SerializationError, decode_json, encode_json

__all__ = ["pick_fields", "pick_definition", "execute_pick"]

_LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=16384)
_MESSAGE = "Literal JSON field selection rejected the request"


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


def pick_fields(value, keys):
    """Return detached existing top-level fields in the supplied key order.

    Validate the complete combined request, including unselected data, before
    selecting anything. Missing or duplicate keys reject the entire selection.
    Validate the complete tagged result, including its envelope budget, too.
    """
    if type(value) is not dict or type(keys) is not list:
        raise ApiError("invalid_command", _MESSAGE)
    if len(keys) > 1024:
        raise ApiError("size_limit", _MESSAGE)
    if any(type(key) is not str for key in keys):
        raise ApiError("invalid_command", _MESSAGE)
    request = _copy({"input": value, "keys": keys})
    result = {}
    for key in request["keys"]:
        if key in result or key not in request["input"]:
            raise ApiError("invalid_selection", _MESSAGE)
        result[key] = request["input"][key]
    return _copy({"kind": "json", "value": result})["value"]


def pick_definition(code):
    """Declare a stateless pure selection using a detached retained Code record."""
    code = detached(code)
    code["entrypoint"] = "execute_pick"
    schema = {"type": "object", "required": ["kind", "value"],
              "additionalProperties": False,
              "properties": {"kind": {"const": "json"}, "value": {}}}
    return detached({
        "ports": [
            {"id": name, "direction": "in", "type": schema,
             "cardinality": "one", "mode": "value"}
            for name in ("input", "keys")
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


def execute_pick(context, inputs):
    """Consume ordinary Runtime Observations and return one tagged JSON object."""
    return {"value": {"kind": "json", "value": pick_fields(
        inputs["input"]["value"]["value"], inputs["keys"]["value"]["value"])}}
