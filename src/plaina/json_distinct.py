"""Bounded stable de-duplication of JSON arrays through the pure leaf ABI."""

from math import copysign

from plaina.api import ApiError, detached
from plaina.serialization import Limits, SerializationError, decode_json, encode_json

__all__ = ["distinct_values", "distinct_definition", "execute_distinct"]


_LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=16384)
_MAX_ITEMS = 1024
_MESSAGE = "Stable distinct JSON values rejected the request"


def _copy(value):
    """Validate a complete JSON value and return a detached copy.

    The transformation deliberately serializes the complete input before doing
    any selection.  This makes an invalid member after a duplicate just as
    observable as an invalid first member, and also breaks all caller aliases.
    """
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


def _same(left, right):
    """Compare detached JSON values with strict structural semantics."""
    if type(left) is not type(right):
        return False
    if type(left) is dict:
        return (left.keys() == right.keys()
                and all(_same(left[key], right[key]) for key in left))
    if type(left) is list:
        return len(left) == len(right) and all(_same(a, b) for a, b in zip(left, right))
    if type(left) is float and left == 0.0:
        return (right == 0.0
                and copysign(1.0, left) == copysign(1.0, right))
    return left == right


def distinct_values(values):
    """Return the first occurrence of every distinct member of ``values``.

    ``values`` must be a built-in JSON list of at most 1024 members.  The
    complete input and output use the leaf's 64 KiB, 16-level and 16384-value
    budgets.  Objects compare without regard to key insertion order; arrays
    retain order, and all scalar types (including signed zero) remain distinct.
    """
    if type(values) is not list:
        raise ApiError("invalid_command", _MESSAGE)
    if len(values) > _MAX_ITEMS:
        raise ApiError("size_limit", _MESSAGE)
    source = _copy(values)
    result = []
    for value in source:
        if not any(_same(value, prior) for prior in result):
            result.append(value)
    # Validate and detach the whole result before returning, even though its
    # members came from an already validated source tree.
    return _copy(result)


def distinct_definition(code):
    """Declare a stateless pure stable-distinct JSON leaf."""
    code = detached(code)
    code["entrypoint"] = "execute_distinct"
    schema = {"type": "object", "required": ["kind", "value"],
              "additionalProperties": False,
              "properties": {"kind": {"const": "json"}, "value": {}}}
    return detached({
        "ports": [
            {"id": "input", "direction": "in", "type": schema,
             "cardinality": "one", "mode": "value"},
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


def execute_distinct(context, inputs):
    """Consume one ordinary JSON Observation and return its distinct array."""
    return {"value": {"kind": "json", "value": distinct_values(
        inputs["input"]["value"]["value"]
    )}}
