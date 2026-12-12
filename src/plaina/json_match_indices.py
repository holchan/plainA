"""Bounded whole-value JSON search through the ordinary pure leaf ABI."""

from math import copysign

from plaina.api import ApiError, detached
from plaina.serialization import Limits, SerializationError, decode_json, encode_json

__all__ = ["match_indices", "match_definition", "execute_match"]

_LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=16384)
_MESSAGE = "Structural JSON match rejected the request"


def _copy(value):
    """Validate and detach a complete value without exposing rejected payloads."""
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


def _same(left, right):
    if type(left) is not type(right):
        return False
    if type(left) is dict:
        return (left.keys() == right.keys()
                and all(_same(left[key], right[key]) for key in left))
    if type(left) is list:
        return len(left) == len(right) and all(_same(a, b) for a, b in zip(left, right))
    if type(left) is float and left == 0.0:
        return right == 0.0 and copysign(1.0, left) == copysign(1.0, right)
    return left == right


def match_indices(values, needle):
    """Return all ascending positions structurally equal to a complete needle.

    The entire combined request is validated before any comparisons. Object
    order is immaterial; array order, scalar types and floating zero signs are
    significant. Reference-shaped values remain literal data.
    """
    if type(values) is not list:
        raise ApiError("invalid_command", _MESSAGE)
    if len(values) > 1024:
        raise ApiError("size_limit", _MESSAGE)
    request = _copy({"input": values, "needle": needle})
    result = [index for index, value in enumerate(request["input"])
              if _same(value, request["needle"])]
    return _copy({"kind": "json", "value": result})["value"]


def match_definition(code):
    """Declare a stateless pure leaf using a detached caller Code record."""
    code = detached(code)
    code["entrypoint"] = "execute_match"
    schema = {"type": "object", "required": ["kind", "value"],
              "additionalProperties": False,
              "properties": {"kind": {"const": "json"}, "value": {}}}
    return detached({
        "ports": [
            {"id": name, "direction": "in", "type": schema,
             "cardinality": "one", "mode": "value"}
            for name in ("input", "needle")
        ] + [
            {"id": "run", "direction": "in", "type": {"type": "null"},
             "cardinality": "one", "mode": "action"},
            {"id": "value", "direction": "out", "type": schema,
             "cardinality": "one", "mode": "value"},
        ],
        "defaults": {},
        "state": {"schema": {"type": "object", "additionalProperties": False},
                  "initial": {}},
        "execution": {"behavior": "pure", "effects": []},
        "implementation": {"kind": "python", "code": code},
    })


def _payload(observation):
    # Runtime owns Observation provenance. Validate the complete tagged value,
    # including extra fields, before extracting its literal JSON payload.
    if type(observation) is not dict or "value" not in observation:
        raise ApiError("invalid_command", _MESSAGE)
    value = _copy(observation["value"])
    if (type(value) is not dict or set(value) != {"kind", "value"}
            or value["kind"] != "json"):
        raise ApiError("invalid_command", _MESSAGE)
    return value["value"]


def execute_match(context, inputs):
    """Consume two JSON Observations and return tagged matching positions."""
    if type(inputs) is not dict or not {"input", "needle"} <= inputs.keys():
        raise ApiError("invalid_command", _MESSAGE)
    values = _payload(inputs["input"])
    needle = _payload(inputs["needle"])
    return {"value": {"kind": "json", "value": match_indices(values, needle)}}
