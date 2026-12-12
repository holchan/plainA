"""Strict, bounded UTF-8 encoding of one literal URL component."""

from urllib.parse import quote

from plaina.api import ApiError, detached
from plaina.serialization import Limits, SerializationError, decode_json, encode_json

__all__ = ["encode_component", "decode_component", "component_definition",
           "execute_encode", "execute_decode"]

_LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=16384)
_UNRESERVED = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-._~")
_HEX = frozenset("0123456789abcdefABCDEF")


def _detach(value):
    """Validate every supplied value before detaching or interpreting any of it."""
    try:
        return decode_json(encode_json(value, limits=_LIMITS), limits=_LIMITS)
    except SerializationError as error:
        if error.code in {"invalid_unicode", "invalid_utf8"}:
            code = "invalid_utf8"
        elif error.code in {"byte_limit", "depth_limit", "value_limit", "number_limit"}:
            code = "size_limit"
        else:
            code = "invalid_command"
        raise ApiError(code, "URL component rejected: " + code) from None


def _text(tagged):
    if (type(tagged) is not dict or set(tagged) != {"kind", "value"}
            or tagged["kind"] != "text" or type(tagged["value"]) is not str):
        raise ApiError("invalid_command", "URL component requires tagged Text")
    return tagged["value"]


def _transform(text, operation):
    if operation == "encode":
        value = quote(text, safe="-._~", encoding="utf-8", errors="strict")
    else:
        octets = bytearray()
        index = 0
        while index < len(text):
            character = text[index]
            if character in _UNRESERVED:
                octets.append(ord(character))
                index += 1
            elif (character == "%" and index + 2 < len(text)
                  and text[index + 1] in _HEX and text[index + 2] in _HEX):
                octets.append(int(text[index + 1:index + 3], 16))
                index += 3
            else:
                raise ApiError("invalid_selection", "URL component requires unreserved ASCII or percent triplets")
        try:
            value = octets.decode("utf-8", "strict")
        except UnicodeDecodeError:
            raise ApiError("invalid_utf8", "URL component requires strict UTF-8 bytes") from None
    # Escaping and percent expansion can exceed the budget even if input fits.
    return _detach({"value": {"kind": "text", "value": value}})


def encode_component(text: str) -> str:
    """Encode one supplied string, leaving only ASCII unreserved characters literal."""
    request = _detach({"input": {"kind": "text", "value": text}})
    return _transform(_text(request["input"]), "encode")["value"]["value"]


def decode_component(text: str) -> str:
    """Decode exactly once; raw reserved/non-ASCII text and invalid UTF-8 refuse."""
    request = _detach({"input": {"kind": "text", "value": text}})
    return _transform(_text(request["input"]), "decode")["value"]["value"]


def _execute(inputs, operation):
    inputs = _detach(inputs)
    if type(inputs) is not dict or set(inputs) != {"input"}:
        raise ApiError("invalid_command", "URL component requires one input observation")
    observation = inputs["input"]
    if (type(observation) is not dict or set(observation) != {"value", "sources"}
            or type(observation["sources"]) is not list):
        raise ApiError("invalid_command", "URL component requires a Text observation")
    return _transform(_text(observation["value"]), operation)


def execute_encode(context, inputs):
    """Encode resolved Text; Runtime owns provenance and retained occurrences."""
    return _execute(inputs, "encode")


def execute_decode(context, inputs):
    """Decode resolved Text without transport or form-query interpretation."""
    return _execute(inputs, "decode")


def component_definition(code: dict, operation: str) -> dict:
    """Declare a detached pure leaf for ``encode`` or ``decode``."""
    if type(operation) is not str or operation not in {"encode", "decode"}:
        raise ApiError("invalid_declaration", "Unknown URL component operation")
    code = detached(code)
    code["entrypoint"] = "execute_" + operation
    text_type = {"type": "object", "required": ["kind", "value"],
                 "additionalProperties": False,
                 "properties": {"kind": {"const": "text"}, "value": {"type": "string"}}}
    return detached({
        "ports": [
            {"id": "input", "direction": "in", "mode": "value", "cardinality": "one",
             "type": text_type},
            {"id": "run", "direction": "in", "mode": "action", "cardinality": "one",
             "type": {"type": "null"}},
            {"id": "value", "direction": "out", "mode": "value", "cardinality": "one",
             "type": text_type}],
        "defaults": {},
        "state": {"schema": {"type": "object", "additionalProperties": False}, "initial": {}},
        "execution": {"behavior": "pure", "effects": []},
        "implementation": {"kind": "python", "code": code}})
