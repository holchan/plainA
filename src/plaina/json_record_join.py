"""Bounded exact-key inner, left and full joins for supplied JSON records."""

import math

from plaina.api import ApiError, detached
from plaina.serialization import Limits, SerializationError, decode_json, encode_json

__all__ = ["join_records", "left_join_records", "full_join_records", "join_definition",
           "execute_join", "execute_left_join", "execute_full_join"]

_LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=16384)
_MESSAGE = "JSON record join rejected the request"
_ENTRYPOINTS = {"inner": "execute_join", "left": "execute_left_join", "full": "execute_full_join"}


def _copy(value):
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


def _scalar_key(value):
    # Type tags prevent Python's bool/int/float equality from conflating keys.
    # The extra sign distinguishes IEEE floating zeros without converting ints.
    sign = math.copysign(1, value) if type(value) is float and value == 0 else None
    return type(value), value, sign


def join_records(left, right, left_key, right_key):
    """Return detached complete pairs in left-then-right input order.

    Keys are literal top-level fields. Every supplied row is validated, including
    unmatched rows and the nonempty operand when its peer is empty.
    """
    return _join_records(left, right, left_key, right_key, operation="inner")


def left_join_records(left, right, left_key, right_key):
    """Return complete ordered pairs, retaining unmatched left rows with null right."""
    return _join_records(left, right, left_key, right_key, operation="left")


def full_join_records(left, right, left_key, right_key):
    """Return left-join pairs followed by unmatched right rows in input order."""
    return _join_records(left, right, left_key, right_key, operation="full")


def _join_records(left, right, left_key, right_key, *, operation):
    if (type(left) is not list or type(right) is not list
            or type(left_key) is not str or type(right_key) is not str):
        raise ApiError("invalid_command", _MESSAGE)
    if len(left) > 1024 or len(right) > 1024:
        raise ApiError("size_limit", _MESSAGE)
    request = _copy({"left": left, "right": right,
                     "left_key": left_key, "right_key": right_key})
    for name, key in (("left", left_key), ("right", right_key)):
        for record in request[name]:
            if type(record) is not dict:
                raise ApiError("invalid_command", _MESSAGE)
            if key not in record or (record[key] is not None
                                     and type(record[key]) not in (bool, str, int, float)):
                raise ApiError("invalid_selection", _MESSAGE)

    index = {}
    for record in request["right"]:
        index.setdefault(_scalar_key(record[right_key]), []).append(record)
    result = []

    def append_pair(left_row, right_row):
        if len(result) == 1024:
            raise ApiError("size_limit", _MESSAGE)
        result.append({"left": left_row, "right": right_row})

    matched = set()
    for record in request["left"]:
        key = _scalar_key(record[left_key])
        matches = index.get(key, ())
        if matches and operation == "full":
            matched.add(key)
        if not matches and operation != "inner":
            append_pair(record, None)
        for match in matches:
            append_pair(record, match)
    if operation == "full":
        for record in request["right"]:
            if _scalar_key(record[right_key]) not in matched:
                append_pair(None, record)
    # The actual tagged port envelope counts toward byte, depth and value limits.
    # Round-tripping also breaks aliases between duplicate pairs and both sides.
    return _copy({"kind": "json", "value": result})["value"]


def join_definition(code, operation="inner"):
    """Declare a stateless pure leaf without publishing or evaluating anything."""
    if type(operation) is not str or operation not in _ENTRYPOINTS:
        raise ApiError("invalid_command", _MESSAGE)
    code = detached(code)
    code["entrypoint"] = _ENTRYPOINTS[operation]
    json_schema = {"type": "object", "required": ["kind", "value"],
                   "additionalProperties": False,
                   "properties": {"kind": {"const": "json"}, "value": {}}}
    text_schema = {"type": "object", "required": ["kind", "value"],
                   "additionalProperties": False,
                   "properties": {"kind": {"const": "text"}, "value": {"type": "string"}}}
    return detached({
        "ports": [
            {"id": name, "direction": "in", "mode": "value", "type": schema,
             "cardinality": "one"}
            for name, schema in (("left", json_schema), ("right", json_schema),
                                 ("left_key", text_schema), ("right_key", text_schema))
        ] + [
            {"id": "run", "direction": "in", "mode": "action",
             "type": {"type": "null"}, "cardinality": "one"},
            {"id": "value", "direction": "out", "mode": "value",
             "type": json_schema, "cardinality": "one"},
        ],
        "defaults": {},
        "state": {"schema": {"type": "object", "additionalProperties": False}, "initial": {}},
        "execution": {"behavior": "pure", "effects": []},
        "implementation": {"kind": "python", "code": code},
    })


def execute_join(context, inputs):
    """Consume ordinary Runtime Observations and emit tagged JSON."""
    return _execute(inputs, join_records)


def execute_left_join(context, inputs):
    """Consume ordinary Runtime Observations and retain unmatched left records."""
    return _execute(inputs, left_join_records)


def execute_full_join(context, inputs):
    """Retain missing and unexpected records without changing either operand."""
    return _execute(inputs, full_join_records)


def _execute(inputs, join):
    return {"value": {"kind": "json", "value": join(
        inputs["left"]["value"]["value"], inputs["right"]["value"]["value"],
        inputs["left_key"]["value"]["value"], inputs["right_key"]["value"]["value"])}}
