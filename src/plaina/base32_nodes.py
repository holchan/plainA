"""Canonical RFC 4648 uppercase padded base32 for ordinary octet/Text ports."""

import base64
import binascii

from plaina.api import ApiError, detached, validate_record
from plaina.serialization import Limits, SerializationError, decode_json, encode_json, encode_text

__all__ = ["encode_base32", "decode_base32", "base32_definition", "execute_encode", "execute_decode"]

_LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=32768)
_OCTET_LIMIT = 16384
_MESSAGE = "Base32 conversion rejected"
_TEXT = {"type": "object", "required": ["kind", "value"], "additionalProperties": False,
         "properties": {"kind": {"const": "text"}, "value": {"type": "string"}}}
_OCTETS = {"type": "object", "required": ["kind", "value"], "additionalProperties": False,
           "properties": {"kind": {"const": "json"}, "value": {
               "type": "array", "items": {"type": "integer", "minimum": 0, "maximum": 255}}}}


def _copy(value):
    try:
        return decode_json(encode_json(value, limits=_LIMITS), limits=_LIMITS)
    except SerializationError as error:
        if error.code in {"byte_limit", "depth_limit", "value_limit", "number_limit"}:
            code = "size_limit"
        elif error.code in {"invalid_unicode", "invalid_utf8"}:
            code = "invalid_utf8"
        else:
            code = "invalid_command"
        raise ApiError(code, _MESSAGE) from None


def _octets(value):
    if type(value) is not list:
        raise ApiError("invalid_command", _MESSAGE)
    # Validate the entire list before bytes() can coerce booleans or subclasses.
    for item in value:
        if type(item) is not int or not 0 <= item <= 255:
            raise ApiError("invalid_command", _MESSAGE)
    if len(value) > _OCTET_LIMIT:
        raise ApiError("size_limit", _MESSAGE)


def _base32_text(value):
    if type(value) is not str:
        raise ApiError("invalid_command", _MESSAGE)
    # Inspect the whole string, including a suffix after a full size budget.
    if any(0xD800 <= ord(character) <= 0xDFFF for character in value):
        raise ApiError("invalid_utf8", _MESSAGE)
    try:
        encode_text(value, limits=_LIMITS)
    except SerializationError:
        raise ApiError("size_limit", _MESSAGE) from None
    if not value.isascii():
        raise ApiError("invalid_command", _MESSAGE)


def encode_base32(octets):
    """Encode built-in integer octets as uppercase padded RFC 4648 text.

    Callers must not mutate inputs during validation. Results are detached.
    """
    _octets(octets)
    supplied = _copy({"kind": "json", "value": octets})["value"]
    result = base64.b32encode(bytes(supplied)).decode("ascii")
    return _copy({"kind": "text", "value": result})["value"]


def decode_base32(text):
    """Strictly decode one canonical spelling, including zero unused bits."""
    _base32_text(text)
    supplied = _copy({"kind": "text", "value": text})["value"]
    # Bound supplied UTF-8 and tagged JSON before allocating decoded data.
    try:
        data = base64.b32decode(supplied, casefold=False, map01=None)
    except (binascii.Error, ValueError):
        raise ApiError("invalid_command", _MESSAGE) from None
    if base64.b32encode(data).decode("ascii") != supplied:
        raise ApiError("invalid_command", _MESSAGE)
    if len(data) > _OCTET_LIMIT:
        raise ApiError("size_limit", _MESSAGE)
    return _copy({"kind": "json", "value": list(data)})["value"]


def base32_definition(code, operation):
    """Declare a pure retained leaf; construction never reads or executes code."""
    if type(operation) is not str or operation not in {"encode", "decode"}:
        raise ApiError("invalid_declaration", "Unsupported base32 operation")
    code = detached(code)
    validate_record("Code", code, "invalid_declaration")
    code["entrypoint"] = "execute_" + operation
    incoming, outgoing = (_OCTETS, _TEXT) if operation == "encode" else (_TEXT, _OCTETS)
    return detached({
        "ports": [
            {"id": "input", "direction": "in", "type": incoming,
             "cardinality": "one", "mode": "value"},
            {"id": "run", "direction": "in", "type": {"type": "null"},
             "cardinality": "one", "mode": "action"},
            {"id": "value", "direction": "out", "type": outgoing,
             "cardinality": "one", "mode": "value"}],
        "defaults": {},
        "state": {"schema": {"type": "object", "additionalProperties": False}, "initial": {}},
        "execution": {"behavior": "pure", "effects": []},
        "implementation": {"kind": "python", "code": code}})


def _input(inputs, kind):
    if type(inputs) is not dict or set(inputs) != {"input"}:
        raise ApiError("invalid_command", _MESSAGE)
    observation = inputs["input"]
    if (type(observation) is not dict or set(observation) != {"value", "sources"}
            or type(observation["sources"]) is not list):
        raise ApiError("invalid_command", _MESSAGE)
    value = observation["value"]
    if (type(value) is not dict or set(value) != {"kind", "value"}
            or type(value["kind"]) is not str or value["kind"] != kind):
        raise ApiError("invalid_command", _MESSAGE)
    (_octets if kind == "json" else _base32_text)(value["value"])
    request = _copy(inputs)
    try:
        validate_record("Observation", request["input"])
    except ApiError:
        raise ApiError("invalid_command", _MESSAGE) from None
    return request["input"]["value"]["value"]


def execute_encode(context, inputs):
    """Ordinary leaf ABI; Runtime owns explicit execution and original sources."""
    return _copy({"value": {"kind": "text", "value": encode_base32(_input(inputs, "json"))}})


def execute_decode(context, inputs):
    """Return derived octets without minting a Source or Capture digest."""
    return _copy({"value": {"kind": "json", "value": decode_base32(_input(inputs, "text"))}})
