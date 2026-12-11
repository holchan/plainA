"""Bounded literal JSON path presence through the ordinary pure leaf ABI."""

from plaina.api import ApiError, detached
from plaina.serialization import Limits, SerializationError, decode_json, encode_json

__all__ = ["path_exists", "existence_definition", "execute_exists"]

_LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=16384)
_MESSAGE = "Literal JSON existence check rejected the request"


def path_exists(value, path):
    """Validate the complete request, then return whether its literal path exists.

    Strings address exact object keys; nonnegative integers address array indices.
    Presence includes null, false and empty containers. No references are read.
    """
    if type(path) is not list:
        raise ApiError("invalid_command", _MESSAGE)
    if len(path) > 32:
        raise ApiError("size_limit", _MESSAGE)
    if any(type(part) is not str and (type(part) is not int or part < 0) for part in path):
        raise ApiError("invalid_command", _MESSAGE)
    try:
        request = decode_json(encode_json({"value": value, "path": path}, limits=_LIMITS),
                              limits=_LIMITS)
    except SerializationError as error:
        if error.code in {"invalid_utf8", "invalid_unicode"}:
            code = "invalid_utf8"
        elif error.code in {"byte_limit", "depth_limit", "value_limit", "number_limit"}:
            code = "size_limit"
        else:
            code = "invalid_command"
        raise ApiError(code, _MESSAGE) from None
    selected = request["value"]
    for part in request["path"]:
        if type(part) is str:
            if type(selected) is not dict or part not in selected:
                return False
        elif type(selected) is not list or part >= len(selected):
            return False
        selected = selected[part]
    return True


def existence_definition(code):
    """Declare a stateless pure predicate using caller-supplied retained code."""
    code = detached(code)
    code["entrypoint"] = "execute_exists"
    schema = {"type": "object", "required": ["kind", "value"],
              "additionalProperties": False,
              "properties": {"kind": {"const": "json"}, "value": {}}}
    return detached({
        "ports": [
            {"id": name, "direction": "in", "type": schema,
             "cardinality": "one", "mode": "value"}
            for name in ("input", "path")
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


def execute_exists(context, inputs):
    """Consume Runtime Observations and return one tagged JSON boolean."""
    return {"value": {"kind": "json", "value": path_exists(
        inputs["input"]["value"]["value"], inputs["path"]["value"]["value"])}}
