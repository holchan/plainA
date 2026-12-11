"""Bounded code-point selection from supplied Text through the ordinary leaf ABI."""

from plaina.api import ApiError, detached
from plaina.serialization import Limits, SerializationError, encode_json, encode_text

__all__ = ["slice_text", "range_definition", "execute_slice"]

_LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=16384)
_INVALID = "Text range requires strict text and nonnegative integer selectors"
_SIZE = "Text range exceeds resource limits"


def _codec(function, value):
    try:
        return function(value, limits=_LIMITS)
    except SerializationError as error:
        if error.code in ("invalid_unicode", "invalid_utf8"):
            raise ApiError("invalid_utf8", "Text range requires strict Unicode") from None
        if error.code in ("byte_limit", "depth_limit", "value_limit", "number_limit"):
            raise ApiError("size_limit", _SIZE) from None
        raise ApiError("invalid_command", _INVALID) from None


def slice_text(value, *, start, count):
    """Return at most ``count`` Unicode code points from nonnegative ``start``.

    Validate the complete tagged request, even when the selection will be empty.
    Text and compact JSON each have a 65536-byte strict UTF-8 budget. Selectors
    are built-in integers; start has at most 256 bits and count is at most 65536.
    """
    if (type(value) is not str or type(start) is not int or type(count) is not int
            or start < 0 or count < 0):
        raise ApiError("invalid_command", _INVALID)
    if start.bit_length() > 256 or count > 65536:
        raise ApiError("size_limit", _SIZE)
    _codec(encode_text, value)
    _codec(encode_json, {
        "input": {"kind": "text", "value": value},
        "start": {"kind": "json", "value": start},
        "count": {"kind": "json", "value": count},
    })
    # Compare before using a native index: a valid 256-bit start can be enormous.
    result = "" if start >= len(value) else value[start:start + count]
    _codec(encode_text, result)
    _codec(encode_json, {"kind": "text", "value": result})
    return result


def range_definition(code):
    """Declare a pure empty-state leaf without registering or resolving anything.

    ``code`` identifies a retained capture of this module. Runtime verifies that
    source and artifact when definition.put is explicitly invoked by the caller.
    """
    code = detached(code)
    code["entrypoint"] = "execute_slice"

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
                ("count", "in", tagged("json", {
                    "type": "integer", "minimum": 0, "maximum": 65536})),
                ("value", "out", text))
        ] + [{"id": "run", "direction": "in", "mode": "action",
              "cardinality": "one", "type": {"type": "null"}}],
        "defaults": {},
        "state": {"schema": {"type": "object", "additionalProperties": False},
                  "initial": {}},
        "execution": {"behavior": "pure", "effects": []},
        "implementation": {"kind": "python", "code": code},
    })


def execute_slice(context, inputs):
    """Transform resolved Observations; Runtime owns retention and provenance."""
    if type(inputs) is not dict or set(inputs) != {"input", "start", "count"}:
        raise ApiError("invalid_command", _INVALID)
    values = {}
    for key, kind in (("input", "text"), ("start", "json"), ("count", "json")):
        observation = inputs[key]
        if (type(observation) is not dict or set(observation) != {"value", "sources"}
                or type(observation["sources"]) is not list):
            raise ApiError("invalid_command", _INVALID)
        value = observation["value"]
        if (type(value) is not dict or set(value) != {"kind", "value"}
                or type(value["kind"]) is not str or value["kind"] != kind):
            raise ApiError("invalid_command", _INVALID)
        values[key] = value["value"]
    return {"value": {"kind": "text", "value": slice_text(
        values["input"], start=values["start"], count=values["count"])}}
