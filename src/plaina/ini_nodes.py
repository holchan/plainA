"""Bounded supplied-text INI decoding as an ordinary pure retained leaf."""

from configparser import ConfigParser, Error as ConfigError

from plaina.api import ApiError, detached, validate_record, validate_schema
from plaina.serialization import Limits, SerializationError, decode_json, encode_json

__all__ = ["decode_ini", "ini_definition", "execute_decode"]

_LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=32768)
_MESSAGE = "INI decoding rejected"
_TEXT = {"type": "object", "required": ["kind", "value"],
         "additionalProperties": False,
         "properties": {"kind": {"const": "text"}, "value": {"type": "string"}}}
_JSON = {"type": "object", "required": ["kind", "value"],
         "additionalProperties": False,
         "properties": {"kind": {"const": "json"}, "value": {}}}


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


def _text(value):
    if type(value) is not str:
        raise ApiError("invalid_command", _MESSAGE)
    # Inspect the whole string, including a malformed suffix beyond the budget.
    if any(0xD800 <= ord(character) <= 0xDFFF for character in value):
        raise ApiError("invalid_utf8", _MESSAGE)


def decode_ini(text):
    """Return defaults and ordered sections with literal effective string values.

    The complete helper request and result use the public serialization limits.
    Callers must not mutate supplied containers during validation.
    """
    _text(text)
    text = _copy({"text": text})["text"]
    parser = ConfigParser(interpolation=None, strict=True, allow_no_value=False,
                          inline_comment_prefixes=None)
    parser.optionxform = str
    try:
        # strict=True exempts repeated DEFAULT headers. A syntax-only pass with
        # an absent default name makes DEFAULT an ordinary strict section too.
        absent = "__ini_no_defaults__"
        while absent in text:
            absent += "_"
        syntax = ConfigParser(interpolation=None, strict=True, allow_no_value=False,
                              inline_comment_prefixes=None, default_section=absent)
        syntax.optionxform = str
        syntax.read_string(text)
        parser.read_string(text)
    except ConfigError:
        raise ApiError("invalid_command", _MESSAGE) from None
    names = parser.sections()
    if len(names) > 256:
        raise ApiError("size_limit", _MESSAGE)
    defaults = dict(parser.defaults())
    entries = len(defaults)
    for name in names:
        entries += len(parser[name])
        if entries > 1024:
            raise ApiError("size_limit", _MESSAGE)
    if entries > 1024:
        raise ApiError("size_limit", _MESSAGE)
    return _copy({"defaults": defaults, "sections": [
        {"name": name, "values": dict(parser.items(name, raw=True))} for name in names]})


def ini_definition(code):
    """Declare a detached pure leaf; publication verifies its retained source."""
    code = detached(code)
    validate_record("Code", code, "invalid_declaration")
    code["entrypoint"] = "execute_decode"
    return detached({
        "ports": [
            {"id": "input", "direction": "in", "type": _TEXT,
             "cardinality": "one", "mode": "value"},
            {"id": "run", "direction": "in", "type": {"type": "null"},
             "cardinality": "one", "mode": "action"},
            {"id": "value", "direction": "out", "type": _JSON,
             "cardinality": "one", "mode": "value"}],
        "defaults": {},
        "state": {"schema": {"type": "object", "additionalProperties": False}, "initial": {}},
        "execution": {"behavior": "pure", "effects": []},
        "implementation": {"kind": "python", "code": code}})


def execute_decode(context, inputs):
    """Consume complete Observations; Runtime owns occurrences and evidence."""
    if type(inputs) is not dict or set(inputs) != {"input"}:
        raise ApiError("invalid_command", _MESSAGE)
    observation = inputs["input"]
    if type(observation) is not dict or set(observation) != {"value", "sources"}:
        raise ApiError("invalid_command", _MESSAGE)
    value = observation["value"]
    if type(value) is not dict or set(value) != {"kind", "value"}:
        raise ApiError("invalid_command", _MESSAGE)
    _text(value["value"])
    request = _copy(inputs)
    try:
        validate_record("Observation", request["input"])
        validate_schema(_TEXT, request["input"]["value"])
    except ApiError:
        raise ApiError("invalid_command", _MESSAGE) from None
    return _copy({"value": {"kind": "json", "value":
        decode_ini(request["input"]["value"]["value"])}})
