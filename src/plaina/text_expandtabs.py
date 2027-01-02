"""Bounded literal tab expansion at explicit Unicode code-point tab stops."""

from plaina.api import MAX_BYTES, MAX_DEPTH, ApiError, detached
from plaina.definitions import ports, text_definition
from plaina.math_nodes import math_definition
from plaina.serialization import Limits, SerializationError, encode_json, encode_text

__all__ = ["expand_tabs", "tabs_definition", "execute_expand"]

_LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=16384)
_OBSERVATION_LIMITS = Limits(max_bytes=MAX_BYTES, max_depth=MAX_DEPTH, max_values=MAX_BYTES)


def _serialize(function, value, *, limits=_LIMITS):
    try:
        return function(value, limits=limits)
    except SerializationError as error:
        if error.code in {"invalid_unicode", "invalid_utf8"}:
            code = "invalid_utf8"
        elif error.code in {"byte_limit", "depth_limit", "value_limit", "number_limit"}:
            code = "size_limit"
        else:
            code = "invalid_command"
        raise ApiError(code, "Tab expansion rejected: " + code) from None


def _tagged_text(text):
    return {"kind": "text", "value": text}


def expand_tabs(text: str, width: int) -> str:
    """Expand tabs with width 1..256; only CR and LF reset the column.

    Every other Unicode code point advances one column, irrespective of display
    width. Validate the complete tagged request and preflight the raw UTF-8 and
    escaped tagged Text value before allocating any replacement spaces.
    """
    _serialize(encode_json, {"input": _tagged_text(text), "width": {"kind": "json", "value": width}})
    if type(text) is not str or type(width) is not int:
        raise ApiError("invalid_command", "Tab expansion requires built-in text and integer width")
    if width < 1:
        raise ApiError("invalid_selection", "Tab width must be positive")
    if width > 256:
        raise ApiError("size_limit", "Tab width exceeds 256")
    raw_size = len(_serialize(encode_text, text))
    tagged_size = len(_serialize(encode_json, _tagged_text(text)))
    column = spaces = tabs = 0
    for character in text:
        if character == "\t":
            advance = width - column % width
            spaces += advance
            tabs += 1
            column += advance
        elif character in "\r\n":
            column = 0
        else:
            column += 1
    if (raw_size - tabs + spaces > _LIMITS.max_bytes
            or tagged_size - 2 * tabs + spaces > _LIMITS.max_bytes):
        raise ApiError("size_limit", "Tab expansion exceeds the output limit")
    # str.expandtabs has precisely the code-point/CR/LF semantics above. All
    # replacement allocation happens after the independent size preflight.
    result = text.expandtabs(width)
    _serialize(encode_json, _tagged_text(result))
    return result


def execute_expand(context, inputs):
    """Consume observations; Runtime owns retained inputs and provenance."""
    _serialize(encode_json, inputs, limits=_OBSERVATION_LIMITS)
    if type(inputs) is not dict or set(inputs) != {"input", "width"}:
        raise ApiError("invalid_command", "Tab expansion requires input and width observations")
    values = []
    for key, kind in (("input", "text"), ("width", "json")):
        observation = inputs[key]
        if (type(observation) is not dict or set(observation) != {"value", "sources"}
                or type(observation["sources"]) is not list):
            raise ApiError("invalid_command", "Tab expansion requires Runtime observations")
        tagged = observation["value"]
        if (type(tagged) is not dict or set(tagged) != {"kind", "value"}
                or type(tagged["kind"]) is not str or tagged["kind"] != kind):
            raise ApiError("invalid_command", "Tab expansion requires tagged Text and number")
        values.append(tagged["value"])
    return {"value": _tagged_text(expand_tabs(*values))}


def tabs_definition(code: dict) -> dict:
    """Declare a detached ordinary pure leaf with the public Text/Math schemas."""
    _serialize(encode_json, code)
    if type(code) is not dict:
        raise ApiError("invalid_command", "Tab expansion requires a Code object")
    text = ports(text_definition(code))["value"]["type"]
    number = ports(math_definition(code, "add"))["value"]["type"]
    return detached({
        "ports": [
            {"id": key, "direction": "in", "mode": "value", "cardinality": "one",
             "type": schema} for key, schema in (("input", text), ("width", number))
        ] + [
            {"id": "run", "direction": "in", "mode": "action", "cardinality": "one",
             "type": {"type": "null"}},
            {"id": "value", "direction": "out", "mode": "value", "cardinality": "one",
             "type": text}],
        "defaults": {},
        "state": {"schema": {"type": "object", "additionalProperties": False}, "initial": {}},
        "execution": {"behavior": "pure", "effects": []},
        "implementation": {"kind": "python", "code": {**code, "entrypoint": "execute_expand"}}})
