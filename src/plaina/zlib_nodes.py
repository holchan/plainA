"""Bounded single-stream RFC1950 zlib for supplied octets, without file effects."""

import zlib

from plaina.api import ApiError, detached, validate_record
from plaina.serialization import Limits, SerializationError, decode_json, encode_json

__all__ = ["encode_zlib", "decode_zlib", "zlib_definition",
           "execute_encode", "execute_decode"]

_LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=32768)
_OCTET_LIMIT = 16384
_MESSAGE = "Zlib conversion rejected"
_OCTETS = {"type": "object", "required": ["kind", "value"], "additionalProperties": False,
           "properties": {"kind": {"const": "json"}, "value": {
               "type": "array", "items": {"type": "integer", "minimum": 0, "maximum": 255}}}}


def _copy(value):
    try:
        return decode_json(encode_json(value, limits=_LIMITS), limits=_LIMITS)
    except SerializationError as error:
        code = "size_limit" if error.code in {"byte_limit", "depth_limit", "value_limit"} else "invalid_command"
        raise ApiError(code, _MESSAGE) from None


def _octets(value):
    if type(value) is not list:
        raise ApiError("invalid_command", _MESSAGE)
    # Validate every member before bytes() can coerce bools or subclasses, even
    # when an earlier prefix has already reached a resource limit.
    for item in value:
        if type(item) is not int or not 0 <= item <= 255:
            raise ApiError("invalid_command", _MESSAGE)
    _count(len(value))


def _count(count):
    if count > _OCTET_LIMIT:
        raise ApiError("size_limit", _MESSAGE)


def encode_zlib(octets):
    """Encode built-in integer octets at level 6 with wbits=15 and no dictionary.

    Callers must not mutate inputs during validation. Results are detached.
    Reproducibility is scoped to the same installed standard library and zlib.
    """
    _octets(octets)
    supplied = _copy(octets)
    data = zlib.compress(bytes(supplied), level=6, wbits=15)
    _count(len(data))
    return _copy({"kind": "json", "value": list(data)})["value"]


def decode_zlib(octets):
    """Decode exactly one complete RFC1950 stream, including its Adler-32 checksum.

    The streaming decoder allocates at most the output ceiling plus one byte.
    No flush or unbounded expanded read occurs before checking the ceiling.
    """
    _octets(octets)
    supplied = _copy(octets)
    decoder = zlib.decompressobj(wbits=15)
    try:
        data = decoder.decompress(bytes(supplied), _OCTET_LIMIT + 1)
    except zlib.error:
        raise ApiError("invalid_command", _MESSAGE) from None
    _count(len(data))
    if not decoder.eof or decoder.unused_data or decoder.unconsumed_tail:
        raise ApiError("invalid_command", _MESSAGE)
    return _copy({"kind": "json", "value": list(data)})["value"]


def zlib_definition(code, operation):
    """Declare a pure retained-source leaf without reading or loading Code."""
    if type(operation) is not str or operation not in {"encode", "decode"}:
        raise ApiError("invalid_declaration", "Unsupported zlib operation")
    try:
        code = detached(code)
        validate_record("Code", code)
    except ApiError as error:
        if error.error["code"] == "size_limit":
            raise
        raise ApiError("invalid_declaration", "Invalid zlib Code record") from None
    code["entrypoint"] = "execute_" + operation
    return detached({
        "ports": [
            {"id": "input", "direction": "in", "type": _OCTETS,
             "cardinality": "one", "mode": "value"},
            {"id": "run", "direction": "in", "type": {"type": "null"},
             "cardinality": "one", "mode": "action"},
            {"id": "value", "direction": "out", "type": _OCTETS,
             "cardinality": "one", "mode": "value"}],
        "defaults": {},
        "state": {"schema": {"type": "object", "additionalProperties": False}, "initial": {}},
        "execution": {"behavior": "pure", "effects": []},
        "implementation": {"kind": "python", "code": code}})


def _input(inputs):
    request = _copy(inputs)
    if type(request) is not dict or set(request) != {"input"}:
        raise ApiError("invalid_command", _MESSAGE)
    try:
        validate_record("Observation", request["input"])
    except ApiError:
        raise ApiError("invalid_command", _MESSAGE) from None
    value = request["input"]["value"]
    if value["kind"] != "json":
        raise ApiError("invalid_command", _MESSAGE)
    return value["value"]


def execute_encode(context, inputs):
    """Ordinary leaf ABI; Runtime owns explicit runs and inherited sources."""
    return _copy({"value": {"kind": "json", "value": encode_zlib(_input(inputs))}})


def execute_decode(context, inputs):
    """Return derived octets without creating a File, Capture or publication."""
    return _copy({"value": {"kind": "json", "value": decode_zlib(_input(inputs))}})
