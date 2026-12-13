"""Bounded single-stream bzip2 for supplied octets, without file effects."""

import bz2

from plaina.api import ApiError, detached, validate_record
from plaina.serialization import Limits, SerializationError, decode_json, encode_json

__all__ = ["compress_octets", "decompress_octets", "bzip2_definition",
           "execute_compress", "execute_decompress"]

_LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=32768)
_OCTET_LIMIT = 16384
_MESSAGE = "Bzip2 conversion rejected"
_OCTETS = {"type": "object", "required": ["kind", "value"], "additionalProperties": False,
           "properties": {"kind": {"const": "json"}, "value": {
               "type": "array", "items": {"type": "integer", "minimum": 0, "maximum": 255}}}}


def _copy(value):
    try:
        return decode_json(encode_json(value, limits=_LIMITS), limits=_LIMITS)
    except SerializationError as error:
        if error.code in {"byte_limit", "depth_limit", "number_limit", "value_limit"}:
            code = "size_limit"
        elif error.code in {"invalid_unicode", "invalid_utf8"}:
            code = "invalid_utf8"
        else:
            code = "invalid_command"
        raise ApiError(code, _MESSAGE) from None


def _octets(value):
    if type(value) is not list:
        raise ApiError("invalid_command", _MESSAGE)
    # Validate the entire list before bytes() can coerce a malformed suffix.
    for item in value:
        if type(item) is not int or not 0 <= item <= 255:
            raise ApiError("invalid_command", _MESSAGE)
    _count(len(value))


def _count(count):
    if count > _OCTET_LIMIT:
        raise ApiError("size_limit", _MESSAGE)


def compress_octets(octets):
    """Compress built-in integer octets at fixed bzip2 level 6.

    Callers must not mutate inputs during validation. Results are detached;
    reproducibility is scoped to the same installed candidate.
    """
    _octets(octets)
    supplied = _copy(octets)
    data = bz2.compress(bytes(supplied), compresslevel=6)
    _count(len(data))
    return _copy({"kind": "json", "value": list(data)})["value"]


def decompress_octets(octets):
    """Decode exactly one complete stream, with a bounded expanded read."""
    _octets(octets)
    supplied = _copy(octets)
    decoder = bz2.BZ2Decompressor()
    try:
        data = decoder.decompress(bytes(supplied), max_length=_OCTET_LIMIT + 1)
    except (OSError, EOFError, ValueError):
        raise ApiError("invalid_command", _MESSAGE) from None
    _count(len(data))
    if not decoder.eof or decoder.unused_data:
        raise ApiError("invalid_command", _MESSAGE)
    return _copy({"kind": "json", "value": list(data)})["value"]


def bzip2_definition(code, operation):
    """Declare a pure retained-source leaf without reading or loading Code."""
    if type(operation) is not str or operation not in {"compress", "decompress"}:
        raise ApiError("invalid_declaration", "Unsupported bzip2 operation")
    try:
        code = detached(code)
        validate_record("Code", code, "invalid_declaration")
    except ApiError:
        raise ApiError("invalid_declaration", "Invalid bzip2 Code") from None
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
    if type(inputs) is not dict or set(inputs) != {"input"}:
        raise ApiError("invalid_command", _MESSAGE)
    observation = inputs["input"]
    if (type(observation) is not dict or set(observation) != {"value", "sources"}
            or type(observation["sources"]) is not list):
        raise ApiError("invalid_command", _MESSAGE)
    value = observation["value"]
    if (type(value) is not dict or set(value) != {"kind", "value"}
            or type(value["kind"]) is not str or value["kind"] != "json"):
        raise ApiError("invalid_command", _MESSAGE)
    _octets(value["value"])
    request = _copy(inputs)
    try:
        validate_record("Observation", request["input"])
    except ApiError:
        raise ApiError("invalid_command", _MESSAGE) from None
    return request["input"]["value"]["value"]


def execute_compress(context, inputs):
    """Ordinary leaf ABI; Runtime owns explicit runs and inherited sources."""
    return _copy({"value": {"kind": "json", "value": compress_octets(_input(inputs))}})


def execute_decompress(context, inputs):
    """Return derived octets without creating a File, Capture or publication."""
    return _copy({"value": {"kind": "json", "value": decompress_octets(_input(inputs))}})
