"""Bounded literal JSON lookup with an explicitly supplied fallback."""

from plaina.api import ApiError, check_schema, detached
from plaina.json_exists import path_exists
from plaina.node_library import execute_select
from plaina.serialization import Limits, SerializationError, decode_json, encode_json

__all__ = ["lookup_value", "lookup_definition", "execute_lookup"]

_LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=16384)
_MESSAGE = "Literal JSON lookup rejected the request"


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


def lookup_value(value, path, fallback):
    """Return a detached present value or fallback after complete validation.

    Strings address literal object keys and integers address array indices.
    Null, false and empty containers are present. No references are resolved.
    """
    if type(path) is not list:
        raise ApiError("invalid_command", _MESSAGE)
    if len(path) > 32:
        raise ApiError("size_limit", _MESSAGE)
    if any(type(part) is not str and (type(part) is not int or part < 0) for part in path):
        raise ApiError("invalid_command", _MESSAGE)
    if any(type(part) is int and part.bit_length() > 256 for part in path):
        raise ApiError("size_limit", _MESSAGE)
    request = _copy({"input": value, "path": path, "fallback": fallback})
    # Presence, rather than truthiness, governs fallback selection. Both public
    # leaves receive already validated data, including every unselected member.
    if path_exists(request["input"], request["path"]):
        result = execute_select(None, {
            name: {"value": {"kind": "json", "value": request[name]}}
            for name in ("input", "path")})["value"]
    else:
        result = {"kind": "json", "value": request["fallback"]}
    return _copy(result)["value"]


def lookup_definition(code, *, input_schema=None):
    """Declare a pure Lookup, optionally matching an exact tagged JSON port."""
    code = detached(code)
    code["entrypoint"] = "execute_lookup"
    schema = {"type": "object", "required": ["kind", "value"],
              "additionalProperties": False,
              "properties": {"kind": {"const": "json"}, "value": {}}}
    if input_schema is None:
        input_schema = schema
    else:
        input_schema = detached(input_schema)
        check_schema(input_schema)
        if (type(input_schema) is not dict or input_schema.get("type") != "object"
                or input_schema.get("additionalProperties") is not False
                or set(input_schema.get("required", [])) != {"kind", "value"}
                or set(input_schema.get("properties", {})) != {"kind", "value"}
                or input_schema["properties"]["kind"] != {"const": "json"}):
            raise ApiError("invalid_declaration", "Lookup requires a closed tagged JSON input schema")
    return detached({
        "ports": [
            {"id": name, "direction": "in", "type": input_schema if name == "input" else schema,
             "cardinality": "one", "mode": "value"}
            for name in ("input", "path", "fallback")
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


def execute_lookup(context, inputs):
    """Consume Runtime Observations and return one complete tagged JSON value."""
    return {"value": {"kind": "json", "value": lookup_value(
        inputs["input"]["value"]["value"], inputs["path"]["value"]["value"],
        inputs["fallback"]["value"]["value"])}}
