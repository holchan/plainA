"""Bounded literal line prefixes that preserve every supplied terminator."""

import re

from plaina.api import ApiError, detached
from plaina.serialization import Limits, SerializationError, encode_json, encode_text

__all__ = ["indent_text", "indent_definition", "execute_indent"]

_LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=16384)


def _serialize(function, value):
    try:
        return function(value, limits=_LIMITS)
    except SerializationError as error:
        if error.code in {"invalid_unicode", "invalid_utf8"}:
            code = "invalid_utf8"
        elif error.code in {"byte_limit", "depth_limit", "value_limit", "number_limit"}:
            code = "size_limit"
        else:
            code = "invalid_command"
        raise ApiError(code, "Text indentation rejected: " + code) from None


def _tagged(value):
    return {"kind": "text", "value": value}


def _output(value):
    return {"value": _tagged(value)}


def indent_text(text: str, prefix: str) -> str:
    """Prefix existing CRLF/CR/LF lines, without adding a final empty line.

    Both arguments must be built-in strict-Unicode strings; prefix cannot
    contain CR or LF. Validate even empty input and an empty prefix. Bound the
    complete tagged request/result and preflight expansion before allocation.
    """
    if type(text) is not str or type(prefix) is not str:
        raise ApiError("invalid_command", "Text indentation requires built-in text")
    raw_size = len(_serialize(encode_text, text))
    prefix_size = len(_serialize(encode_text, prefix))
    _serialize(encode_json, {"input": _tagged(text), "prefix": _tagged(prefix)})
    if "\r" in prefix or "\n" in prefix:
        raise ApiError("invalid_selection", "Text indentation prefix cannot contain CR or LF")
    lines = text.count("\r") + text.count("\n") - text.count("\r\n")
    if text and not text.endswith(("\r", "\n")):
        lines += 1
    # Escaping is additive over Unicode scalars. Include the full output port
    # map, and subtract only each serialized string's surrounding quotes.
    escaped_size = len(_serialize(encode_json, text)) - 2
    escaped_prefix_size = len(_serialize(encode_json, prefix)) - 2
    output_size = len(_serialize(encode_json, _output(""))) + escaped_size
    output_size += lines * escaped_prefix_size
    if raw_size + lines * prefix_size > _LIMITS.max_bytes or output_size > _LIMITS.max_bytes:
        raise ApiError("size_limit", "Text indentation exceeds the output limit")
    result = text
    if text and prefix:
        parts = []
        start = 0
        for ending in re.finditer(r"\r\n|\r|\n", text):
            parts.extend((prefix, text[start:ending.end()]))
            start = ending.end()
        if start < len(text):
            parts.extend((prefix, text[start:]))
        result = "".join(parts)
    _serialize(encode_json, _output(result))
    return result


def execute_indent(context, inputs):
    """Consume complete Runtime observations, including bounded provenance."""
    _serialize(encode_json, inputs)
    if type(inputs) is not dict or set(inputs) != {"input", "prefix"}:
        raise ApiError("invalid_command", "Text indentation requires input and prefix")
    values = []
    for key in ("input", "prefix"):
        observation = inputs[key]
        if (type(observation) is not dict or set(observation) != {"value", "sources"}
                or type(observation["sources"]) is not list):
            raise ApiError("invalid_command", "Text indentation inputs must be Runtime observations")
        tagged = observation["value"]
        if (type(tagged) is not dict or set(tagged) != {"kind", "value"}
                or type(tagged["kind"]) is not str or tagged["kind"] != "text"):
            raise ApiError("invalid_command", "Text indentation inputs must be tagged Text")
        values.append(tagged["value"])
    return _output(indent_text(*values))


def indent_definition(code: dict) -> dict:
    """Declare a pure, empty-state leaf backed by retained module bytes."""
    _serialize(encode_json, code)
    if type(code) is not dict:
        raise ApiError("invalid_command", "Text indentation definition requires a Code object")
    code = detached(code)
    code["entrypoint"] = "execute_indent"
    text = {"type": "object", "required": ["kind", "value"],
            "additionalProperties": False,
            "properties": {"kind": {"const": "text"}, "value": {"type": "string"}}}
    return detached({
        "ports": [
            {"id": key, "direction": "in", "mode": "value", "cardinality": "one",
             "type": text} for key in ("input", "prefix")
        ] + [
            {"id": "run", "direction": "in", "mode": "action", "cardinality": "one",
             "type": {"type": "null"}},
            {"id": "value", "direction": "out", "mode": "value", "cardinality": "one",
             "type": text}],
        "defaults": {},
        "state": {"schema": {"type": "object", "additionalProperties": False}, "initial": {}},
        "execution": {"behavior": "pure", "effects": []},
        "implementation": {"kind": "python", "code": code}})
