"""SHA-256 of supplied octets through the ordinary pure leaf ABI."""

import hashlib

from plaina.api import ApiError, detached
from plaina.serialization import Limits, SerializationError, decode_json, encode_json

__all__ = ["sha256_octets", "digest_definition", "execute_digest"]

_LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=32768)


def _bounded(value):
    try:
        return decode_json(encode_json(value, limits=_LIMITS), limits=_LIMITS)
    except SerializationError as error:
        code = "size_limit" if error.code in (
            "byte_limit", "depth_limit", "value_limit", "number_limit") else "invalid_command"
        raise ApiError(code, "Octet digest rejected: " + code) from None


def sha256_octets(octets):
    """Return 64 lowercase hex characters for a complete bounded octet list.

    The compact JSON representation of the array must also fit 65,536 bytes.
    Validate every member before serialization or hashing; bytes() must never
    coerce booleans, subclasses or arbitrary iterables into accepted octets.
    """
    if type(octets) is not list:
        raise ApiError("invalid_command", "Octet digest requires integer octets")
    # Validate and hash one owned snapshot even if the caller edits its list.
    octets = octets.copy()
    if len(octets) > 16384:
        raise ApiError("size_limit", "Octet digest exceeds the octet count limit")
    if any(type(item) is not int or not 0 <= item <= 255 for item in octets):
        raise ApiError("invalid_command", "Octet digest requires integer octets")
    bounded = _bounded(octets)
    result = hashlib.sha256(bytes(bounded)).hexdigest()
    return _bounded({"kind": "text", "value": result})["value"]


def digest_definition(code):
    """Declare a pure retained leaf; publication verifies the detached Code pin."""
    code = detached(code)
    code["entrypoint"] = "execute_digest"
    octet_type = {"type": "object", "required": ["kind", "value"],
                  "additionalProperties": False,
                  "properties": {"kind": {"const": "json"}, "value": {
                      "type": "array", "items": {
                          "type": "integer", "minimum": 0, "maximum": 255}}}}
    text_type = {"type": "object", "required": ["kind", "value"],
                 "additionalProperties": False,
                 "properties": {"kind": {"const": "text"}, "value": {"type": "string"}}}
    return detached({
        "ports": [
            {"id": "input", "direction": "in", "mode": "value", "cardinality": "one",
             "type": octet_type},
            {"id": "run", "direction": "in", "mode": "action", "cardinality": "one",
             "type": {"type": "null"}},
            {"id": "value", "direction": "out", "mode": "value", "cardinality": "one",
             "type": text_type}],
        "defaults": {},
        "state": {"schema": {"type": "object", "additionalProperties": False}, "initial": {}},
        "execution": {"behavior": "pure", "effects": []},
        "implementation": {"kind": "python", "code": code}})


def execute_digest(context, inputs):
    """Consume resolved Observations; Runtime owns provenance and retention."""
    observation = inputs.get("input") if type(inputs) is dict else None
    tagged = observation.get("value") if type(observation) is dict else None
    if (type(tagged) is not dict or set(tagged) != {"kind", "value"}
            or type(tagged["kind"]) is not str or tagged["kind"] != "json"):
        raise ApiError("invalid_command", "Octet digest requires a tagged octet input")
    return {"value": {"kind": "text", "value": sha256_octets(tagged["value"])}}
