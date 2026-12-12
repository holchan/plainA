"""Bounded literal JSON path presence through the ordinary pure leaf ABI."""

from plaina.api import ApiError, detached
from plaina.serialization import Limits, SerializationError, decode_json, encode_json

__all__ = ["path_exists", "existence_definition", "execute_exists",
           "missing_paths", "required_paths_definition", "execute_required_paths"]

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


_REQUIRED_MESSAGE = "Literal JSON required paths report rejected the request"


def _required_copy(value):
    try:
        return decode_json(encode_json(value, limits=_LIMITS), limits=_LIMITS)
    except SerializationError as error:
        if error.code in {"invalid_utf8", "invalid_unicode"}:
            code = "invalid_utf8"
        elif error.code in {"byte_limit", "depth_limit", "value_limit", "number_limit"}:
            code = "size_limit"
        else:
            code = "invalid_command"
        raise ApiError(code, _REQUIRED_MESSAGE) from None


def missing_paths(value, paths):
    """Return absent literal paths in checklist order, preserving duplicates.

    Validate and detach the complete request before traversal. Presence includes
    every JSON value, including null and false. Bound the tagged result as well.
    """
    if type(paths) is not list:
        raise ApiError("invalid_command", _REQUIRED_MESSAGE)
    if len(paths) > 128:
        raise ApiError("size_limit", _REQUIRED_MESSAGE)
    for path in paths:
        if type(path) is not list:
            raise ApiError("invalid_command", _REQUIRED_MESSAGE)
        if len(path) > 32:
            raise ApiError("size_limit", _REQUIRED_MESSAGE)
        for part in path:
            if type(part) is str:
                continue
            if type(part) is not int or part < 0:
                raise ApiError("invalid_command", _REQUIRED_MESSAGE)
            if part.bit_length() > 256:
                raise ApiError("size_limit", _REQUIRED_MESSAGE)
    request = _required_copy({"value": value, "paths": paths})
    missing = []
    for path in request["paths"]:
        selected = request["value"]
        for part in path:
            if type(part) is str:
                if type(selected) is not dict or part not in selected:
                    missing.append(path)
                    break
            elif type(selected) is not list or part >= len(selected):
                missing.append(path)
                break
            selected = selected[part]
    return _required_copy({"kind": "json", "value": missing})["value"]


def required_paths_definition(code):
    """Declare an ordinary pure report with generic inputs and an array output."""
    body = existence_definition(code)
    body["ports"][1]["id"] = "paths"
    body["implementation"]["code"]["entrypoint"] = "execute_required_paths"
    return body


def execute_required_paths(context, inputs):
    """Consume Runtime Observations and return one tagged absent-path array."""
    return {"value": {"kind": "json", "value": missing_paths(
        inputs["input"]["value"]["value"], inputs["paths"]["value"]["value"])}}
