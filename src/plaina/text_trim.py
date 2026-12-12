"""Trim an explicit set of Unicode code points at selected Text edges."""

from plaina.api import ApiError, detached
from plaina.serialization import Limits, SerializationError, encode_json, encode_text

__all__ = ["trim_text", "trim_definition", "execute_trim"]

_LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=16384)
_INVALID = "Text trim requires text, nonempty characters and left/right/both"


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
        raise ApiError(code, "Text trim rejected: " + code) from None


def trim_text(value: str, characters: str, side: str) -> str:
    """Remove maximal selected edge runs after validating the complete request.

    ``characters`` is a nonempty set specification of at most 256 code points;
    duplicates count toward that limit. ``side`` is left, right or both.
    Budgets include strict UTF-8 text and complete escaped JSON envelopes.
    """
    if (any(type(item) is not str for item in (value, characters, side))
            or not characters or side not in ("left", "right", "both")):
        raise ApiError("invalid_command", _INVALID)
    if len(characters) > 256:
        raise ApiError("size_limit", "Text trim rejected: size_limit")
    for item in (value, characters, side):
        _serialize(encode_text, item)
    _serialize(encode_json, {"input": value, "characters": characters, "side": side})
    if side == "left":
        result = value.lstrip(characters)
    elif side == "right":
        result = value.rstrip(characters)
    else:
        result = value.strip(characters)
    _serialize(encode_text, result)
    _serialize(encode_json, {"kind": "text", "value": result})
    return result


def trim_definition(code: dict) -> dict:
    """Declare a detached pure leaf; publication verifies the retained Code pin."""
    code = detached(code)
    code["entrypoint"] = "execute_trim"
    text_type = {"type": "object", "required": ["kind", "value"],
                 "additionalProperties": False,
                 "properties": {"kind": {"const": "text"}, "value": {"type": "string"}}}
    return detached({
        "ports": [
            {"id": key, "direction": "in", "mode": "value", "cardinality": "one",
             "type": text_type} for key in ("input", "characters", "side")
        ] + [
            {"id": "run", "direction": "in", "mode": "action", "cardinality": "one",
             "type": {"type": "null"}},
            {"id": "value", "direction": "out", "mode": "value", "cardinality": "one",
             "type": text_type}],
        "defaults": {},
        "state": {"schema": {"type": "object", "additionalProperties": False}, "initial": {}},
        "execution": {"behavior": "pure", "effects": []},
        "implementation": {"kind": "python", "code": code}})


def execute_trim(context, inputs):
    """Consume resolved Observations; Runtime owns provenance and retention."""
    if type(inputs) is not dict or set(inputs) != {"input", "characters", "side"}:
        raise ApiError("invalid_command", _INVALID)
    values = []
    for key in ("input", "characters", "side"):
        observation = inputs[key]
        if (type(observation) is not dict or set(observation) != {"value", "sources"}
                or type(observation["sources"]) is not list):
            raise ApiError("invalid_command", _INVALID)
        tagged = observation["value"]
        if (type(tagged) is not dict or set(tagged) != {"kind", "value"}
                or type(tagged["kind"]) is not str or tagged["kind"] != "text"):
            raise ApiError("invalid_command", _INVALID)
        values.append(tagged["value"])
    return {"value": {"kind": "text", "value": trim_text(*values)}}
