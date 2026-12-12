"""Decode explicitly supplied TOML Text into ordinary retained JSON values."""

import tomllib

from plaina.api import ApiError, validate_record, validate_schema
from plaina.serialization import Limits, SerializationError, decode_json, encode_json, encode_text

__all__ = ["decode_toml", "toml_definition", "execute_decode"]

_LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=16384)
_MESSAGE = "TOML decoding rejected"
_TEXT = {"type": "object", "required": ["kind", "value"], "additionalProperties": False,
         "properties": {"kind": {"const": "text"}, "value": {"type": "string"}}}
_JSON = {"type": "object", "required": ["kind", "value"], "additionalProperties": False,
         "properties": {"kind": {"const": "json"}, "value": {}}}


def _rejected(error):
    if error.code in {"byte_limit", "depth_limit", "value_limit", "number_limit"}:
        code = "size_limit"
    elif error.code in {"invalid_unicode", "invalid_utf8"}:
        code = "invalid_utf8"
    else:
        code = "invalid_command"
    return ApiError(code, _MESSAGE)


def _copy(value):
    try:
        return decode_json(encode_json(value, limits=_LIMITS), limits=_LIMITS)
    except SerializationError as error:
        raise _rejected(error) from None
    except (RecursionError, MemoryError):
        raise ApiError("size_limit", _MESSAGE) from None


def _text(text):
    if type(text) is not str:
        raise ApiError("invalid_command", _MESSAGE)
    # Check the whole string, including invalid suffixes beyond the byte budget.
    if any(0xD800 <= ord(character) <= 0xDFFF for character in text):
        raise ApiError("invalid_utf8", _MESSAGE)
    try:
        encode_text(text, limits=_LIMITS)
    except SerializationError as error:
        raise _rejected(error) from None
    except MemoryError:
        raise ApiError("size_limit", _MESSAGE) from None


def decode_toml(text):
    """Decode a complete JSON-compatible TOML document without I/O or coercion.

    The complete tagged request and result obey the public serialization limits.
    Native date/time values and nonfinite numbers refuse the entire document.
    """
    _text(text)
    supplied = _copy({"kind": "text", "value": text})["value"]
    try:
        document = tomllib.loads(supplied)
    except tomllib.TOMLDecodeError:
        raise ApiError("invalid_command", _MESSAGE) from None
    except (RecursionError, MemoryError, ValueError):
        # ValueError also covers Python's unchanged decimal integer guard.
        raise ApiError("size_limit", _MESSAGE) from None
    return _copy({"kind": "json", "value": document})["value"]


def toml_definition(code):
    """Declare a pure leaf; publication verifies retained source/artifact pins."""
    code = _copy(code)
    try:
        validate_record("Code", code, "invalid_declaration")
    except ApiError:
        raise ApiError("invalid_declaration", _MESSAGE) from None
    code["entrypoint"] = "execute_decode"
    return _copy({
        "ports": [
            {"id": "input", "direction": "in", "type": _TEXT,
             "cardinality": "one", "mode": "value"},
            {"id": "run", "direction": "in", "type": {"type": "null"},
             "cardinality": "one", "mode": "action"},
            {"id": "value", "direction": "out", "type": _JSON,
             "cardinality": "one", "mode": "value"}],
        "defaults": {},
        "state": {"schema": {"type": "object", "additionalProperties": False}, "initial": {}},
        "execution": {"behavior": "pure", "effects": []},
        "implementation": {"kind": "python", "code": code}})


def execute_decode(context, inputs):
    """Consume complete Observations; Runtime owns occurrences and provenance."""
    if type(inputs) is not dict or set(inputs) != {"input"}:
        raise ApiError("invalid_command", _MESSAGE)
    observation = inputs["input"]
    if (type(observation) is not dict or set(observation) != {"value", "sources"}
            or type(observation["sources"]) is not list):
        raise ApiError("invalid_command", _MESSAGE)
    value = observation["value"]
    if (type(value) is not dict or set(value) != {"kind", "value"}
            or type(value["kind"]) is not str or value["kind"] != "text"):
        raise ApiError("invalid_command", _MESSAGE)
    _text(value["value"])
    request = _copy(inputs)
    try:
        validate_record("Observation", request["input"])
        validate_schema(_TEXT, request["input"]["value"])
    except ApiError:
        raise ApiError("invalid_command", _MESSAGE) from None
    document = decode_toml(request["input"]["value"]["value"])
    return _copy({"value": {"kind": "json", "value": document}})
