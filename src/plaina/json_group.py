"""Bounded stable scalar grouping through the ordinary pure retained leaf ABI."""

import math

from plaina.api import ApiError, detached
from plaina.serialization import Limits, SerializationError, decode_json, encode_json

__all__ = ["group_values", "group_definition", "execute_group",
           "group_by_paths", "paths_definition", "execute_paths"]

_LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=16384)
_MESSAGE = "Literal JSON grouping rejected the request"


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


def group_values(values, path):
    """Return complete first-seen buckets; refuse any invalid member or selection.

    Validate and detach the combined request before traversal. Scalar identity
    includes the built-in type and, for floating zero, its sign. The complete
    tagged result must fit the same budgets; no partial result escapes.
    """
    if type(values) is not list or type(path) is not list:
        raise ApiError("invalid_command", _MESSAGE)
    if len(values) > 1024:
        raise ApiError("size_limit", _MESSAGE)
    _validate_path(path)
    request = _copy({"values": values, "path": path})
    return _group(request["values"], [request["path"]], scalar=True)


def group_by_paths(values, paths):
    """Group by one to eight distinct literal paths, keeping keys in path order."""
    if type(values) is not list or type(paths) is not list or not paths:
        raise ApiError("invalid_command", _MESSAGE)
    if len(values) > 1024 or len(paths) > 8:
        raise ApiError("size_limit", _MESSAGE)
    for path in paths:
        _validate_path(path)
    request = _copy({"values": values, "paths": paths})
    if len(set(map(tuple, request["paths"]))) != len(request["paths"]):
        raise ApiError("invalid_command", _MESSAGE)
    return _group(request["values"], request["paths"], scalar=False)


def _validate_path(path):
    if type(path) is not list:
        raise ApiError("invalid_command", _MESSAGE)
    if len(path) > 32:
        raise ApiError("size_limit", _MESSAGE)
    for part in path:
        if type(part) is str:
            continue
        if type(part) is not int or part < 0:
            raise ApiError("invalid_command", _MESSAGE)
        if part.bit_length() > 256:
            raise ApiError("size_limit", _MESSAGE)


def _select(selected, path):
    for part in path:
        if type(part) is str:
            if type(selected) is not dict or part not in selected:
                raise ApiError("invalid_selection", _MESSAGE)
        elif type(selected) is not list or part >= len(selected):
            raise ApiError("invalid_selection", _MESSAGE)
        selected = selected[part]
    if type(selected) in (dict, list):
        raise ApiError("invalid_selection", _MESSAGE)
    return selected


def _identity(value):
    sign = math.copysign(1, value) if type(value) is float and value == 0 else None
    return (type(value), value, sign)


def _group(values, paths, *, scalar):
    buckets = []
    positions = {}
    for record in values:
        components = [_select(record, path) for path in paths]
        identity = tuple(map(_identity, components))
        if identity not in positions:
            positions[identity] = len(buckets)
            buckets.append({"key": components[0] if scalar else components, "items": []})
        buckets[positions[identity]]["items"].append(record)
    return _copy({"kind": "json", "value": buckets})["value"]


def group_definition(code):
    """Declare a stateless pure node without registration, reads or evaluation."""
    path_schema = {"type": "object", "required": ["kind", "value"],
                   "additionalProperties": False,
                   "properties": {"kind": {"const": "json"}, "value": {
                       "type": "array", "items": {"oneOf": [
                           {"type": "string"}, {"type": "integer", "minimum": 0}]}}}}
    return _definition(code, "execute_group", "path", path_schema)


def paths_definition(code):
    """Declare a pure group with a generic tagged JSON paths input."""
    return _definition(code, "execute_paths", "paths")


def _definition(code, entrypoint, selector, selector_schema=None):
    code = detached(code)
    code["entrypoint"] = entrypoint
    schema = {"type": "object", "required": ["kind", "value"],
              "additionalProperties": False,
              "properties": {"kind": {"const": "json"}, "value": {}}}
    return detached({
        "ports": [
            {"id": name, "direction": "in", "type": value_type,
             "cardinality": "one", "mode": "value"}
            for name, value_type in (("input", schema), (selector, selector_schema or schema))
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


def execute_group(context, inputs):
    """Consume Observations; mapped refusals use Runtime's retained Error codes."""
    return {"value": {"kind": "json", "value": group_values(
        inputs["input"]["value"]["value"], inputs["path"]["value"]["value"])}}


def execute_paths(context, inputs):
    """Consume observations without resolving or dispatching handles."""
    return {"value": {"kind": "json", "value": group_by_paths(
        inputs["input"]["value"]["value"], inputs["paths"]["value"]["value"])}}
