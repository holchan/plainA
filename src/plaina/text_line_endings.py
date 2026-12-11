"""Bounded literal conversion of CRLF, CR and LF to an explicit convention."""

from plaina.api import ApiError, detached
from plaina.serialization import Limits, SerializationError, encode_json, encode_text

__all__ = ["convert_line_endings", "line_endings_definition", "execute_convert"]

_LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=16384)
_TARGETS = {"LF": "\n", "CRLF": "\r\n", "CR": "\r"}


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
        raise ApiError(code, "Line ending conversion rejected: " + code) from None


def _output(value):
    return {"value": {"kind": "text", "value": value}}


def convert_line_endings(value: str, target: str) -> str:
    """Convert CRLF pairs, then lone CR/LF, preserving every other code point.

    Both arguments are built-in strict-Unicode strings. ``target`` is exactly
    LF, CRLF or CR. The combined request and complete tagged output map have
    bounded public JSON representations; expansion is checked before allocation.
    """
    if type(value) is not str or type(target) is not str:
        raise ApiError("invalid_command", "Line ending conversion requires built-in text")
    _serialize(encode_json, {"input": value, "target": target})
    if target not in _TARGETS:
        raise ApiError("invalid_selection", "Line ending target must be LF, CRLF or CR")
    terminator = _TARGETS[target]
    characters = value.count("\r") + value.count("\n")
    endings = characters - value.count("\r\n")
    utf8_size = len(_serialize(encode_text, value)) - characters + endings * len(terminator)
    # JSON writes CR and LF as two bytes each. Other escapes (including NUL,
    # quotes and backslashes) keep their exact original cost.
    escaped_size = len(_serialize(encode_json, value)) - 2 - 2 * characters
    output_size = len(_serialize(encode_json, _output(""))) + escaped_size
    output_size += endings * 2 * len(terminator)
    if utf8_size > _LIMITS.max_bytes or output_size > _LIMITS.max_bytes:
        raise ApiError("size_limit", "Line ending conversion exceeds the output limit")
    result = value.replace("\r\n", "\n").replace("\r", "\n").replace("\n", terminator)
    _serialize(encode_json, _output(result))
    return result


def execute_convert(context, inputs):
    """Consume Runtime observations without changing their retained provenance."""
    # Validate the entire supplied envelope, including later/source data, before
    # interpreting tags or selecting a target. No ignored field bypasses limits.
    _serialize(encode_json, inputs)
    if type(inputs) is not dict or set(inputs) != {"input", "target"}:
        raise ApiError("invalid_command", "Line ending conversion requires input and target")
    values = []
    for key in ("input", "target"):
        observation = inputs[key]
        if (type(observation) is not dict or set(observation) != {"value", "sources"}
                or type(observation["sources"]) is not list):
            raise ApiError("invalid_command", "Line ending inputs must be Runtime observations")
        tagged = observation["value"]
        if (type(tagged) is not dict or set(tagged) != {"kind", "value"}
                or type(tagged["kind"]) is not str or tagged["kind"] != "text"):
            raise ApiError("invalid_command", "Line ending inputs must be tagged Text")
        values.append(tagged["value"])
    return _output(convert_line_endings(*values))


def line_endings_definition(code: dict) -> dict:
    """Declare an ordinary pure leaf backed by a detached retained Code record."""
    _serialize(encode_json, code)
    if type(code) is not dict:
        raise ApiError("invalid_command", "Line ending definition requires a Code object")
    code = detached(code)
    code["entrypoint"] = "execute_convert"
    text = {"type": "object", "required": ["kind", "value"],
            "additionalProperties": False,
            "properties": {"kind": {"const": "text"}, "value": {"type": "string"}}}
    return detached({
        "ports": [
            {"id": key, "direction": "in", "mode": "value", "cardinality": "one",
             "type": text} for key in ("input", "target")
        ] + [
            {"id": "run", "direction": "in", "mode": "action", "cardinality": "one",
             "type": {"type": "null"}},
            {"id": "value", "direction": "out", "mode": "value", "cardinality": "one",
             "type": text}],
        "defaults": {},
        "state": {"schema": {"type": "object", "additionalProperties": False}, "initial": {}},
        "execution": {"behavior": "pure", "effects": []},
        "implementation": {"kind": "python", "code": code}})
