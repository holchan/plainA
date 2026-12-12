"""Bounded HTML5 character-reference decoding into literal Text."""

import html

from plaina.api import ApiError, detached, validate_record
from plaina.serialization import Limits, SerializationError, decode_json, encode_json

__all__ = ["unescape_html_text", "html_unescape_definition", "execute_unescape"]

_LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=16384)


def _reject(code):
    raise ApiError(code, "HTML text unescape rejected: " + code) from None


def _detach(value):
    """Validate every field before it acquires operational meaning."""
    try:
        return decode_json(encode_json(value, limits=_LIMITS), limits=_LIMITS)
    except SerializationError as error:
        if error.code in {"invalid_unicode", "invalid_utf8"}:
            _reject("invalid_utf8")
        if error.code in {"byte_limit", "depth_limit", "value_limit", "number_limit"}:
            _reject("size_limit")
        _reject("invalid_command")


def unescape_html_text(text: str) -> str:
    """Decode once with standard-library html.unescape HTML5 semantics.

    Semicolonless references are accepted where the library accepts them.
    No markup parsing, rendering, trimming or normalization occurs. The helper
    request is {"input": text}; the result budget includes its complete Text tag.
    """
    request = _detach({"input": text})
    if type(request["input"]) is not str:
        _reject("invalid_command")
    try:
        result = html.unescape(request["input"])
    except ValueError:
        # CPython's decimal integer conversion guard also bounds numeric refs.
        _reject("size_limit")
    return _detach({"kind": "text", "value": result})["value"]


def html_unescape_definition(code: dict) -> dict:
    """Declare a detached ordinary pure leaf with retained Code."""
    code = _detach(code)
    validate_record("Code", code, "invalid_declaration")
    code["entrypoint"] = "execute_unescape"
    text = {"type": "object", "required": ["kind", "value"],
            "additionalProperties": False,
            "properties": {"kind": {"const": "text"}, "value": {"type": "string"}}}
    return detached({
        "ports": [
            {"id": "input", "direction": "in", "mode": "value",
             "cardinality": "one", "type": text},
            {"id": "run", "direction": "in", "mode": "action",
             "cardinality": "one", "type": {"type": "null"}},
            {"id": "value", "direction": "out", "mode": "value",
             "cardinality": "one", "type": text}],
        "defaults": {},
        "state": {"schema": {"type": "object", "additionalProperties": False}, "initial": {}},
        "execution": {"behavior": "pure", "effects": []},
        "implementation": {"kind": "python", "code": code}})


def execute_unescape(context, inputs):
    """Consume detached Observations; Runtime owns provenance and retention."""
    inputs = _detach(inputs)
    if type(inputs) is not dict or set(inputs) != {"input"}:
        _reject("invalid_command")
    observation = inputs["input"]
    try:
        validate_record("Observation", observation, "invalid_command")
    except ApiError:
        _reject("invalid_command")
    if observation["value"]["kind"] != "text":
        _reject("invalid_command")
    return {"value": {"kind": "text", "value": unescape_html_text(observation["value"]["value"])}}
