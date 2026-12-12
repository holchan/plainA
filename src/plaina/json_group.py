"""Bounded stable scalar grouping through the ordinary pure retained leaf ABI."""

import math

from plaina.api import ApiError, detached
from plaina.serialization import Limits, SerializationError, decode_json, encode_json

__all__ = ["group_values", "group_definition", "execute_group"]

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
    if len(values) > 1024 or len(path) > 32:
        raise ApiError("size_limit", _MESSAGE)
    for part in path:
        if type(part) is str:
            continue
        if type(part) is not int or part < 0:
            raise ApiError("invalid_command", _MESSAGE)
        if part.bit_length() > 256:
            raise ApiError("size_limit", _MESSAGE)
    request = _copy({"values": values, "path": path})
    buckets = []
    positions = {}
    for record in request["values"]:
        selected = record
        for part in request["path"]:
            if type(part) is str:
                if type(selected) is not dict or part not in selected:
                    raise ApiError("invalid_selection", _MESSAGE)
            elif type(selected) is not list or part >= len(selected):
                raise ApiError("invalid_selection", _MESSAGE)
            selected = selected[part]
        if type(selected) in (dict, list):
            raise ApiError("invalid_selection", _MESSAGE)
        sign = math.copysign(1, selected) if type(selected) is float and selected == 0 else None
        identity = (type(selected), selected, sign)
        if identity not in positions:
            positions[identity] = len(buckets)
            buckets.append({"key": selected, "items": []})
        buckets[positions[identity]]["items"].append(record)
    return _copy({"kind": "json", "value": buckets})["value"]


def group_definition(code):
    """Declare a stateless pure node without registration, reads or evaluation."""
    code = detached(code)
    code["entrypoint"] = "execute_group"
    schema = {"type": "object", "required": ["kind", "value"],
              "additionalProperties": False,
              "properties": {"kind": {"const": "json"}, "value": {}}}
    path_schema = {"type": "object", "required": ["kind", "value"],
                   "additionalProperties": False,
                   "properties": {"kind": {"const": "json"}, "value": {
                       "type": "array", "items": {"oneOf": [
                           {"type": "string"}, {"type": "integer", "minimum": 0}]}}}}
    return detached({
        "ports": [
            {"id": name, "direction": "in", "type": value_type,
             "cardinality": "one", "mode": "value"}
            for name, value_type in (("input", schema), ("path", path_schema))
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
