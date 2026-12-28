"""Bounded positional and named pairing of two JSON arrays."""

from plaina.api import ApiError, detached
from plaina.serialization import Limits, SerializationError, decode_json, encode_json

__all__ = ["zip_values", "zip_definition", "execute_zip",
           "named_pairs", "named_pairs_definition", "execute_named_pairs"]

_LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=16384)
_MESSAGE = "Positional JSON zip rejected the request"


def _copy(value):
    """Validate and detach one complete JSON value under the leaf budget."""
    try:
        return decode_json(encode_json(value, limits=_LIMITS), limits=_LIMITS)
    except SerializationError as error:
        if error.code in {"invalid_utf8", "invalid_unicode"}:
            code = "invalid_utf8"
        elif error.code in {"byte_limit", "depth_limit", "value_limit", "number_limit"}:
            code = "size_limit"
        else:
            code = "invalid_command"
        raise ApiError(code, _MESSAGE) from None


def zip_values(left, right):
    """Pair two complete built-in JSON arrays by index.

    Both operands are validated and detached before their lengths are compared
    or any pair is constructed.  A mismatch is an explicit selection error;
    values are never padded, truncated or expanded as a cartesian product.
    """
    if type(left) is not list or type(right) is not list:
        raise ApiError("invalid_command", _MESSAGE)

    request = _copy({"left": left, "right": right})
    left, right = request["left"], request["right"]
    if len(left) != len(right):
        raise ApiError("invalid_selection", _MESSAGE)

    # Validate the complete result under the same byte, depth and occurrence
    # budgets before returning it to the runtime.
    return _copy([[left[index], right[index]] for index in range(len(left))])


def named_pairs(names, values):
    """Pair distinct literal names with values in input order for From Entries."""
    if type(names) is not list or type(values) is not list:
        raise ApiError("invalid_command", "Named pairs require two JSON arrays")
    names, values = _copy([names, values])
    if len(names) != len(values):
        raise ApiError("invalid_selection", "Names and values must have equal lengths")
    if len(names) > 1024:
        raise ApiError("size_limit", "Named pairs support at most 1024 entries")
    if any(type(name) is not str for name in names) or len(set(names)) != len(names):
        raise ApiError("invalid_command", "Names must be distinct strings")
    entries = [{"key": name, "value": value} for name, value in zip(names, values, strict=True)]
    return _copy({"kind": "json", "value": entries})["value"]


def _definition(code, entrypoint, operands):
    code = detached(code)
    code["entrypoint"] = entrypoint
    schema = {"type": "object", "required": ["kind", "value"],
              "additionalProperties": False,
              "properties": {"kind": {"const": "json"}, "value": {}}}
    return detached({
        "ports": [
            {"id": name, "direction": "in", "type": schema,
             "cardinality": "one", "mode": "value"}
            for name in operands
        ] + [
            {"id": "run", "direction": "in", "type": {"type": "null"},
             "cardinality": "one", "mode": "action"},
            {"id": "value", "direction": "out", "type": schema,
             "cardinality": "one", "mode": "value"},
        ],
        "defaults": {},
        "state": {"schema": {"type": "object", "additionalProperties": False},
                  "initial": {}},
        "execution": {"behavior": "pure", "effects": []},
        "implementation": {"kind": "python", "code": code},
    })


def zip_definition(code):
    """Declare the stateless pure positional zip leaf."""
    return _definition(code, "execute_zip", ("left", "right"))


def named_pairs_definition(code):
    """Declare a pure names and values to entry records leaf."""
    return _definition(code, "execute_named_pairs", ("names", "values"))


def execute_zip(context, inputs):
    """Consume Runtime observations and return one tagged JSON array."""
    return {"value": {"kind": "json", "value": zip_values(
        inputs["left"]["value"]["value"], inputs["right"]["value"]["value"]
    )}}


def execute_named_pairs(context, inputs):
    """Consume both Runtime observations without resolving reference-shaped values."""
    return {"value": {"kind": "json", "value": named_pairs(
        inputs["names"]["value"]["value"], inputs["values"]["value"]["value"]
    )}}
