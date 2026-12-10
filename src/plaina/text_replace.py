"""Bounded literal text replacement through the ordinary pure leaf ABI."""

from plaina.api import ApiError, detached
from plaina.serialization import Limits, SerializationError, encode_json, encode_text

__all__ = ["replace_text", "replacement_definition", "execute_replace"]

_LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=16384)


def _serialize(function, value):
    try:
        return function(value, limits=_LIMITS)
    except SerializationError as error:
        if error.code in ("invalid_unicode", "invalid_utf8"):
            code = "invalid_utf8"
        elif error.code in ("byte_limit", "depth_limit", "value_limit", "number_limit"):
            code = "size_limit"
        else:
            code = "invalid_command"
        raise ApiError(code, "Literal text replacement rejected: " + code) from None


def replace_text(value, old, new):
    """Replace every nonoverlapping literal once, preserving exact Unicode text.

    The combined request is the compact strict-JSON object with string fields
    ``input``, ``old`` and ``new``. The result budget includes its text tag.
    Count and both output sizes are checked before constructing the result.
    """
    if any(type(item) is not str for item in (value, old, new)) or old == "":
        raise ApiError("invalid_command", "Literal replacement requires text and a nonempty needle")
    sizes = [len(_serialize(encode_text, item)) for item in (value, old, new)]
    _serialize(encode_json, {"input": value, "old": old, "new": new})
    count = value.count(old)
    if count > 1024:
        raise ApiError("size_limit", "Literal replacement exceeds the replacement limit")
    output_size = sizes[0] + count * (sizes[2] - sizes[1])
    # JSON escaping is additive over Unicode scalars, including control characters.
    # Account for it before allocating expanded text, even when UTF-8 would fit.
    escaped = [len(_serialize(encode_json, item)) - 2 for item in (value, old, new)]
    tagged_size = len(_serialize(encode_json, {"kind": "text", "value": ""}))
    tagged_size += escaped[0] + count * (escaped[2] - escaped[1])
    if output_size > _LIMITS.max_bytes or tagged_size > _LIMITS.max_bytes:
        raise ApiError("size_limit", "Literal replacement exceeds the output limit")
    result = value.replace(old, new)
    _serialize(encode_json, {"kind": "text", "value": result})
    return result


def replacement_definition(code):
    """Declare a pure retained leaf; publication verifies the detached Code pin."""
    code = detached(code)
    code["entrypoint"] = "execute_replace"
    text_type = {"type": "object", "required": ["kind", "value"],
                 "additionalProperties": False,
                 "properties": {"kind": {"const": "text"}, "value": {"type": "string"}}}
    return detached({
        "ports": [
            {"id": key, "direction": "in", "mode": "value", "cardinality": "one",
             "type": text_type} for key in ("input", "old", "new")
        ] + [
            {"id": "run", "direction": "in", "mode": "action", "cardinality": "one",
             "type": {"type": "null"}},
            {"id": "value", "direction": "out", "mode": "value", "cardinality": "one",
             "type": text_type}],
        "defaults": {},
        "state": {"schema": {"type": "object", "additionalProperties": False}, "initial": {}},
        "execution": {"behavior": "pure", "effects": []},
        "implementation": {"kind": "python", "code": code}})


def execute_replace(context, inputs):
    """Consume resolved Observations; Runtime owns their provenance and retention."""
    values = []
    for key in ("input", "old", "new"):
        observation = inputs.get(key) if type(inputs) is dict else None
        tagged = observation.get("value") if type(observation) is dict else None
        if (type(tagged) is not dict or set(tagged) != {"kind", "value"}
                or tagged["kind"] != "text"):
            raise ApiError("invalid_command", "Literal replacement requires tagged text inputs")
        values.append(tagged["value"])
    return {"value": {"kind": "text", "value": replace_text(*values)}}
