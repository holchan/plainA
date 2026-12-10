"""Bounded literal record filtering through the ordinary pure leaf ABI."""

import math

from plaina.api import ApiError, detached
from plaina.serialization import Limits, SerializationError, decode_json, encode_json

__all__ = ["filter_values", "filter_definition", "execute_filter"]

_LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=16384)
_MESSAGE = "Literal JSON filter rejected the request"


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


def filter_values(values, path, equals):
    """Select complete records by a literal path and a strictly typed scalar.

    Validate and detach the whole combined request before traversing any row.
    Missing paths reject the whole request; containers at the path never match.
    Floating zero equality includes the sign. Inputs and results share no data.
    """
    if type(values) is not list or type(path) is not list:
        raise ApiError("invalid_command", _MESSAGE)
    if len(values) > 1024 or len(path) > 32:
        raise ApiError("size_limit", _MESSAGE)
    if any(type(part) is not str and (type(part) is not int or part < 0) for part in path):
        raise ApiError("invalid_command", _MESSAGE)
    if equals is not None and type(equals) not in (bool, str, int, float):
        raise ApiError("invalid_command", _MESSAGE)
    request = _copy({"values": values, "path": path, "equals": equals})
    equals = request["equals"]
    result = []
    for record in request["values"]:
        selected = record
        for part in request["path"]:
            if type(part) is str:
                if type(selected) is not dict or part not in selected:
                    raise ApiError("invalid_selection", _MESSAGE)
            elif type(selected) is not list or part >= len(selected):
                raise ApiError("invalid_selection", _MESSAGE)
            selected = selected[part]
        if type(selected) is not type(equals) or selected != equals:
            continue
        if type(equals) is float and equals == 0:
            if math.copysign(1, selected) != math.copysign(1, equals):
                continue
        result.append(record)
    return _copy(result)


def filter_definition(code):
    """Declare a stateless pure filter; publication and capture belong to Runtime."""
    code = detached(code)
    code["entrypoint"] = "execute_filter"
    schema = {"type": "object", "required": ["kind", "value"],
              "additionalProperties": False,
              "properties": {"kind": {"const": "json"}, "value": {}}}
    return detached({
        "ports": [
            {"id": name, "direction": "in", "type": schema,
             "cardinality": "one", "mode": "value"}
            for name in ("input", "path", "equals")
        ] + [
            {"id": "run", "direction": "in", "type": {"type": "null"},
             "cardinality": "one", "mode": "action"},
            {"id": "value", "direction": "out", "type": schema,
             "cardinality": "one", "mode": "value"},
        ],
        "defaults": {},
        "state": {"schema": {"type": "object", "additionalProperties": False}, "initial": {}},
        "execution": {"behavior": "pure", "effects": []},
        "implementation": {"kind": "python", "code": code},
    })


def execute_filter(context, inputs):
    """Consume Runtime Observations and return one tagged JSON array."""
    return {"value": {"kind": "json", "value": filter_values(
        inputs["input"]["value"]["value"], inputs["path"]["value"]["value"],
        inputs["equals"]["value"]["value"])}}
