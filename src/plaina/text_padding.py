"""Bounded, literal Unicode code-point padding through the ordinary leaf ABI."""

from plaina.api import ApiError, detached
from plaina.serialization import Limits, SerializationError, decode_json, encode_json

__all__ = ["pad_text", "padding_definition", "execute_left", "execute_right"]

_LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=16384)


def _encode(value):
    try:
        return encode_json(value, limits=_LIMITS)
    except SerializationError as error:
        if error.code in {"invalid_unicode", "invalid_utf8"}:
            code = "invalid_utf8"
        elif error.code in {"byte_limit", "depth_limit", "value_limit", "number_limit"}:
            code = "size_limit"
        else:
            code = "invalid_command"
        raise ApiError(code, "Text padding rejected: " + code) from None


def pad_text(text, width, fill, side):
    """Pad to an exact integer width of 0..1024 Unicode code points.

    ``side`` is exactly ``left`` or ``right``; ``fill`` is one Unicode scalar.
    Validate the entire request even when text already meets the target width.
    Longer text is preserved, never truncated or normalized.
    """
    _encode({"input": text, "width": width, "fill": fill, "side": side})
    if (type(text) is not str or type(fill) is not str or len(fill) != 1
            or type(width) is not int or not 0 <= width <= 1024
            or type(side) is not str or side not in {"left", "right"}):
        raise ApiError("invalid_command", "Text padding requires text, width 0..1024, one scalar fill and left/right")
    padding = fill * max(0, width - len(text))
    result = padding + text if side == "left" else text + padding
    _encode({"value": {"kind": "text", "value": result}})
    return result


def _execute(inputs, side):
    # Validate and detach all observations, including unused provenance, before
    # examining fields or transforming any supplied text.
    inputs = decode_json(_encode(inputs), limits=_LIMITS)
    if type(inputs) is not dict or set(inputs) != {"input", "width", "fill"}:
        raise ApiError("invalid_command", "Text padding requires three input observations")
    values = {}
    for key, kind in (("input", "text"), ("width", "json"), ("fill", "text")):
        observation = inputs[key]
        if (type(observation) is not dict or set(observation) != {"value", "sources"}
                or type(observation["sources"]) is not list):
            raise ApiError("invalid_command", "Text padding requires input observations")
        tagged = observation["value"]
        if (type(tagged) is not dict or set(tagged) != {"kind", "value"}
                or tagged["kind"] != kind):
            raise ApiError("invalid_command", "Text padding requires tagged Text and JSON inputs")
        values[key] = tagged["value"]
    return {"value": {"kind": "text", "value": pad_text(
        values["input"], values["width"], values["fill"], side)}}


def execute_left(context, inputs):
    """Prepend fill using resolved observations; Runtime owns retained evidence."""
    return _execute(inputs, "left")


def execute_right(context, inputs):
    """Append fill using resolved observations; Runtime owns retained evidence."""
    return _execute(inputs, "right")


def padding_definition(code, operation):
    """Return a detached pure leaf for exactly ``left`` or ``right`` padding."""
    if type(operation) is not str or operation not in {"left", "right"}:
        raise ApiError("invalid_declaration", "Unknown text padding operation")
    code = detached(code)
    code["entrypoint"] = "execute_" + operation

    def tagged(kind, payload):
        return {"type": "object", "required": ["kind", "value"],
                "additionalProperties": False,
                "properties": {"kind": {"const": kind}, "value": payload}}

    text = tagged("text", {"type": "string"})
    return detached({
        "ports": [
            {"id": key, "direction": "in", "mode": "value", "cardinality": "one",
             "type": schema} for key, schema in (
                 ("input", text), ("width", tagged("json", {})), ("fill", text))
        ] + [
            {"id": "run", "direction": "in", "mode": "action", "cardinality": "one",
             "type": {"type": "null"}},
            {"id": "value", "direction": "out", "mode": "value", "cardinality": "one",
             "type": text}],
        "defaults": {},
        "state": {"schema": {"type": "object", "additionalProperties": False}, "initial": {}},
        "execution": {"behavior": "pure", "effects": []},
        "implementation": {"kind": "python", "code": code}})
