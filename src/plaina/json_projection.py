"""Bounded, pure literal-path projection across supplied JSON records."""

from plaina.api import ApiError, detached
from plaina.serialization import Limits, SerializationError, decode_json, encode_json

__all__ = ["project_values", "projection_definition", "execute_project"]

_LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=16384)
_MESSAGES = {
    "invalid_command": "Projection requires JSON records and a literal path",
    "invalid_selection": "Projection path must select a value in every record",
    "invalid_utf8": "Projection requires strict Unicode",
    "size_limit": "Projection exceeds its resource limits",
}


def _copy_json(value):
    try:
        return decode_json(encode_json(value, limits=_LIMITS), limits=_LIMITS)
    except SerializationError as error:
        if error.code in {"invalid_unicode", "invalid_utf8"}:
            code = "invalid_utf8"
        elif error.code in {"byte_limit", "depth_limit", "value_limit", "number_limit"}:
            code = "size_limit"
        else:
            code = "invalid_command"
        raise ApiError(code, _MESSAGES[code]) from None


def project_values(values, path):
    """Select one literal path independently from each of at most 1024 rows.

    Both arguments must be built-in lists; the path has at most 32 built-in
    string/nonnegative integer segments (never booleans). The complete combined
    request and output pass strict JSON budgets before being returned detached.
    A missing selection fails the whole call, while a present null succeeds.
    """
    if type(values) is not list or type(path) is not list:
        raise ApiError("invalid_command", _MESSAGES["invalid_command"])
    if len(values) > 1024 or len(path) > 32:
        raise ApiError("size_limit", _MESSAGES["size_limit"])
    if any(type(segment) is not str and
           (type(segment) is not int or segment < 0) for segment in path):
        raise ApiError("invalid_command", _MESSAGES["invalid_command"])
    request = _copy_json({"values": values, "path": path})
    result = []
    for row in request["values"]:
        selected = row
        for segment in request["path"]:
            if type(segment) is str:
                if type(selected) is not dict or segment not in selected:
                    raise ApiError("invalid_selection", _MESSAGES["invalid_selection"])
            elif type(selected) is not list or segment >= len(selected):
                raise ApiError("invalid_selection", _MESSAGES["invalid_selection"])
            selected = selected[segment]
        result.append(selected)
    return _copy_json(result)


def execute_project(context, inputs):
    """Implement the public retained-source leaf ABI; Runtime owns evidence."""
    return {"value": {"kind": "json", "value": project_values(
        inputs["input"]["value"]["value"], inputs["path"]["value"]["value"])}}


def projection_definition(code):
    """Declare a pure ordinary leaf without loading or publishing its source.

    Detach the supplied Code record, replacing only its leaf entrypoint.
    Runtime validates retained source, digest and installed artifact on publish.
    """
    json_schema = {"type": "object", "required": ["kind", "value"],
                   "additionalProperties": False,
                   "properties": {"kind": {"const": "json"}, "value": {}}}
    path_schema = detached(json_schema)
    path_schema["properties"]["value"] = {
        "type": "array", "items": {"oneOf": [
            {"type": "string"}, {"type": "integer", "minimum": 0}]}}
    code = detached(code)
    code["entrypoint"] = "execute_project"
    return detached({
        "ports": [
            {"id": key, "direction": direction, "type": schema,
             "cardinality": "one", "mode": "value"}
            for key, direction, schema in (
                ("input", "in", json_schema), ("path", "in", path_schema),
                ("value", "out", json_schema))] + [
                    {"id": "run", "direction": "in", "type": {"type": "null"},
                     "cardinality": "one", "mode": "action"}],
        "defaults": {},
        "state": {"schema": {"type": "object", "additionalProperties": False},
                  "initial": {}},
        "execution": {"behavior": "pure", "effects": []},
        "implementation": {"kind": "python", "code": code},
    })
