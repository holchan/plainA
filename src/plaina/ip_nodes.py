"""Pure numeric IP address Text and network-order octet interchange."""

from ipaddress import ip_address

from plaina.api import ApiError, detached, validate_record
from plaina.serialization import Limits, SerializationError, decode_json, encode_json

__all__ = ["address_octets", "format_address", "ip_definition", "execute_parse", "execute_format"]

_LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=16384)
_MESSAGE = "IP address conversion rejected"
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


def address_octets(text: str) -> list[int]:
    """Parse one complete numeric IPv4/IPv6 address; never resolve a name."""
    if type(text) is not str:
        raise ApiError("invalid_command", _MESSAGE)
    text = _copy(text)
    if ":" in text:
        if text.count(":") < 2 or ("." in text and text.rfind(":") > text.find(".")):
            raise ApiError("invalid_command", _MESSAGE)
        alphabet = "0123456789abcdefABCDEF:."
    else:
        if text.count(".") != 3:
            raise ApiError("invalid_command", _MESSAGE)
        alphabet = "0123456789."
    if any(character not in alphabet for character in text):
        raise ApiError("invalid_command", _MESSAGE)
    try:
        result = list(ip_address(text).packed)
    except ValueError:
        raise ApiError("invalid_command", _MESSAGE) from None
    return _copy({"kind": "json", "value": result})["value"]


def format_address(octets: list[int]) -> str:
    """Format exactly 4 or 16 built-in integer octets as canonical numeric Text."""
    if type(octets) is not list:
        raise ApiError("invalid_command", _MESSAGE)
    supplied = _copy(octets)
    # Check every member before bytes() could coerce bools or integer subclasses.
    if (any(type(item) is not int or not 0 <= item <= 255 for item in supplied)
            or len(supplied) not in {4, 16}):
        raise ApiError("invalid_command", _MESSAGE)
    result = str(ip_address(bytes(supplied)))
    return _copy({"kind": "text", "value": result})["value"]


def ip_definition(code: dict, operation: str) -> dict:
    """Declare a detached pure parse/format leaf without reading or running code."""
    if type(operation) is not str or operation not in {"parse", "format"}:
        raise ApiError("invalid_declaration", "Unsupported IP operation")
    try:
        code = detached(code)
        validate_record("Code", code, "invalid_declaration")
    except ApiError:
        raise ApiError("invalid_declaration", "Invalid IP Code record") from None
    code["entrypoint"] = "execute_" + operation
    incoming, outgoing = (_TEXT, _OCTETS) if operation == "parse" else (_OCTETS, _TEXT)
    return detached({
        "ports": [
            {"id": "input", "direction": "in", "mode": "value",
             "cardinality": "one", "type": incoming},
            {"id": "run", "direction": "in", "mode": "action",
             "cardinality": "one", "type": {"type": "null"}},
            {"id": "value", "direction": "out", "mode": "value",
             "cardinality": "one", "type": outgoing}],
        "defaults": {},
        "state": {"schema": {"type": "object", "additionalProperties": False}, "initial": {}},
        "execution": {"behavior": "pure", "effects": []},
        "implementation": {"kind": "python", "code": code}})


def _input(inputs, kind):
    request = _copy(inputs)
    if type(request) is not dict or set(request) != {"input"}:
        raise ApiError("invalid_command", _MESSAGE)
    try:
        validate_record("Observation", request["input"])
    except ApiError:
        raise ApiError("invalid_command", _MESSAGE) from None
    value = request["input"]["value"]
    if value["kind"] != kind:
        raise ApiError("invalid_command", _MESSAGE)
    return value["value"]


def execute_parse(context, inputs):
    """Consume a complete Text Observation; Runtime owns source evidence."""
    return _copy({"value": {"kind": "json", "value": address_octets(_input(inputs, "text"))}})


def execute_format(context, inputs):
    """Consume supplied octets without minting a Capture or Source digest."""
    return _copy({"value": {"kind": "text", "value": format_address(_input(inputs, "json"))}})
