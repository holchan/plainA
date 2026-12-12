"""Bounded literal text replacement through the ordinary pure leaf ABI."""

from plaina.api import ApiError, detached, validate_record
from plaina.serialization import Limits, SerializationError, encode_json, encode_text

__all__ = ["replace_text", "replacement_definition", "execute_replace",
           "replace_counted", "counted_replacement_definition", "execute_replace_counted"]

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


def _validate_count(count):
    if type(count) is not int or count < 0:
        raise ApiError("invalid_command", "Counted replacement requires a nonnegative built-in integer")
    if count > 1024:
        raise ApiError("size_limit", "Counted replacement exceeds the replacement limit")


def replace_counted(value, old, new, count):
    """Replace at most ``count`` original nonoverlapping literals, left to right.

    Validate all text and the complete request even for zero changes. Preflight
    both UTF-8 and escaped tagged-result sizes before allocating expanded text.
    """
    if any(type(item) is not str for item in (value, old, new)) or old == "":
        raise ApiError("invalid_command", "Counted replacement requires text and a nonempty needle")
    _validate_count(count)
    sizes = [len(_serialize(encode_text, item)) for item in (value, old, new)]
    _serialize(encode_json, {"input": value, "old": old, "new": new, "count": count})
    # Stop after the requested original matches: later matches do not consume
    # replacement capacity, and inserted text never participates in this scan.
    actual, start = 0, 0
    for _ in range(count):
        found = value.find(old, start)
        if found < 0:
            break
        actual += 1
        start = found + len(old)
    output_size = sizes[0] + actual * (sizes[2] - sizes[1])
    escaped = [len(_serialize(encode_json, item)) - 2 for item in (value, old, new)]
    tagged_size = len(_serialize(encode_json, {"kind": "text", "value": ""}))
    tagged_size += escaped[0] + actual * (escaped[2] - escaped[1])
    if output_size > _LIMITS.max_bytes or tagged_size > _LIMITS.max_bytes:
        raise ApiError("size_limit", "Counted replacement exceeds the output limit")
    return value.replace(old, new, actual)


def counted_replacement_definition(code):
    """Declare counted replacement with the existing Text-range count schema."""
    body = replacement_definition(code)
    body["implementation"]["code"]["entrypoint"] = "execute_replace_counted"
    body["ports"].insert(3, {
        "id": "count", "direction": "in", "mode": "value", "cardinality": "one",
        "type": {"type": "object", "required": ["kind", "value"],
                 "additionalProperties": False,
                 "properties": {"kind": {"const": "json"},
                                "value": {"type": "integer", "minimum": 0, "maximum": 65536}}}})
    return body


def execute_replace_counted(context, inputs):
    """Consume complete public Observations without changing their provenance."""
    keys = ("input", "old", "new", "count")
    if type(inputs) is not dict or set(inputs) != set(keys):
        raise ApiError("invalid_command", "Counted replacement requires four input observations")
    values = []
    for key in keys:
        observation = inputs[key]
        tagged = observation.get("value") if type(observation) is dict else None
        if (type(tagged) is not dict
                or tagged.get("kind") != ("json" if key == "count" else "text")):
            raise ApiError("invalid_command", "Counted replacement requires tagged text and integer inputs")
        # Bound integer conversion before the public record codec serializes it.
        if key == "count":
            _validate_count(tagged.get("value"))
        validate_record("Observation", observation)
        values.append(tagged["value"])
    return {"value": {"kind": "text", "value": replace_counted(*values)}}
