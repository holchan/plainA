"""Bounded recursive object overrides through the ordinary pure leaf ABI."""

from plaina.api import ApiError, detached
from plaina.serialization import Limits, SerializationError, decode_json, encode_json

__all__ = ["overlay_nested", "deep_overlay_definition", "execute_overlay"]

_LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=16384)
_MESSAGE = "Nested JSON object overlay rejected the request"


def _check_members(value):
    # Only walk validated, detached JSON: cycles, subclasses and depth are gone.
    if type(value) is dict:
        if len(value) > 1024:
            raise ApiError("size_limit", _MESSAGE)
        for child in value.values():
            _check_members(child)
    elif type(value) is list:
        for child in value:
            _check_members(child)


def _copy(value):
    try:
        result = decode_json(encode_json(value, limits=_LIMITS), limits=_LIMITS)
    except SerializationError as error:
        if error.code in {"invalid_utf8", "invalid_unicode"}:
            code = "invalid_utf8"
        elif error.code in {"byte_limit", "depth_limit", "value_limit", "number_limit"}:
            code = "size_limit"
        else:
            code = "invalid_command"
        raise ApiError(code, _MESSAGE) from None
    _check_members(result)
    return result


def _overlay(base, overrides):
    for key, value in overrides.items():
        if type(base.get(key)) is dict and type(value) is dict:
            _overlay(base[key], value)
        else:
            base[key] = value


def overlay_nested(base, overrides):
    """Return a detached object, recursively overriding corresponding objects.

    Arrays and all other values replace whole; null never deletes. Validate both
    complete operands before transformation, including overwritten data. Literal
    keys and reference-shaped values have no special interpretation.
    """
    if type(base) is not dict or type(overrides) is not dict:
        raise ApiError("invalid_command", _MESSAGE)
    request = _copy({"base": base, "overrides": overrides})
    result = request["base"]
    _overlay(result, request["overrides"])
    return _copy({"kind": "json", "value": result})["value"]


def deep_overlay_definition(code):
    """Declare a stateless pure leaf without reading or registering code."""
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
    """Consume Runtime Observations and return one tagged JSON object."""
    return {"value": {"kind": "json", "value": overlay_nested(
        inputs["base"]["value"]["value"], inputs["overrides"]["value"]["value"])}}
