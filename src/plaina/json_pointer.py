"""Bounded RFC 6901 string conversion, without document or URI resolution."""

from plaina.api import ApiError, detached
from plaina.serialization import Limits, SerializationError, decode_json, encode_json

__all__ = ["encode_pointer", "decode_pointer", "pointer_definition",
           "execute_encode", "execute_decode"]

_LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=16384)
_JSON = {"type": "object", "required": ["kind", "value"],
         "additionalProperties": False,
         "properties": {"kind": {"const": "json"}, "value": {}}}
_TEXT = {"type": "object", "required": ["kind", "value"],
         "additionalProperties": False,
         "properties": {"kind": {"const": "text"}, "value": {"type": "string"}}}


def _refuse(code="invalid_command"):
    raise ApiError(code, "JSON Pointer conversion rejected: " + code) from None


def _copy(value):
    """Validate and detach the entire request or tagged output before use."""
    try:
        return decode_json(encode_json(value, limits=_LIMITS), limits=_LIMITS)
    except SerializationError as error:
        if error.code in ("invalid_unicode", "invalid_utf8"):
            _refuse("invalid_utf8")
        if error.code in ("byte_limit", "depth_limit", "value_limit", "number_limit"):
            _refuse("size_limit")
        _refuse()


def encode_pointer(tokens):
    """Encode up to 32 literal strings; an empty list denotes the root pointer."""
    tokens = _copy({"input": {"kind": "json", "value": tokens}})["input"]["value"]
    if type(tokens) is not list or any(type(token) is not str for token in tokens):
        _refuse()
    if len(tokens) > 32:
        _refuse("size_limit")
    text = "".join("/" + token.replace("~", "~0").replace("/", "~1") for token in tokens)
    return _copy({"kind": "text", "value": text})["value"]


def decode_pointer(text):
    """Decode string-form escapes once, retaining numeric spellings as strings."""
    text = _copy({"input": {"kind": "text", "value": text}})["input"]["value"]
    if type(text) is not str or (text and not text.startswith("/")):
        _refuse()
    if text.count("/") > 32:
        _refuse("size_limit")
    tokens = [] if text == "" else text[1:].split("/")
    for token in tokens:
        index = 0
        while index < len(token):
            if token[index] == "~":
                if index + 1 == len(token) or token[index + 1] not in "01":
                    _refuse()
                index += 1
            index += 1
    result = [token.replace("~1", "/").replace("~0", "~") for token in tokens]
    return _copy({"kind": "json", "value": result})["value"]


def pointer_definition(code, operation):
    """Declare an ordinary pure leaf using a retained capture of this module."""
    if type(operation) is not str or operation not in ("encode", "decode"):
        raise ApiError("invalid_declaration", "Unsupported JSON Pointer conversion")
    code = detached(code)
    code["entrypoint"] = "execute_" + operation
    input_type, output_type = (_JSON, _TEXT) if operation == "encode" else (_TEXT, _JSON)
    return detached({
        "ports": [
            {"id": "input", "direction": "in", "type": input_type,
             "cardinality": "one", "mode": "value"},
            {"id": "run", "direction": "in", "type": {"type": "null"},
             "cardinality": "one", "mode": "action"},
            {"id": "value", "direction": "out", "type": output_type,
             "cardinality": "one", "mode": "value"}],
        "defaults": {},
        "state": {"schema": {"type": "object", "additionalProperties": False},
                  "initial": {}},
        "execution": {"behavior": "pure", "effects": []},
        "implementation": {"kind": "python", "code": code}})


def _input(inputs, kind):
    if type(inputs) is not dict or set(inputs) != {"input"}:
        _refuse()
    observation = inputs["input"]
    if (type(observation) is not dict or set(observation) != {"value", "sources"}
            or type(observation["sources"]) is not list):
        _refuse()
    tagged = observation["value"]
    tagged = _copy({"input": tagged})["input"]
    if (type(tagged) is not dict or set(tagged) != {"kind", "value"}
            or type(tagged["kind"]) is not str or tagged["kind"] != kind):
        _refuse()
    return tagged["value"]


def execute_encode(context, inputs):
    """Consume resolved token data; Runtime owns occurrences and provenance."""
    return {"value": {"kind": "text", "value": encode_pointer(_input(inputs, "json"))}}


def execute_decode(context, inputs):
    """Consume supplied Text without dereferencing or interpreting any token."""
    return {"value": {"kind": "json", "value": decode_pointer(_input(inputs, "text"))}}
