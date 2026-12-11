"""Bounded literal Text repetition through an ordinary pure Python leaf."""

from plaina.api import ApiError, detached
from plaina.serialization import Limits, SerializationError, encode_json, encode_text

__all__ = ["repeat_text", "repeat_definition", "execute_repeat"]

_LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=16384)
_INVALID = "Text repetition requires built-in text and an integer count"
_SIZE = "Text repetition exceeds resource limits"


def _serialize(function, value):
    try:
        return function(value, limits=_LIMITS)
    except SerializationError as error:
        if error.code in ("invalid_unicode", "invalid_utf8"):
            raise ApiError("invalid_utf8", "Text repetition requires strict Unicode") from None
        if error.code in ("byte_limit", "depth_limit", "value_limit", "number_limit"):
            raise ApiError("size_limit", _SIZE) from None
        raise ApiError("invalid_command", _INVALID) from None


def repeat_text(value, count):
    """Repeat exact Unicode text 0..65536 times, without coercion or expansion.

    Validate the complete tagged request even for zero repetitions. Preflight
    both raw UTF-8 and the complete tagged Value before allocating repeated text.
    """
    if type(value) is not str or type(count) is not int:
        raise ApiError("invalid_command", _INVALID)
    if not 0 <= count <= 65536:
        raise ApiError("invalid_selection", "Text repetition count must be from 0 to 65536")
    raw_size = len(_serialize(encode_text, value))
    _serialize(encode_json, {"input": {"kind": "text", "value": value},
                             "count": {"kind": "json", "value": count}})
    # JSON escaping is additive over Unicode scalars. Subtract only the string
    # quotes, then include the entire tagged result envelope before multiplying.
    escaped_size = len(_serialize(encode_json, value)) - 2
    envelope_size = len(_serialize(encode_json, {"kind": "text", "value": ""}))
    if (raw_size * count > _LIMITS.max_bytes
            or envelope_size + escaped_size * count > _LIMITS.max_bytes):
        raise ApiError("size_limit", _SIZE)
    result = value * count
    _serialize(encode_json, {"kind": "text", "value": result})
    return result


def repeat_definition(code):
    """Detach a pure empty-state declaration; Runtime verifies published Code."""
    code = detached(code)
    code["entrypoint"] = "execute_repeat"

    def tagged(kind, payload):
        return {"type": "object", "required": ["kind", "value"],
                "additionalProperties": False,
                "properties": {"kind": {"const": kind}, "value": payload}}

    text = tagged("text", {"type": "string"})
    return detached({
        "ports": [
            {"id": name, "direction": direction, "mode": "value",
             "cardinality": "one", "type": schema}
            for name, direction, schema in (
                ("input", "in", text),
                ("count", "in", tagged("json", {"type": "number"})),
                ("value", "out", text))
        ] + [{"id": "run", "direction": "in", "mode": "action",
              "cardinality": "one", "type": {"type": "null"}}],
        "defaults": {},
        "state": {"schema": {"type": "object", "additionalProperties": False},
                  "initial": {}},
        "execution": {"behavior": "pure", "effects": []},
        "implementation": {"kind": "python", "code": code},
    })


def execute_repeat(context, inputs):
    """Consume resolved observations; Runtime owns retention and provenance."""
    if type(inputs) is not dict or set(inputs) != {"input", "count"}:
        raise ApiError("invalid_command", _INVALID)
    values = {}
    for name, kind in (("input", "text"), ("count", "json")):
        observation = inputs[name]
        if (type(observation) is not dict or set(observation) != {"value", "sources"}
                or type(observation["sources"]) is not list):
            raise ApiError("invalid_command", _INVALID)
        tagged = observation["value"]
        if (type(tagged) is not dict or set(tagged) != {"kind", "value"}
                or type(tagged["kind"]) is not str or tagged["kind"] != kind):
            raise ApiError("invalid_command", _INVALID)
        values[name] = tagged["value"]
    return {"value": {"kind": "text", "value": repeat_text(values["input"], values["count"])}}
