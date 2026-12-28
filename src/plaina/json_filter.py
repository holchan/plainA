"""Bounded literal record filtering through the ordinary pure leaf ABI."""

import math

from plaina.api import ApiError, detached
from plaina.serialization import Limits, SerializationError, decode_json, encode_json

__all__ = ["filter_values", "filter_definition", "execute_filter",
           "filter_any_values", "filter_any_definition", "execute_filter_any"]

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


def _request(values, path, **operand):
    if type(values) is not list or type(path) is not list:
        raise ApiError("invalid_command", _MESSAGE)
    if len(values) > 1024 or len(path) > 32:
        raise ApiError("size_limit", _MESSAGE)
    if any(type(part) is not str and (type(part) is not int or part < 0) for part in path):
        raise ApiError("invalid_command", _MESSAGE)
    choices = operand["choices"] if "choices" in operand else [operand["equals"]]
    if type(choices) is not list:
        raise ApiError("invalid_command", _MESSAGE)
    if len(choices) > 1024:
        raise ApiError("size_limit", _MESSAGE)
    if any(item is not None and type(item) not in (bool, str, int, float) for item in choices):
        raise ApiError("invalid_command", _MESSAGE)
    return _copy({"values": values, "path": path, **operand})


def _scalar_key(value):
    if type(value) is float and value == 0:
        return (float, value, math.copysign(1, value))
    return (type(value), value)


def _matching(request, choices):
    keys = {_scalar_key(choice) for choice in choices}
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
        if type(selected) not in (dict, list) and _scalar_key(selected) in keys:
            result.append(record)
    return result


def filter_values(values, path, equals):
    """Select complete records by a literal path and a strictly typed scalar."""
    request = _request(values, path, equals=equals)
    return _copy(_matching(request, [request["equals"]]))


def filter_any_values(values, path, choices):
    """Match any exact scalar once per row, validating paths even for no choices."""
    request = _request(values, path, choices=choices)
    result = _matching(request, request["choices"])
    return _copy({"kind": "json", "value": result})["value"]


def filter_definition(code):
    """Declare a stateless pure filter; publication and capture belong to Runtime."""
    return _definition(code, "equals", "execute_filter")


def filter_any_definition(code):
    """Declare a pure filter with an editable list of scalar alternatives."""
    return _definition(code, "choices", "execute_filter_any")


def _definition(code, operand, entrypoint):
    code = detached(code)
    code["entrypoint"] = entrypoint
    schema = {"type": "object", "required": ["kind", "value"],
              "additionalProperties": False,
              "properties": {"kind": {"const": "json"}, "value": {}}}
    return detached({
        "ports": [
            {"id": name, "direction": "in", "type": schema,
             "cardinality": "one", "mode": "value"}
            for name in ("input", "path", operand)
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


def execute_filter_any(context, inputs):
    """Consume Runtime Observations and return one tagged JSON array."""
    return {"value": {"kind": "json", "value": filter_any_values(
        inputs["input"]["value"]["value"], inputs["path"]["value"]["value"],
        inputs["choices"]["value"]["value"])}}
