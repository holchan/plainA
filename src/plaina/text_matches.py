"""Bounded literal match offsets through the ordinary pure leaf ABI."""

from plaina.api import ApiError, detached
from plaina.serialization import Limits, SerializationError, encode_json, encode_text

__all__ = ["find_matches", "matches_definition", "execute_matches"]

_LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=16384)


def _serialize(function, value):
    try:
        return function(value, limits=_LIMITS)
    except SerializationError as error:
        if error.code in ("invalid_unicode", "invalid_utf8"):
            code = "invalid_utf8"
        elif error.code in ("byte_limit", "depth_limit", "value_limit", "number_limit"):
            code = "size_limit"
        else:
            code = "invalid_command"
        raise ApiError(code, "Literal text matches rejected: " + code) from None


def find_matches(value, needle, *, max_matches=64):
    """Return detached half-open code-point ranges for nonoverlapping literals.

    Validate the entire compact JSON request before searching, including operands
    that cannot match. Detect one excess match without returning a prefix.
    """
    if (type(value) is not str or type(needle) is not str or needle == ""
            or type(max_matches) is not int or not 1 <= max_matches <= 1024):
        raise ApiError("invalid_command", "Literal text matches rejected: invalid_command")
    for item in (value, needle):
        _serialize(encode_text, item)
    _serialize(encode_json, {"input": value, "needle": needle, "max_matches": max_matches})
    result = []
    position = 0
    while True:
        start = value.find(needle, position)
        if start < 0:
            break
        if len(result) == max_matches:
            raise ApiError("size_limit", "Literal text matches rejected: size_limit")
        position = start + len(needle)
        result.append({"start": start, "end": position})
    _serialize(encode_json, {"kind": "json", "value": result})
    return result


def matches_definition(code):
    """Declare an empty-state pure leaf using a detached retained Code record."""
    code = detached(code)
    code["entrypoint"] = "execute_matches"
    text_type = {"type": "object", "required": ["kind", "value"],
                 "additionalProperties": False,
                 "properties": {"kind": {"const": "text"}, "value": {"type": "string"}}}
    count_type = {"type": "object", "required": ["kind", "value"],
                  "additionalProperties": False,
                  "properties": {"kind": {"const": "json"},
                                 "value": {"type": "integer", "minimum": 1, "maximum": 1024}}}
    json_type = {"type": "object", "required": ["kind", "value"],
                 "additionalProperties": False,
                 "properties": {"kind": {"const": "json"}, "value": {}}}
    return detached({
        "ports": [
            {"id": key, "direction": "in", "mode": "value", "cardinality": "one",
             "type": text_type} for key in ("input", "needle")
        ] + [
            {"id": "max_matches", "direction": "in", "mode": "value", "cardinality": "one",
             "type": count_type},
            {"id": "run", "direction": "in", "mode": "action", "cardinality": "one",
             "type": {"type": "null"}},
            {"id": "value", "direction": "out", "mode": "value", "cardinality": "one",
             "type": json_type}],
        "defaults": {},
        "state": {"schema": {"type": "object", "additionalProperties": False}, "initial": {}},
        "execution": {"behavior": "pure", "effects": []},
        "implementation": {"kind": "python", "code": code}})


def execute_matches(context, inputs):
    """Consume resolved Observations; Runtime owns provenance and retention."""
    values = []
    for key, kind in (("input", "text"), ("needle", "text"), ("max_matches", "json")):
        observation = inputs.get(key) if type(inputs) is dict else None
        tagged = observation.get("value") if type(observation) is dict else None
        if (type(tagged) is not dict or set(tagged) != {"kind", "value"}
                or tagged["kind"] != kind):
            raise ApiError("invalid_command", "Literal text matches rejected: invalid_command")
        values.append(tagged["value"])
    return {"value": {"kind": "json", "value": find_matches(
        values[0], values[1], max_matches=values[2])}}
