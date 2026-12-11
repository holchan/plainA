"""Strict hexadecimal transport for supplied octets, without I/O or decoding."""

from plaina.api import ApiError, detached, validate_record
from plaina.serialization import Limits, SerializationError, decode_json, encode_json

__all__ = ["encode_hex", "decode_hex", "hex_definition", "execute_encode", "execute_decode"]

_LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=32768)
_OCTET_LIMIT = 16384
_MESSAGE = "Hex conversion rejected"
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
    if len(value) > _OCTET_LIMIT or len(value) * 2 > _LIMITS.max_bytes:
        raise ApiError("size_limit", _MESSAGE)


def _hex_text(value):
    if type(value) is not str:
        raise ApiError("invalid_command", _MESSAGE)
    # Check every code point, including later suffixes, before allocating bytes.
    if any(0xD800 <= ord(character) <= 0xDFFF for character in value):
        raise ApiError("invalid_utf8", _MESSAGE)
    if any(character not in "0123456789abcdefABCDEF" for character in value):
        raise ApiError("invalid_command", _MESSAGE)
    if len(value) > _LIMITS.max_bytes:
        raise ApiError("size_limit", _MESSAGE)
    if len(value) % 2:
        raise ApiError("invalid_command", _MESSAGE)
    if len(value) // 2 > _OCTET_LIMIT:
        raise ApiError("size_limit", _MESSAGE)


def encode_hex(octets):
    """Return two lowercase ASCII hex characters per built-in integer octet.

    Callers must not mutate inputs during validation. Returned values are detached.
    """
    _octets(octets)
    supplied = _copy(octets)
    result = bytes(supplied).hex()
    return _copy({"kind": "text", "value": result})["value"]


def decode_hex(text):
    """Decode complete even-length ASCII hex, accepting either letter case."""
    _hex_text(text)
    supplied = _copy(text)
    result = list(bytes.fromhex(supplied))
    return _copy({"kind": "json", "value": result})["value"]


def hex_definition(code, operation):
    """Declare a pure retained leaf; construction never reads or executes code."""
    if type(operation) is not str or operation not in {"encode", "decode"}:
        raise ApiError("invalid_declaration", "Unsupported hex operation")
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
    (_octets if kind == "json" else _hex_text)(value["value"])
    request = _copy(inputs)
    try:
        validate_record("Observation", request["input"])
    except ApiError:
        raise ApiError("invalid_command", _MESSAGE) from None
    return request["input"]["value"]["value"]


def execute_encode(context, inputs):
    """Ordinary leaf ABI; Runtime owns explicit execution and original sources."""
    return _copy({"value": {"kind": "text", "value": encode_hex(_input(inputs, "json"))}})


def execute_decode(context, inputs):
    """Return derived octets without minting a Source or Capture digest."""
    return _copy({"value": {"kind": "json", "value": decode_hex(_input(inputs, "text"))}})
