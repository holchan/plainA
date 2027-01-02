"""Pure strict UTF-16 leaves with an explicitly supplied byte order."""

from plaina.api import ApiError, detached, validate_record
from plaina.node_library import node_definition
from plaina.serialization import Limits, SerializationError, decode_json, encode_json

__all__ = ["encode_utf16", "decode_utf16", "utf16_definition",
           "execute_encode", "execute_decode"]

_LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=32768)
_RAW_LIMIT = 16384
_MESSAGE = "UTF-16 conversion rejected"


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


def _text(value, *, utf16=False):
    if type(value) is not str:
        raise ApiError("invalid_command", _MESSAGE)
    # Check the complete string before either codec or a size check can hide a
    # malformed suffix. Surrogates are not Unicode scalar Text.
    utf8_size = 0
    utf16_size = 0
    for character in value:
        point = ord(character)
        if 0xD800 <= point <= 0xDFFF:
            raise ApiError("invalid_utf8", _MESSAGE)
        if point <= 0x7F:
            utf8_size += 1
        elif point <= 0x7FF:
            utf8_size += 2
        elif point <= 0xFFFF:
            utf8_size += 3
        else:
            utf8_size += 4
        if utf16:
            utf16_size += 4 if point > 0xFFFF else 2
    if utf8_size > _LIMITS.max_bytes or (utf16 and utf16_size > _RAW_LIMIT):
        raise ApiError("size_limit", _MESSAGE)


def _order(value):
    _text(value)
    if value not in {"little", "big"}:
        raise ApiError("invalid_command", _MESSAGE)


def _octets(value):
    if type(value) is not list:
        raise ApiError("invalid_command", _MESSAGE)
    # Inspect every member before bytes() can coerce bools or subclasses.
    for item in value:
        if type(item) is not int or not 0 <= item <= 255:
            raise ApiError("invalid_command", _MESSAGE)
    if len(value) > _RAW_LIMIT:
        raise ApiError("size_limit", _MESSAGE)
    if len(value) % 2:
        raise ApiError("invalid_utf8", _MESSAGE)


def encode_utf16(text, byte_order):
    """Encode scalar Text in the supplied order without adding a BOM."""
    _text(text, utf16=True)
    _order(byte_order)
    supplied = _copy({"input": {"kind": "text", "value": text},
                      "byte_order": {"kind": "text", "value": byte_order}})
    order = supplied["byte_order"]["value"]
    try:
        result = list(supplied["input"]["value"].encode(
            "utf-16-le" if order == "little" else "utf-16-be", "strict"))
    except UnicodeEncodeError:
        raise ApiError("invalid_utf8", _MESSAGE) from None
    return _copy({"kind": "json", "value": result})["value"]


def decode_utf16(octets, byte_order):
    """Decode in the supplied order, preserving any leading U+FEFF as Text."""
    _octets(octets)
    _order(byte_order)
    supplied = _copy({"input": {"kind": "json", "value": octets},
                      "byte_order": {"kind": "text", "value": byte_order}})
    order = supplied["byte_order"]["value"]
    try:
        result = bytes(supplied["input"]["value"]).decode(
            "utf-16-le" if order == "little" else "utf-16-be", "strict")
    except UnicodeDecodeError:
        raise ApiError("invalid_utf8", _MESSAGE) from None
    return _copy({"kind": "text", "value": result})["value"]


def utf16_definition(code, operation):
    """Declare a pure retained UTF-16 leaf without reading or executing Code."""
    if type(operation) is not str or operation not in {"encode", "decode"}:
        raise ApiError("invalid_declaration", "Unsupported UTF-16 operation")
    try:
        code = detached(code)
        validate_record("Code", code, "invalid_declaration")
    except ApiError:
        raise ApiError("invalid_declaration", "Invalid UTF-16 Code") from None
    body = node_definition(code, operation + "_text")
    ports = body["ports"]
    text_port = ports[0] if operation == "encode" else ports[-1]
    ports.insert(1, {**ports[0], "id": "byte_order", "type": detached(text_port["type"])})
    body["implementation"]["code"]["entrypoint"] = "execute_" + operation
    return body


def _input(inputs, operation):
    # Check operand types before JSON can encounter a non-octet surrogate or
    # convert anything. Every source still belongs to the complete boundary.
    if type(inputs) is not dict or set(inputs) != {"input", "byte_order"}:
        raise ApiError("invalid_command", _MESSAGE)
    expected_kind = "text" if operation == "encode" else "json"
    for name, kind in (("input", expected_kind), ("byte_order", "text")):
        observation = inputs[name]
        if (type(observation) is not dict or set(observation) != {"value", "sources"}
                or type(observation["sources"]) is not list):
            raise ApiError("invalid_command", _MESSAGE)
        value = observation["value"]
        if (type(value) is not dict or set(value) != {"kind", "value"}
                or type(value["kind"]) is not str or value["kind"] != kind):
            raise ApiError("invalid_command", _MESSAGE)
    if operation == "encode":
        _text(inputs["input"]["value"]["value"], utf16=True)
    else:
        _octets(inputs["input"]["value"]["value"])
    _order(inputs["byte_order"]["value"]["value"])
    request = _copy(inputs)
    input_observation = request["input"]
    order_observation = request["byte_order"]
    try:
        validate_record("Observation", input_observation)
        validate_record("Observation", order_observation)
    except ApiError:
        raise ApiError("invalid_command", _MESSAGE) from None
    input_value = input_observation["value"]
    order_value = order_observation["value"]
    return input_value["value"], order_value["value"]


def execute_encode(context, inputs):
    """Runtime leaf ABI; Runtime owns occurrences and inherited sources."""
    text, order = _input(inputs, "encode")
    return _copy({"value": {"kind": "json", "value": encode_utf16(text, order)}})


def execute_decode(context, inputs):
    """Runtime leaf ABI; return derived Text without creating a source."""
    octets, order = _input(inputs, "decode")
    return _copy({"value": {"kind": "text", "value": decode_utf16(octets, order)}})
