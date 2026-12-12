"""Compose a bounded native child path without accessing the filesystem."""

import os

from plaina.api import ApiError, detached, validate_record
from plaina.serialization import Limits, SerializationError, encode_json

__all__ = ["join_child_path", "path_join_definition", "execute_join"]

_LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=16384)
_MESSAGE = "Child path request rejected"


def _refuse(code):
    raise ApiError(code, _MESSAGE)


def _validate_codec(value):
    try:
        encode_json(value, limits=_LIMITS)
    except SerializationError as error:
        if error.code in ("invalid_unicode", "invalid_utf8"):
            code = "invalid_utf8"
        elif error.code in ("byte_limit", "depth_limit", "value_limit", "number_limit"):
            code = "size_limit"
        else:
            code = "invalid_command"
        raise ApiError(code, _MESSAGE) from None


def _text_bounds(value, max_chars, max_bytes):
    if len(value) > max_chars:
        _refuse("size_limit")
    try:
        size = len(value.encode("utf-8", "strict"))
    except UnicodeEncodeError:
        raise ApiError("invalid_utf8", _MESSAGE) from None
    if size > max_bytes:
        _refuse("size_limit")


def join_child_path(base, components):
    """Normalize an explicit absolute base and append literal child basenames.

    This is a lexical operation, with no expansion, existence or realpath check.
    Callers must not mutate the supplied built-in list during validation.
    """
    if type(base) is not str or type(components) is not list:
        _refuse("invalid_command")
    if len(components) > 256:
        _refuse("size_limit")
    _text_bounds(base, 4096, 16384)
    if not base or "\x00" in base or not os.path.isabs(base):
        _refuse("invalid_selection")
    for component in components:
        if type(component) is not str:
            _refuse("invalid_command")
        _text_bounds(component, 255, 1020)
        if (not component or component in (".", "..")
                or any(char in component for char in ("\x00", "/", "\\", ":"))):
            _refuse("invalid_selection")

    # Apply the codec to the whole tagged request, including every later name.
    _validate_codec({"base": {"kind": "text", "value": base},
                     "components": {"kind": "json", "value": components}})
    result = os.path.join(os.path.normpath(base), *components)
    _text_bounds(result, 4096, 16384)
    _validate_codec({"kind": "text", "value": result})
    return result


def _tagged(kind, payload):
    return {"type": "object", "required": ["kind", "value"],
            "additionalProperties": False,
            "properties": {"kind": {"const": kind}, "value": payload}}


def path_join_definition(code):
    """Declare an ordinary pure leaf backed by retained ``execute_join`` code."""
    code = detached(code)
    validate_record("Code", code, "invalid_declaration")
    code["entrypoint"] = "execute_join"
    text = _tagged("text", {"type": "string"})
    return detached({
        "ports": [
            {"id": "base", "direction": "in", "mode": "value", "cardinality": "one",
             "type": text},
            {"id": "components", "direction": "in", "mode": "value", "cardinality": "one",
             "type": _tagged("json", {})},
            {"id": "run", "direction": "in", "mode": "action", "cardinality": "one",
             "type": {"type": "null"}},
            {"id": "value", "direction": "out", "mode": "value", "cardinality": "one",
             "type": text}],
        "defaults": {},
        "execution": {"behavior": "pure", "effects": []},
        "state": {"schema": {"type": "object", "additionalProperties": False}, "initial": {}},
        "implementation": {"kind": "python", "code": code}})


def execute_join(context, inputs):
    """Consume Runtime Observations and return one complete tagged Text value."""
    if type(inputs) is not dict or set(inputs) != {"base", "components"}:
        _refuse("invalid_command")
    values = {}
    for key, kind in (("base", "text"), ("components", "json")):
        observation = inputs[key]
        if (type(observation) is not dict or set(observation) != {"value", "sources"}
                or type(observation["sources"]) is not list):
            _refuse("invalid_command")
        tagged = observation["value"]
        if (type(tagged) is not dict or set(tagged) != {"kind", "value"}
                or type(tagged["kind"]) is not str or tagged["kind"] != kind):
            _refuse("invalid_command")
        values[key] = tagged["value"]
    return {"value": {"kind": "text", "value": join_child_path(
        values["base"], values["components"])}}
