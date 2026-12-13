"""Unsigned Adler-32 of supplied octets through the ordinary pure leaf ABI."""

import zlib

from plaina.api import ApiError, detached, validate_record
from plaina.math_nodes import math_definition
from plaina.node_library import node_definition
from plaina.serialization import Limits, SerializationError, decode_json, encode_json

__all__ = ["adler32_octets", "adler32_definition", "execute_adler32"]

_LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=32768)
_MAX_OCTETS = 16384


def _reject(code):
    raise ApiError(code, "Adler-32 rejected")


def _bounded(value):
    try:
        return decode_json(encode_json(value, limits=_LIMITS), limits=_LIMITS)
    except SerializationError as error:
        if error.code in {"byte_limit", "depth_limit", "value_limit", "number_limit"}:
            code = "size_limit"
        elif error.code in {"invalid_unicode", "invalid_utf8"}:
            code = "invalid_utf8"
        else:
            code = "invalid_command"
        raise ApiError(code, "Adler-32 rejected") from None


def _octets(octets):
    if type(octets) is not list:
        _reject("invalid_command")
    octets = octets[:_MAX_OCTETS + 1]
    if len(octets) > _MAX_OCTETS:
        _reject("size_limit")
    if any(type(item) is not int or not 0 <= item <= 255 for item in octets):
        _reject("invalid_command")
    return octets


def _checksum(octets):
    return zlib.adler32(bytes(octets), 1) & 0xffffffff


def adler32_octets(octets):
    """Checksum a snapshot of a complete bounded built-in list of integer octets."""
    request = _bounded({"kind": "json", "value": _octets(octets)})
    return _bounded({"kind": "json", "value": _checksum(request["value"])})["value"]


def adler32_definition(code):
    """Declare a pure retained leaf; publication verifies the detached Code pin."""
    code = detached(code)
    code["entrypoint"] = "execute_adler32"
    octet_type = node_definition(code, "encode_text")["ports"][-1]["type"]
    number_type = math_definition(code, "equal")["ports"][1]["type"]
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


def _value_field(record, inputs):
    """Only look up and copy two-field records with built-in string keys."""
    if type(record) is not dict or len(record) != 2:
        _bounded(inputs)
        _reject("invalid_command")
    if any(type(key) is not str for key in record):
        _reject("invalid_command")
    return record.get("value")


def execute_adler32(context, inputs):
    """Consume full bounded Observations; Runtime owns provenance and retention."""
    if type(inputs) is not dict or len(inputs) != 1:
        _reject("invalid_command")
    port, observation = next(iter(inputs.items()))
    if type(port) is not str:
        _reject("invalid_command")
    tagged = _value_field(observation, inputs)
    snapshot = _octets(_value_field(tagged, inputs))
    request = _bounded({port: {**observation, "value": {**tagged, "value": snapshot}}})
    if port != "input":
        _reject("invalid_command")
    try:
        validate_record("Observation", request["input"])
    except ApiError:
        raise ApiError("invalid_command", "Adler-32 rejected") from None
    tagged = request["input"]["value"]
    if tagged["kind"] != "json":
        _reject("invalid_command")
    result = _checksum(tagged["value"])
    return _bounded({"value": {"kind": "json", "value": result}})
