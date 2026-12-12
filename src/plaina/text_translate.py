"""Bounded simultaneous Unicode scalar substitution for supplied Text."""

from plaina.api import ApiError, detached, validate_record
from plaina.serialization import Limits, SerializationError, encode_json, encode_text

__all__ = ["translate_text", "translation_definition", "execute_translate"]

_LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=16384)
_INVALID = "Text translation requires Text and a scalar-to-text object"


def _serialize(function, value):
    try:
        return function(value, limits=_LIMITS)
    except SerializationError as error:
        if error.code in {"invalid_unicode", "invalid_utf8"}:
            code = "invalid_utf8"
        elif error.code in {"byte_limit", "depth_limit", "value_limit", "number_limit"}:
            code = "size_limit"
        else:
            code = "invalid_command"
        raise ApiError(code, "Text translation rejected: " + code) from None


def translate_text(text, mapping):
    """Substitute each original scalar once; never rescan inserted text.

    The complete tagged request and tagged result each have a 65536-byte
    budget. Validate every mapping member, including unused ones, before
    preflighting raw and escaped expansion and constructing the result.
    """
    _serialize(encode_json, {"input": {"kind": "text", "value": text},
                             "mapping": {"kind": "json", "value": mapping}})
    if type(text) is not str or type(mapping) is not dict:
        raise ApiError("invalid_command", _INVALID)
    if len(mapping) > 256:
        raise ApiError("size_limit", "Text translation exceeds the mapping member limit")
    for key, value in mapping.items():
        if len(key) != 1 or type(value) is not str:
            raise ApiError("invalid_command", _INVALID)

    # JSON string escaping is additive over scalars. Cache only the bounded
    # mapping's sizes; unknown scalars need no potentially large cache.
    sizes = {key: (len(_serialize(encode_text, value)),
                   len(_serialize(encode_json, value)) - 2)
             for key, value in mapping.items()}
    raw_size = 0
    tagged_size = len(_serialize(encode_json, {"kind": "text", "value": ""}))
    for scalar in text:
        if scalar in sizes:
            raw, escaped = sizes[scalar]
        else:
            raw = len(scalar.encode("utf-8"))
            escaped = len(_serialize(encode_json, scalar)) - 2
        raw_size += raw
        tagged_size += escaped
        if raw_size > _LIMITS.max_bytes or tagged_size > _LIMITS.max_bytes:
            raise ApiError("size_limit", "Text translation exceeds the output limit")
    result = "".join(mapping.get(scalar, scalar) for scalar in text)
    _serialize(encode_json, {"kind": "text", "value": result})
    return result


def translation_definition(code):
    """Declare a detached ordinary pure leaf; publication verifies Code pins."""
    _serialize(encode_json, code)
    code = detached(code)
    validate_record("Code", code, "invalid_declaration")
    code["entrypoint"] = "execute_translate"
    text = {"type": "object", "required": ["kind", "value"],
            "additionalProperties": False,
            "properties": {"kind": {"const": "text"}, "value": {"type": "string"}}}
    json = {"type": "object", "required": ["kind", "value"],
            "additionalProperties": False,
            "properties": {"kind": {"const": "json"}, "value": {}}}
    return detached({
        "ports": [
            {"id": name, "direction": direction, "mode": "value",
             "cardinality": "one", "type": schema}
            for name, direction, schema in (("input", "in", text),
                ("mapping", "in", json), ("value", "out", text))
        ] + [{"id": "run", "direction": "in", "mode": "action",
              "cardinality": "one", "type": {"type": "null"}}],
        "defaults": {},
        "state": {"schema": {"type": "object", "additionalProperties": False}, "initial": {}},
        "execution": {"behavior": "pure", "effects": []},
        "implementation": {"kind": "python", "code": code}})


def execute_translate(context, inputs):
    """Consume observations; Runtime owns provenance, retention and activation."""
    if type(inputs) is not dict:
        raise ApiError("invalid_command", _INVALID)
    supplied = {}
    for name, observation in inputs.items():
        if (type(observation) is not dict or set(observation) != {"value", "sources"}
                or type(observation["sources"]) is not list):
            raise ApiError("invalid_command", _INVALID)
        supplied[name] = observation["value"]
    # Bound all tagged operands before selecting fields, including later data.
    # Provenance keeps its ordinary public Observation budget, independently.
    _serialize(encode_json, supplied)
    if set(supplied) != {"input", "mapping"}:
        raise ApiError("invalid_command", _INVALID)
    for name, kind in (("input", "text"), ("mapping", "json")):
        validate_record("Observation", inputs[name])
        if supplied[name]["kind"] != kind:
            raise ApiError("invalid_command", _INVALID)
    return {"value": {"kind": "text", "value": translate_text(
        supplied["input"]["value"], supplied["mapping"]["value"])}}
