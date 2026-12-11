"""Canonical standard and unpadded URL-safe base64 transport nodes."""

import base64
import binascii

from plaina.api import ApiError, detached, validate_record, validate_schema
from plaina.serialization import Limits, SerializationError, encode_json

__all__ = ["encode_base64", "decode_base64", "base64_definition",
           "execute_encode", "execute_decode", "encode_base64url", "decode_base64url",
           "execute_encode_urlsafe", "execute_decode_urlsafe"]

_LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=32768)
_RAW_LIMIT = 16384
_INVALID = "Base64 requires canonical standard text or integer octets"
_INVALID_URLSAFE = "Base64url requires canonical unpadded URL-safe text or integer octets"
_URLSAFE_ALPHABET = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_")
_TEXT = {"type": "object", "required": ["kind", "value"],
         "additionalProperties": False,
         "properties": {"kind": {"const": "text"}, "value": {"type": "string"}}}
_OCTETS = {"type": "object", "required": ["kind", "value"],
           "additionalProperties": False,
           "properties": {"kind": {"const": "json"}, "value": {
               "type": "array", "items": {"type": "integer", "minimum": 0, "maximum": 255}}}}


def _payload(value):
    # Bound compact JSON independently of raw bytes and transport text. Callers
    # have already checked the complete scalar/flat-array type contract.
    try:
        encode_json(value, limits=_LIMITS)
    except SerializationError as error:
        if error.code in {"byte_limit", "depth_limit", "value_limit"}:
            raise ApiError("size_limit", "Base64 payload exceeds compact JSON limits (65536 bytes)") from None
        raise ApiError("invalid_command", _INVALID) from None


def _raw_count(count):
    if count > _RAW_LIMIT:
        raise ApiError("size_limit", "Base64 raw octet count exceeds 16384")


def encode_base64(octets):
    """Encode a built-in list of built-in integer octets, without coercion."""
    return _encode(octets, urlsafe=False)


def _encode(octets, *, urlsafe):
    invalid = _INVALID_URLSAFE if urlsafe else _INVALID
    if type(octets) is not list:
        raise ApiError("invalid_command", invalid)
    # Check every member before conversion, including any invalid later suffix.
    # Do not copy an oversized list before its raw count has been bounded.
    for item in octets:
        if type(item) is not int or not 0 <= item <= 255:
            raise ApiError("invalid_command", invalid)
    _raw_count(len(octets))
    supplied = octets.copy()
    _payload(supplied)
    text = base64.b64encode(bytes(supplied), altchars=b"-_" if urlsafe else None).decode("ascii")
    if urlsafe:
        text = text.rstrip("=")
    if len(text) > _LIMITS.max_bytes:
        raise ApiError("size_limit", "Base64 text exceeds 65536 UTF-8 bytes")
    _payload(text)
    return text


def decode_base64(text):
    """Decode one exact canonical standard-base64 ASCII string into a new list."""
    if type(text) is not str or not text.isascii():
        raise ApiError("invalid_command", _INVALID)
    if len(text) > _LIMITS.max_bytes:
        raise ApiError("size_limit", "Base64 text exceeds 65536 UTF-8 bytes")
    _payload(text)
    # The supplied-text bound caps the decoder allocation even when the decoded
    # count will exceed the separate raw-octet budget.
    try:
        data = base64.b64decode(text, validate=True)
    except (binascii.Error, ValueError):
        raise ApiError("invalid_command", _INVALID) from None
    if base64.b64encode(data).decode("ascii") != text:
        raise ApiError("invalid_command", _INVALID)
    _raw_count(len(data))
    result = list(data)
    _payload(result)
    return result


def encode_base64url(octets):
    """Encode integer octets with the URL-safe alphabet and no padding."""
    return _encode(octets, urlsafe=True)


def decode_base64url(text):
    """Decode only canonical unpadded URL-safe ASCII, including zero unused bits."""
    if type(text) is not str or not text.isascii():
        raise ApiError("invalid_command", _INVALID_URLSAFE)
    if len(text) > _LIMITS.max_bytes:
        raise ApiError("size_limit", "Base64 text exceeds 65536 UTF-8 bytes")
    _payload(text)
    if len(text) % 4 == 1 or any(character not in _URLSAFE_ALPHABET for character in text):
        raise ApiError("invalid_command", _INVALID_URLSAFE)
    # Bound supplied text before allocating padding or decoded bytes. Padding is
    # internal only; re-encoding verifies the complete original spelling.
    try:
        data = base64.b64decode(text + "=" * (-len(text) % 4), altchars=b"-_", validate=True)
    except (binascii.Error, ValueError):
        raise ApiError("invalid_command", _INVALID_URLSAFE) from None
    if base64.urlsafe_b64encode(data).decode("ascii").rstrip("=") != text:
        raise ApiError("invalid_command", _INVALID_URLSAFE)
    _raw_count(len(data))
    result = list(data)
    _payload(result)
    return result


def base64_definition(code, operation):
    """Declare a pure retained-source leaf; Runtime verifies source/artifact pins."""
    if type(operation) is not str or operation not in {"encode", "decode", "encode_urlsafe", "decode_urlsafe"}:
        raise ApiError("invalid_declaration", "Unsupported base64 operation")
    code = detached(code)
    validate_record("Code", code, "invalid_declaration")
    code["entrypoint"] = "execute_" + operation
    incoming, outgoing = (_OCTETS, _TEXT) if operation in {"encode", "encode_urlsafe"} else (_TEXT, _OCTETS)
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


def execute_encode(context, inputs):
    """Ordinary leaf ABI; explicit run persistence belongs to Runtime."""
    return {"value": {"kind": "text", "value": encode_base64(inputs["input"]["value"]["value"])}}


def execute_decode(context, inputs):
    """Return derived octets; inherited sources continue to identify originals."""
    return {"value": {"kind": "json", "value": decode_base64(inputs["input"]["value"]["value"])}}


def _execute_urlsafe(inputs, transform, incoming, kind):
    if type(inputs) is not dict or set(inputs) != {"input"}:
        raise ApiError("invalid_command", _INVALID_URLSAFE)
    validate_record("Observation", inputs["input"], "invalid_command")
    validate_schema(incoming, inputs["input"]["value"], "invalid_command")
    value = {"kind": kind, "value": transform(inputs["input"]["value"]["value"])}
    # Include tag/envelope bytes in leaf output limits; helper payload budgets
    # do not enlarge Runtime admission or cumulative observation budgets.
    _payload(value)
    validate_record("Value", value, "invalid_result")
    return {"value": value}


def execute_encode_urlsafe(context, inputs):
    """Ordinary pure leaf; Runtime retains an occurrence only on explicit run."""
    return _execute_urlsafe(inputs, encode_base64url, _OCTETS, "text")


def execute_decode_urlsafe(context, inputs):
    """Return validated tagged octets while Runtime preserves inherited sources."""
    return _execute_urlsafe(inputs, decode_base64url, _TEXT, "json")
