"""Pure, bounded projection of one literal path across supplied JSON records."""

from plaina.api import ApiError, detached, validate_record
from plaina.serialization import Limits, SerializationError, decode_json, encode_json

__all__ = ["project_values", "projection_definition", "execute_project"]

_LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=16384)
_MESSAGES = {
    "invalid_command": "Projection requires JSON records and a literal path",
    "invalid_selection": "Projection path does not select every record",
    "invalid_utf8": "Projection requires strict Unicode",
    "size_limit": "Projection exceeds a resource limit",
}


def _copy_json(value):
    try:
        return decode_json(encode_json(value, limits=_LIMITS), limits=_LIMITS)
    except SerializationError as error:
        if error.code in {"byte_limit", "depth_limit", "value_limit", "number_limit"}:
            code = "size_limit"
        elif error.code in {"invalid_unicode", "invalid_utf8"}:
            code = "invalid_utf8"
        else:
            code = "invalid_command"
        raise ApiError(code, _MESSAGES[code]) from None


def project_values(values, path):
    """Return detached selections in row order, or refuse the complete request.

    The combined ``{"values": values, "path": path}`` request and complete
    result each use strict serialization budgets. No reference is dereferenced.
    """
    if type(values) is not list or type(path) is not list:
        raise ApiError("invalid_command", _MESSAGES["invalid_command"])
    if len(values) > 1024 or len(path) > 32:
        raise ApiError("size_limit", _MESSAGES["size_limit"])
    request = _copy_json({"values": values, "path": path})
    path = request["path"]
    if any(not (type(segment) is str or
                (type(segment) is int and segment >= 0)) for segment in path):
        raise ApiError("invalid_command", _MESSAGES["invalid_command"])
    result = []
    for value in request["values"]:
        for segment in path:
            if type(segment) is str:
                if type(value) is not dict or segment not in value:
                    raise ApiError("invalid_selection", _MESSAGES["invalid_selection"])
            elif type(value) is not list or segment >= len(value):
                raise ApiError("invalid_selection", _MESSAGES["invalid_selection"])
            value = value[segment]
        result.append(value)
    result = _copy_json(result)
    # Preserve the ordinary Runtime observation contract and its existing limits.
    observation = detached({"value": {"kind": "json", "value": result}, "sources": []})
    validate_record("Observation", observation)
    return observation["value"]["value"]


def projection_definition(code):
    """Declare a pure leaf; source verification belongs to definition.put."""
    code = detached(code)
    code["entrypoint"] = "execute_project"
    json_schema = {"type": "object", "required": ["kind", "value"],
                   "additionalProperties": False,
                   "properties": {"kind": {"const": "json"}, "value": {}}}
    path_schema = {"type": "object", "required": ["kind", "value"],
                   "additionalProperties": False,
                   "properties": {"kind": {"const": "json"}, "value": {
                       "type": "array", "items": {"oneOf": [
                           {"type": "string"}, {"type": "integer", "minimum": 0}]}}}}
    return detached({
        "ports": [
            {"id": "input", "direction": "in", "type": json_schema,
             "cardinality": "one", "mode": "value"},
            {"id": "path", "direction": "in", "type": path_schema,
             "cardinality": "one", "mode": "value"},
            {"id": "run", "direction": "in", "type": {"type": "null"},
             "cardinality": "one", "mode": "action"},
            {"id": "value", "direction": "out", "type": json_schema,
             "cardinality": "one", "mode": "value"}],
        "defaults": {},
        "state": {"schema": {"type": "object", "additionalProperties": False}, "initial": {}},
        "execution": {"behavior": "pure", "effects": []},
        "implementation": {"kind": "python", "code": code},
    })


def execute_project(context, inputs):
    """Ordinary retained-source leaf ABI for preview and explicit run."""
    return {"value": {"kind": "json", "value": project_values(
        inputs["input"]["value"]["value"], inputs["path"]["value"]["value"])}}
