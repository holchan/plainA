"""Bounded readable formatting of one complete strict JSON value as Text."""

import json

from plaina.api import ApiError, detached, validate_record
from plaina.serialization import Limits, SerializationError, decode_json, encode_json

__all__ = ["pretty_json", "pretty_definition", "execute_pretty"]

_LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=16384)


def _refuse(code):
    raise ApiError(code, "JSON pretty rejected: " + code) from None


def _encode(value):
    try:
        return encode_json(value, limits=_LIMITS)
    except SerializationError as error:
        if error.code in {"byte_limit", "depth_limit", "value_limit", "number_limit"}:
            _refuse("size_limit")
        if error.code in {"invalid_unicode", "invalid_utf8"}:
            _refuse("invalid_utf8")
        _refuse("invalid_command")


def _detach(value):
    return decode_json(_encode(value), limits=_LIMITS)


def pretty_json(value, indent):
    """Format one supplied value with a built-in integer indent of 1..8.

    Validate/detach the combined request before formatting. Both that request
    and the complete tagged Text result must fit the public strict JSON limits.
    Preserve supplied object/array order, scalar types and literal Unicode.
    """
    request = _detach({"input": value, "indent": indent})
    if type(request["indent"]) is not int or not 1 <= request["indent"] <= 8:
        _refuse("invalid_command")
    encoder = json.JSONEncoder(ensure_ascii=False, allow_nan=False,
                               indent=request["indent"], separators=(",", ": "))
    output = bytearray()
    tagged_bytes = len(_encode({"kind": "text", "value": ""}))
    for chunk in encoder.iterencode(request["input"]):
        # JSON string quoting is additive across chunks. Count the escaped
        # report inside its Text envelope, including indentation LF escapes,
        # before accumulating any more bytes. Input validation bounds each
        # individual scalar chunk as well as the complete compact request.
        tagged_bytes += len(_encode(chunk)) - 2
        if tagged_bytes > _LIMITS.max_bytes:
            _refuse("size_limit")
        output.extend(chunk.encode("utf-8"))
    result = _detach({"kind": "text", "value": output.decode("utf-8")})
    validate_record("Value", result, "invalid_command")
    return result["value"]


def pretty_definition(code):
    """Declare a pure ordinary leaf; Runtime owns publication and occurrences."""
    code = _detach(code)
    validate_record("Code", code, "invalid_declaration")
    code["entrypoint"] = "execute_pretty"

    def tagged(kind, schema):
        return {"type": "object", "required": ["kind", "value"],
                "additionalProperties": False,
                "properties": {"kind": {"const": kind}, "value": schema}}

    return detached({
        "ports": [
            {"id": name, "direction": "in", "mode": "value", "cardinality": "one",
             "type": tagged("json", {})} for name in ("input", "indent")
        ] + [
            {"id": "run", "direction": "in", "mode": "action", "cardinality": "one",
             "type": {"type": "null"}},
            {"id": "value", "direction": "out", "mode": "value", "cardinality": "one",
             "type": tagged("text", {"type": "string"})}],
        "defaults": {},
        "state": {"schema": {"type": "object", "additionalProperties": False}, "initial": {}},
        "execution": {"behavior": "pure", "effects": []},
        "implementation": {"kind": "python", "code": code}})


def execute_pretty(context, inputs):
    """Consume complete Observations without resolving or publishing anything."""
    inputs = _detach(inputs)
    if type(inputs) is not dict or set(inputs) != {"input", "indent"}:
        _refuse("invalid_command")
    for observation in inputs.values():
        validate_record("Observation", observation, "invalid_command")
        if observation["value"]["kind"] != "json":
            _refuse("invalid_command")
    return {"value": {"kind": "text", "value": pretty_json(
        inputs["input"]["value"]["value"], inputs["indent"]["value"]["value"])}}
