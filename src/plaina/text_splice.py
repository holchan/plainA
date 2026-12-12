"""Bounded literal code-point splicing through the ordinary pure leaf ABI."""

from plaina.api import ApiError, detached
from plaina.serialization import Limits, SerializationError, decode_json, encode_json, encode_text

__all__ = ["splice_text", "splice_definition", "execute_splice"]

_LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=16384)
_INVALID = "Text splice requires strict text and nonnegative integer selectors"
_SIZE = "Text splice exceeds resource limits"


def _codec(function, value):
    try:
        return function(value, limits=_LIMITS)
    except SerializationError as error:
        if error.code in ("invalid_unicode", "invalid_utf8"):
            raise ApiError("invalid_utf8", "Text splice requires strict Unicode") from None
        if error.code in ("byte_limit", "depth_limit", "value_limit", "number_limit"):
            raise ApiError("size_limit", _SIZE) from None
        raise ApiError("invalid_command", _INVALID) from None


def splice_text(value, start, delete_count, replacement):
    """Replace a clamped range of Unicode code points, preserving its surroundings.

    Validate and detach the complete tagged request before selecting any text.
    A start at or beyond the end appends once, even for a 256-bit selector.
    """
    if (type(value) is not str or type(replacement) is not str
            or type(start) is not int or type(delete_count) is not int
            or start < 0 or delete_count < 0):
        raise ApiError("invalid_command", _INVALID)
    if start.bit_length() > 256 or delete_count > 65536:
        raise ApiError("size_limit", _SIZE)
    _codec(encode_text, value)
    _codec(encode_text, replacement)
    request = _codec(decode_json, _codec(encode_json, {
        "input": {"kind": "text", "value": value},
        "start": {"kind": "json", "value": start},
        "delete_count": {"kind": "json", "value": delete_count},
        "replacement": {"kind": "text", "value": replacement},
    }))
    value = request["input"]["value"]
    replacement = request["replacement"]["value"]
    # Clamp before native indexing; a valid start need not fit a machine integer.
    begin = min(request["start"]["value"], len(value))
    end = min(begin + request["delete_count"]["value"], len(value))
    parts = (value[:begin], replacement, value[end:])
    raw_size = sum(len(_codec(encode_text, part)) for part in parts)
    tagged_size = len(_codec(encode_json, {"kind": "text", "value": ""}))
    tagged_size += sum(len(_codec(encode_json, part)) - 2 for part in parts)
    if raw_size > _LIMITS.max_bytes or tagged_size > _LIMITS.max_bytes:
        raise ApiError("size_limit", _SIZE)
    result = "".join(parts)
    _codec(encode_text, result)
    _codec(encode_json, {"kind": "text", "value": result})
    return result


def splice_definition(code):
    """Detach a pure empty-state declaration; Runtime verifies retained Code."""
    code = detached(code)
    code["entrypoint"] = "execute_splice"

    def tagged(kind, payload):
        return {"type": "object", "required": ["kind", "value"],
                "additionalProperties": False,
                "properties": {"kind": {"const": kind}, "value": payload}}

    text = tagged("text", {"type": "string"})
    return detached({
        "ports": [
            {"id": key, "direction": direction, "mode": "value",
             "cardinality": "one", "type": schema}
            for key, direction, schema in (
                ("input", "in", text),
                ("start", "in", tagged("json", {"type": "integer", "minimum": 0})),
                ("delete_count", "in", tagged("json", {
                    "type": "integer", "minimum": 0, "maximum": 65536})),
                ("replacement", "in", text),
                ("value", "out", text))
        ] + [{"id": "run", "direction": "in", "mode": "action",
              "cardinality": "one", "type": {"type": "null"}}],
        "defaults": {},
        "state": {"schema": {"type": "object", "additionalProperties": False}, "initial": {}},
        "execution": {"behavior": "pure", "effects": []},
        "implementation": {"kind": "python", "code": code},
    })


def execute_splice(context, inputs):
    """Consume resolved Observations; Runtime owns provenance and retention."""
    if type(inputs) is not dict or set(inputs) != {"input", "start", "delete_count", "replacement"}:
        raise ApiError("invalid_command", _INVALID)
    values = {}
    for key, kind in (("input", "text"), ("start", "json"),
                      ("delete_count", "json"), ("replacement", "text")):
        observation = inputs[key]
        if (type(observation) is not dict or set(observation) != {"value", "sources"}
                or type(observation["sources"]) is not list):
            raise ApiError("invalid_command", _INVALID)
        tagged = observation["value"]
        if (type(tagged) is not dict or set(tagged) != {"kind", "value"}
                or type(tagged["kind"]) is not str or tagged["kind"] != kind):
            raise ApiError("invalid_command", _INVALID)
        values[key] = tagged["value"]
    return {"value": {"kind": "text", "value": splice_text(
        values["input"], values["start"], values["delete_count"], values["replacement"])}}
