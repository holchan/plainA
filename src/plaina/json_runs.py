"""Bounded contiguous structural runs through the ordinary pure leaf ABI."""

from math import copysign

from plaina.api import ApiError, detached
from plaina.serialization import Limits, SerializationError, decode_json, encode_json

__all__ = ["runs_of_values", "runs_definition", "execute_runs"]

_LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=16384)
_MESSAGE = "JSON runs request rejected"


def _copy(value):
    """Validate a complete envelope and detach every container occurrence."""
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
    """Compare validated values, preserving scalar types and floating zero signs."""
    if type(left) is not type(right):
        return False
    if type(left) is dict:
        return (left.keys() == right.keys()
                and all(_same(left[key], right[key]) for key in left))
    if type(left) is list:
        return len(left) == len(right) and all(
            _same(first, second) for first, second in zip(left, right))
    if type(left) is float and left == 0.0:
        return right == 0.0 and copysign(1.0, left) == copysign(1.0, right)
    return left == right


def runs_of_values(values):
    """Summarize maximal adjacent equal values with zero-based start and count.

    Accept at most 1024 built-in JSON list members. Validate the complete tagged
    request before comparisons, then the complete tagged result including run
    wrappers. Preserve the first complete value of each run; never resolve refs.
    Callers must not mutate inputs during validation.
    """
    if type(values) is not list:
        raise ApiError("invalid_command", _MESSAGE)
    if len(values) > 1024:
        raise ApiError("size_limit", _MESSAGE)
    source = _copy({"input": {"kind": "json", "value": values}})["input"]["value"]
    result = []
    for start, value in enumerate(source):
        if result and _same(result[-1]["value"], value):
            result[-1]["count"] += 1
        else:
            result.append({"value": value, "start": start, "count": 1})
    return _copy({"kind": "json", "value": result})["value"]


def runs_definition(code):
    """Declare a detached stateless pure leaf without publishing or executing."""
    code = detached(code)
    code["entrypoint"] = "execute_runs"
    schema = {"type": "object", "required": ["kind", "value"],
              "additionalProperties": False,
              "properties": {"kind": {"const": "json"}, "value": {}}}
    return detached({
        "ports": [
            {"id": "input", "direction": "in", "type": schema,
             "cardinality": "one", "mode": "value"},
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


def _record(value):
    return type(value) is dict and all(type(key) is str for key in value)


def execute_runs(context, inputs):
    """Consume one tagged JSON Observation; Runtime owns provenance and retention."""
    if not _record(inputs) or inputs.keys() != {"input"}:
        raise ApiError("invalid_command", _MESSAGE)
    observation = inputs["input"]
    if not _record(observation):
        raise ApiError("invalid_command", _MESSAGE)
    value = observation.get("value")
    if (not _record(value) or value.keys() != {"kind", "value"}
            or type(value["kind"]) is not str or value["kind"] != "json"):
        raise ApiError("invalid_command", _MESSAGE)
    return {"value": {"kind": "json", "value": runs_of_values(value["value"])}}
