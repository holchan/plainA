"""Bounded literal escaping for HTML report text, without rendering HTML."""

from plaina.api import ApiError, detached, validate_record
from plaina.serialization import Limits, SerializationError, decode_json, encode_json

__all__ = ["escape_html_text", "html_escape_definition", "execute_escape"]

_LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=16384)
_ESCAPES = {"&": "&amp;", "<": "&lt;", ">": "&gt;",
            '"': "&quot;", "'": "&#x27;"}


def _detach(value):
    """Validate the whole boundary, including data the transform never reads."""
    try:
        return decode_json(encode_json(value, limits=_LIMITS), limits=_LIMITS)
    except SerializationError as error:
        if error.code in {"invalid_unicode", "invalid_utf8"}:
            code = "invalid_utf8"
        elif error.code in {"byte_limit", "depth_limit", "value_limit", "number_limit"}:
            code = "size_limit"
        else:
            code = "invalid_command"
        raise ApiError(code, "HTML text escape rejected: " + code) from None


def escape_html_text(text: str) -> str:
    """Escape five literal characters once; preserve all other Unicode scalars.

    The combined helper request is ``{"input": text}``. The result budget
    includes the complete ``{"kind": "text", "value": result}`` tag.
    Existing entities are literal input; replacement text is never rescanned.
    """
    request = _detach({"input": text})
    if type(request["input"]) is not str:
        raise ApiError("invalid_command", "HTML text escape requires Text")
    text = request["input"]
    result = "".join(_ESCAPES.get(character, character) for character in text)
    _detach({"kind": "text", "value": result})
    return result


def html_escape_definition(code: dict) -> dict:
    """Return a detached ordinary pure leaf; publication verifies its Code pin."""
    code = _detach(code)
    validate_record("Code", code, "invalid_declaration")
    code["entrypoint"] = "execute_escape"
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


def execute_escape(context, inputs):
    """Consume a detached observation; Runtime owns provenance and retention."""
    inputs = _detach(inputs)
    if type(inputs) is not dict or set(inputs) != {"input"}:
        raise ApiError("invalid_command", "HTML text escape requires one input")
    observation = inputs["input"]
    validate_record("Observation", observation, "invalid_command")
    if observation["value"]["kind"] != "text":
        raise ApiError("invalid_command", "HTML text escape requires tagged Text")
    return {"value": {"kind": "text", "value": escape_html_text(observation["value"]["value"])}}
