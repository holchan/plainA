"""Pure strict UTF-8 leaves between literal Text and protocol octets."""

from plaina.api import ApiError, detached, validate_record
from plaina.serialization import (
    Limits, SerializationError, decode_json, decode_text, encode_json, encode_text,
)

__all__ = ["encode_utf8", "decode_utf8", "utf8_definition", "execute_encode", "execute_decode"]

_LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=32768)
_RAW_LIMITS = Limits(max_bytes=16384, max_depth=16, max_values=32768)
_MESSAGE = "UTF-8 conversion rejected"
_TEXT = {"type": "object", "required": ["kind", "value"], "additionalProperties": False,
         "properties": {"kind": {"const": "text"}, "value": {"type": "string"}}}
_OCTETS = {"type": "object", "required": ["kind", "value"], "additionalProperties": False,
           "properties": {"kind": {"const": "json"}, "value": {
               "type": "array", "items": {"type": "integer", "minimum": 0, "maximum": 255}}}}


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


def _text(value):
    if type(value) is not str:
        raise ApiError("invalid_command", _MESSAGE)
    # Inspect the complete string, including an invalid suffix beyond a budget.
    if any(0xD800 <= ord(character) <= 0xDFFF for character in value):
        raise ApiError("invalid_utf8", _MESSAGE)


def _octets(value):
    if type(value) is not list:
        raise ApiError("invalid_command", _MESSAGE)
    # Do not let bytes() coerce bools or subclasses, even in a later member.
    for item in value:
        if type(item) is not int or not 0 <= item <= 255:
            raise ApiError("invalid_command", _MESSAGE)
    if len(value) > _RAW_LIMITS.max_bytes:
        raise ApiError("size_limit", _MESSAGE)


def encode_utf8(text):
    """Encode built-in scalar Unicode text, preserving every character.

    Callers must not mutate inputs during validation. Results are detached.
    """
    _text(text)
    supplied = _copy({"kind": "text", "value": text})["value"]
    try:
        result = list(encode_text(supplied, limits=_RAW_LIMITS))
    except SerializationError as error:
        raise _rejected(error) from None
    return _copy({"kind": "json", "value": result})["value"]


def decode_utf8(octets):
    """Decode built-in integer octets as strict UTF-8, without BOM stripping."""
    _octets(octets)
    supplied = _copy({"kind": "json", "value": octets})["value"]
    try:
        result = decode_text(bytes(supplied), limits=_RAW_LIMITS)
    except SerializationError as error:
        raise _rejected(error) from None
    return _copy({"kind": "text", "value": result})["value"]


def utf8_definition(code, operation):
    """Declare a pure retained-source leaf without reading or executing source."""
    if type(operation) is not str or operation not in {"encode", "decode"}:
        raise ApiError("invalid_declaration", "Unsupported UTF-8 operation")
    code = detached(code)
    validate_record("Code", code, "invalid_declaration")
    code["entrypoint"] = "execute_" + operation
    incoming, outgoing = (_TEXT, _OCTETS) if operation == "encode" else (_OCTETS, _TEXT)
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
    (_text if kind == "text" else _octets)(value["value"])
    request = _copy(inputs)
    try:
        validate_record("Observation", request["input"])
    except ApiError:
        raise ApiError("invalid_command", _MESSAGE) from None
    return request["input"]["value"]["value"]


def execute_encode(context, inputs):
    """Ordinary leaf ABI; Runtime owns occurrences and consumed revisions."""
    return _copy({"value": {"kind": "json", "value": encode_utf8(_input(inputs, "text"))}})


def execute_decode(context, inputs):
    """Return derived Text; Runtime retains inherited original sources."""
    return _copy({"value": {"kind": "text", "value": decode_utf8(_input(inputs, "json"))}})
