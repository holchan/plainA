"""Pure, bounded projection of one literal path across supplied JSON records."""

from plaina.api import ApiError, detached, validate_record
from plaina.serialization import Limits, SerializationError, decode_json, encode_json

__all__ = ["project_values", "projection_definition", "execute_project",
           "project_values_or", "projection_or_definition", "execute_project_or",
           "project_presence", "presence_definition", "execute_presence"]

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


def _request(values, path, **extra):
    if type(values) is not list or type(path) is not list:
        raise ApiError("invalid_command", _MESSAGES["invalid_command"])
    if len(values) > 1024 or len(path) > 32:
        raise ApiError("size_limit", _MESSAGES["size_limit"])
    request = _copy_json({"values": values, "path": path, **extra})
    path = request["path"]
    if any(not (type(segment) is str or
                (type(segment) is int and segment >= 0)) for segment in path):
        raise ApiError("invalid_command", _MESSAGES["invalid_command"])
    return request


def _select(value, path):
    for segment in path:
        if type(segment) is str:
            if type(value) is not dict or segment not in value:
                return False, None
        elif type(value) is not list or segment >= len(value):
            return False, None
        value = value[segment]
    return True, value


def project_values(values, path):
    """Return detached selections in row order, or refuse the complete request.

    The combined ``{"values": values, "path": path}`` request and complete
    result each use strict serialization budgets. No reference is dereferenced.
    """
    request = _request(values, path)
    result = []
    for row in request["values"]:
        present, value = _select(row, request["path"])
        if not present:
            raise ApiError("invalid_selection", _MESSAGES["invalid_selection"])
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


def project_values_or(values, path, fallback):
    """Map a literal path over supplied rows, replacing only absent selections.

    Validate and detach the complete combined request before selecting anything.
    Bound the complete tagged result independently, including fallback expansion.
    """
    request = _request(values, path, fallback=fallback)
    result = []
    for row in request["values"]:
        present, value = _select(row, request["path"])
        result.append(value if present else request["fallback"])
    return _column(result)


def _column(result):
    tagged = _copy_json({"kind": "json", "value": result})
    observation = detached({"value": tagged, "sources": []})
    validate_record("Observation", observation)
    return observation["value"]["value"]


def projection_or_definition(code):
    """Declare the optional-column leaf with generic JSON value inputs."""
    body = projection_definition(code)
    body["implementation"]["code"]["entrypoint"] = "execute_project_or"
    json_schema = body["ports"][0]["type"]
    body["ports"][1]["type"] = json_schema
    body["ports"].insert(2, {"id": "fallback", "direction": "in", "type": json_schema,
                             "cardinality": "one", "mode": "value"})
    return detached(body)


def execute_project_or(context, inputs):
    """Consume generic JSON payloads through the ordinary retained-source ABI."""
    return {"value": {"kind": "json", "value": project_values_or(
        inputs["input"]["value"]["value"], inputs["path"]["value"]["value"],
        inputs["fallback"]["value"]["value"])}}


def project_presence(values, path):
    """Return whether a literal path exists in each supplied JSON record."""
    request = _request(values, path)
    return _column([_select(row, request["path"])[0] for row in request["values"]])


def presence_definition(code):
    """Declare a pure leaf that reports path presence separately from values."""
    body = projection_definition(code)
    body["implementation"]["code"]["entrypoint"] = "execute_presence"
    body["ports"][1]["type"] = body["ports"][0]["type"]
    body["ports"][-1]["id"] = "presence"
    return detached(body)


def execute_presence(context, inputs):
    """Consume generic JSON payloads through the ordinary retained-source ABI."""
    return {"presence": {"kind": "json", "value": project_presence(
        inputs["input"]["value"]["value"], inputs["path"]["value"]["value"])}}
