"""Bounded structural frequencies of complete JSON values through the leaf ABI."""

from math import copysign

from plaina.api import ApiError, detached
from plaina.serialization import Limits, SerializationError, decode_json, encode_json

__all__ = ["frequencies", "frequencies_definition", "execute_frequencies"]


_LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=16384)
_MESSAGE = "JSON value frequencies rejected the request"


def _copy(value):
    """Validate and detach the whole tagged JSON value, including its envelope."""
    try:
        tagged = {"kind": "json", "value": value}
        return decode_json(encode_json(tagged, limits=_LIMITS), limits=_LIMITS)["value"]
    except SerializationError as error:
        if error.code in {"invalid_utf8", "invalid_unicode"}:
            code = "invalid_utf8"
        elif error.code in {"byte_limit", "depth_limit", "value_limit", "number_limit"}:
            code = "size_limit"
        else:
            code = "invalid_command"
        raise ApiError(code, _MESSAGE) from None


def _same(left, right):
    """Compare validated trees without merging scalar types or signed zeros."""
    if type(left) is not type(right):
        return False
    if type(left) is dict:
        return (left.keys() == right.keys()
                and all(_same(left[key], right[key]) for key in left))
    if type(left) is list:
        return len(left) == len(right) and all(_same(a, b) for a, b in zip(left, right))
    if type(left) is float and left == 0.0:
        return right == 0.0 and copysign(1.0, left) == copysign(1.0, right)
    return left == right


def frequencies(values):
    """Count at most 1024 complete JSON members in first-occurrence order.

    Objects ignore key insertion order for equality; their first representative
    retains its order. Arrays remain ordered. Whole tagged input and output each
    obey 64 KiB, 16 container levels and 16384 value occurrences. Row expansion
    can exceed the output budget even when the input fits.
    """
    if type(values) is not list:
        raise ApiError("invalid_command", _MESSAGE)
    if len(values) > 1024:
        raise ApiError("size_limit", _MESSAGE)
    source = _copy(values)
    rows = []
    for value in source:
        for row in rows:
            if _same(value, row["value"]):
                row["count"] += 1
                break
        else:
            rows.append({"value": value, "count": 1})
    return _copy(rows)


def frequencies_definition(code):
    """Declare an ordinary stateless pure JSON frequencies leaf."""
    code = detached(code)
    code["entrypoint"] = "execute_frequencies"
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


def execute_frequencies(context, inputs):
    """Consume an ordinary JSON Observation; Runtime owns retained evidence."""
    return {"value": {"kind": "json", "value": frequencies(
        inputs["input"]["value"]["value"]
    )}}
