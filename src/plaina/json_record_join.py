"""Bounded exact-key inner and left joins for supplied JSON records."""

import math

from plaina.api import ApiError, detached
from plaina.serialization import Limits, SerializationError, decode_json, encode_json

__all__ = ["join_records", "left_join_records", "join_definition", "execute_join",
           "execute_left_join"]

_LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=16384)
_MESSAGE = "JSON record join rejected the request"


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
    return _join_records(left, right, left_key, right_key, keep_unmatched=False)


def left_join_records(left, right, left_key, right_key):
    """Return complete ordered pairs, retaining unmatched left rows with null right."""
    return _join_records(left, right, left_key, right_key, keep_unmatched=True)


def _join_records(left, right, left_key, right_key, *, keep_unmatched):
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
    for record in request["left"]:
        matches = index.get(_scalar_key(record[left_key]), ())
        if not matches and keep_unmatched:
            matches = (None,)
        for match in matches:
            if len(result) == 1024:
                raise ApiError("size_limit", _MESSAGE)
            result.append({"left": record, "right": match})
    # The actual tagged port envelope counts toward byte, depth and value limits.
    # Round-tripping also breaks aliases between duplicate pairs and both sides.
    return _copy({"kind": "json", "value": result})["value"]


def join_definition(code, operation="inner"):
    """Declare a stateless pure leaf without publishing or evaluating anything."""
    if type(operation) is not str or operation not in ("inner", "left"):
        raise ApiError("invalid_command", _MESSAGE)
    code = detached(code)
    code["entrypoint"] = "execute_join" if operation == "inner" else "execute_left_join"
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
    return {"value": {"kind": "json", "value": join_records(
        inputs["left"]["value"]["value"], inputs["right"]["value"]["value"],
        inputs["left_key"]["value"]["value"], inputs["right_key"]["value"]["value"])}}


def execute_left_join(context, inputs):
    """Consume ordinary Runtime Observations and retain unmatched left records."""
    return {"value": {"kind": "json", "value": left_join_records(
        inputs["left"]["value"]["value"], inputs["right"]["value"]["value"],
        inputs["left_key"]["value"]["value"], inputs["right_key"]["value"]["value"])}}
