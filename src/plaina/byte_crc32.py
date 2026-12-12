"""Unsigned IEEE CRC32 of supplied octets through the ordinary pure leaf ABI."""

import zlib

from plaina.api import ApiError, detached
from plaina.serialization import Limits, SerializationError, decode_json, encode_json

__all__ = ["crc32_octets", "crc32_definition", "execute_crc32"]

_LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=32768)


def _bounded(value):
    try:
        return decode_json(encode_json(value, limits=_LIMITS), limits=_LIMITS)
    except SerializationError as error:
        code = "size_limit" if error.code in (
            "byte_limit", "depth_limit", "value_limit", "number_limit") else "invalid_command"
        raise ApiError(code, "CRC32 rejected: " + code) from None


def crc32_octets(octets):
    """Return an unsigned checksum of a complete bounded built-in octet list.

    Snapshot before validation; reject every invalid member before conversion or
    checksumming. The byte budget includes the entire tagged JSON envelope.
    """
    if type(octets) is not list:
        raise ApiError("invalid_command", "CRC32 requires integer octets")
    octets = octets.copy()
    if len(octets) > 16384:
        raise ApiError("size_limit", "CRC32 exceeds the octet count limit")
    if any(type(item) is not int or not 0 <= item <= 255 for item in octets):
        raise ApiError("invalid_command", "CRC32 requires integer octets")
    bounded = _bounded({"kind": "json", "value": octets})
    result = zlib.crc32(bytes(bounded["value"]), 0) & 0xffffffff
    return _bounded({"kind": "json", "value": result})["value"]


def crc32_definition(code):
    """Declare a pure retained leaf; publication verifies the detached Code pin."""
    code = detached(code)
    code["entrypoint"] = "execute_crc32"
    octet_type = {"type": "object", "required": ["kind", "value"],
                  "additionalProperties": False,
                  "properties": {"kind": {"const": "json"}, "value": {
                      "type": "array", "items": {
                          "type": "integer", "minimum": 0, "maximum": 255}}}}
    # Runtime binds equal schemas. Declare the existing numeric consumer shape;
    # the implementation guarantees a built-in integer in the unsigned range.
    number_type = {"type": "object", "required": ["kind", "value"],
                   "additionalProperties": False,
                   "properties": {"kind": {"const": "json"}, "value": {"type": "number"}}}
    return detached({
        "ports": [
            {"id": "input", "direction": "in", "mode": "value", "cardinality": "one",
             "type": octet_type},
            {"id": "run", "direction": "in", "mode": "action", "cardinality": "one",
             "type": {"type": "null"}},
            {"id": "value", "direction": "out", "mode": "value", "cardinality": "one",
             "type": number_type}],
        "defaults": {},
        "state": {"schema": {"type": "object", "additionalProperties": False}, "initial": {}},
        "execution": {"behavior": "pure", "effects": []},
        "implementation": {"kind": "python", "code": code}})


def execute_crc32(context, inputs):
    """Consume resolved Observations; Runtime owns provenance and retention."""
    observation = inputs.get("input") if type(inputs) is dict else None
    tagged = observation.get("value") if type(observation) is dict else None
    if (type(tagged) is not dict or set(tagged) != {"kind", "value"}
            or type(tagged["kind"]) is not str or tagged["kind"] != "json"):
        raise ApiError("invalid_command", "CRC32 requires a tagged octet input")
    return {"value": {"kind": "json", "value": crc32_octets(tagged["value"])}}
