"""Bounded, explicit literal Text reflow through an ordinary pure Python leaf."""

import textwrap

from plaina.api import ApiError, validate_record
from plaina.serialization import Limits, SerializationError, decode_json, encode_json, encode_text

__all__ = ["wrap_text", "wrap_definition", "execute_wrap"]

_LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=16384)
_INVALID = "Text wrapping requires tagged Text and an integer width from 1 to 4096"
_SIZE = "Text wrapping exceeds resource limits"


def _detach(value):
    """Validate and copy a complete JSON boundary under this leaf's budgets."""
    try:
        return decode_json(encode_json(value, limits=_LIMITS), limits=_LIMITS)
    except SerializationError as error:
        if error.code in {"invalid_unicode", "invalid_utf8"}:
            code = "invalid_utf8"
        elif error.code in {"byte_limit", "depth_limit", "value_limit", "number_limit"}:
            code = "size_limit"
        else:
            code = "invalid_command"
        message = "Text wrapping requires strict Unicode" if code == "invalid_utf8" else (
            _SIZE if code == "size_limit" else _INVALID)
        raise ApiError(code, message) from None


def _wrap(text, width):
    if type(text) is not str or type(width) is not int or not 1 <= width <= 4096:
        raise ApiError("invalid_command", _INVALID)
    try:
        encode_text(text, limits=_LIMITS)
    except SerializationError as error:
        if error.code in {"invalid_unicode", "invalid_utf8"}:
            raise ApiError("invalid_utf8", "Text wrapping requires strict Unicode") from None
        if error.code == "byte_limit":
            raise ApiError("size_limit", _SIZE) from None
        raise ApiError("invalid_command", _INVALID) from None

    # Treat CRLF as one line break, as callers expect from a single boundary;
    # otherwise TextWrapper's per-character whitespace translation counts both
    # controls, causing its word wrapper to move a line that fits at exact width.
    text = "" if text.isspace() else text.replace("\r\n", "\n")
    lines = textwrap.TextWrapper(
        width=width,
        expand_tabs=False,
        replace_whitespace=True,
        fix_sentence_endings=False,
        break_long_words=True,
        break_on_hyphens=False,
        drop_whitespace=True,
        initial_indent="",
        subsequent_indent="",
        max_lines=None,
    ).wrap(text)
    result = "\n".join(lines)
    try:
        encode_text(result, limits=_LIMITS)
    except SerializationError as error:
        if error.code in {"invalid_unicode", "invalid_utf8"}:
            raise ApiError("invalid_utf8", "Text wrapping requires strict Unicode") from None
        if error.code == "byte_limit":
            raise ApiError("size_limit", _SIZE) from None
        raise ApiError("invalid_command", _INVALID) from None
    return _detach({"value": {"kind": "text", "value": result}})["value"]["value"]


def wrap_text(text, width):
    """Reflow supplied literal Text to lines no wider than ``width`` code points.

    Uses standard-library textwrap defaults made explicit for this operation.
    Whitespace is deliberately normalized as textwrap specifies; Unicode width
    counts Python code points, not graphemes, display columns or UTF-8 bytes.
    """
    request = _detach({"input": {"kind": "text", "value": text},
                       "width": {"kind": "json", "value": width}})
    if (type(request["input"]) is not dict
            or set(request["input"]) != {"kind", "value"}
            or request["input"]["kind"] != "text"
            or type(request["width"]) is not dict
            or set(request["width"]) != {"kind", "value"}
            or request["width"]["kind"] != "json"):
        raise ApiError("invalid_command", _INVALID)
    return _wrap(request["input"]["value"], request["width"]["value"])


def wrap_definition(code):
    """Declare a detached pure leaf; Runtime owns code and execution evidence."""
    request = _detach({"code": code})
    code = request["code"]
    if type(code) is not dict:
        raise ApiError("invalid_command", "Text wrapping requires a Code record")
    validate_record("Code", code)
    code["entrypoint"] = "execute_wrap"

    text = {"type": "object", "required": ["kind", "value"],
            "additionalProperties": False,
            "properties": {"kind": {"const": "text"}, "value": {"type": "string"}}}
    generic_json = {"type": "object", "required": ["kind", "value"],
                    "additionalProperties": False,
                    "properties": {"kind": {"const": "json"}, "value": {}}}
    return _detach({
        "ports": [
            {"id": "input", "direction": "in", "mode": "value",
             "cardinality": "one", "type": text},
            {"id": "width", "direction": "in", "mode": "value",
             "cardinality": "one", "type": generic_json},
            {"id": "run", "direction": "in", "mode": "action",
             "cardinality": "one", "type": {"type": "null"}},
            {"id": "value", "direction": "out", "mode": "value",
             "cardinality": "one", "type": text}],
        "defaults": {},
        "state": {"schema": {"type": "object", "additionalProperties": False},
                  "initial": {}},
        "execution": {"behavior": "pure", "effects": []},
        "implementation": {"kind": "python", "code": code},
    })


def execute_wrap(context, inputs):
    """Reflow resolved observations; Runtime retains inputs, sources and output."""
    inputs = _detach(inputs)
    if type(inputs) is not dict or not {"input", "width"}.issubset(inputs):
        raise ApiError("invalid_command", _INVALID)
    values = {}
    for name, kind in (("input", "text"), ("width", "json")):
        observation = inputs[name]
        if type(observation) is not dict:
            raise ApiError("invalid_command", _INVALID)
        validate_record("Observation", observation)
        tagged = observation["value"]
        if tagged["kind"] != kind:
            raise ApiError("invalid_command", _INVALID)
        values[name] = tagged["value"]
    wrapped = _wrap(values["input"], values["width"])
    return _detach({"value": {"kind": "text", "value": wrapped}})
