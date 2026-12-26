"""Bounded shallow object overrides through the ordinary pure leaf ABI."""

from plaina.api import ApiError, check_schema, detached
from plaina.serialization import Limits, SerializationError, decode_json, encode_json

__all__ = ["overlay_objects", "overlay_definition", "execute_overlay"]

_LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=16384)
_MESSAGE = "JSON object overlay rejected the request"
_UNSET = object()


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


def overlay_objects(base, overrides):
    """Return detached base members with complete top-level override values.

    Both complete operands are validated together, including overwritten fields.
    Keys are literal and null is a value. No nested merge or resolution occurs.
    The complete tagged result must fit the same serialization budgets.
    """
    if type(base) is not dict or type(overrides) is not dict:
        raise ApiError("invalid_command", _MESSAGE)
    if len(base) > 1024 or len(overrides) > 1024:
        raise ApiError("size_limit", _MESSAGE)
    request = _copy({"base": base, "overrides": overrides})
    result = request["base"]
    result.update(request["overrides"])
    if len(result) > 1024:
        raise ApiError("size_limit", _MESSAGE)
    return _copy({"kind": "json", "value": result})["value"]


def _check_reference_targets(schema):
    """Restrict resolved pointers to locations visited by check_schema, not literal data."""
    locations = set()
    references = set()

    def visit(node, path):
        locations.add(path)
        if type(node) is not dict:
            return
        if "$ref" in node:
            references.add(node["$ref"])
        for keyword in ("properties", "$defs"):
            for name, child in node.get(keyword, {}).items():
                visit(child, path + (keyword, name))
        for keyword in ("items", "additionalProperties", "not", "if", "then", "else"):
            if keyword in node:
                visit(node[keyword], path + (keyword,))
        for keyword in ("oneOf", "anyOf", "allOf"):
            for index, child in enumerate(node.get(keyword, ())):
                visit(child, path + (keyword, str(index)))

    visit(schema, ())
    for reference in references:
        path = tuple(part.replace("~1", "/").replace("~0", "~")
                     for part in reference[2:].split("/"))
        if path not in locations:
            raise ApiError("unsupported_schema", "Reference does not name a schema location")


def _output_schema(schema):
    schema = detached(schema)
    check_schema(schema)
    _check_reference_targets(schema)
    if (type(schema) is not dict or schema.get("type") != "object"
            or schema.get("additionalProperties") is not False
            or set(schema.get("required", ())) != {"kind", "value"}
            or set(schema.get("properties", {})) != {"kind", "value"}):
        raise ApiError("invalid_declaration", "Overlay requires a closed tagged JSON Value schema")
    tag = schema["properties"]["kind"]
    if type(tag) is not dict or tag.get("const") != "json":
        raise ApiError("invalid_declaration", "Overlay output must declare kind as constant json")
    return schema


def overlay_definition(code, *, value_schema=_UNSET):
    """Declare a pure overlay, optionally pinning the consumer's complete Value schema."""
    code = detached(code)
    code["entrypoint"] = "execute_overlay"
    schema = {"type": "object", "required": ["kind", "value"],
              "additionalProperties": False,
              "properties": {"kind": {"const": "json"}, "value": {}}}
    return detached({
        "ports": [
            {"id": name, "direction": "in", "type": schema,
             "cardinality": "one", "mode": "value"}
            for name in ("base", "overrides")
        ] + [
            {"id": "run", "direction": "in", "type": {"type": "null"},
             "cardinality": "one", "mode": "action"},
            {"id": "value", "direction": "out",
             "type": schema if value_schema is _UNSET else _output_schema(value_schema),
             "cardinality": "one", "mode": "value"},
        ],
        "defaults": {},
        "state": {"schema": {"type": "object", "additionalProperties": False}, "initial": {}},
        "execution": {"behavior": "pure", "effects": []},
        "implementation": {"kind": "python", "code": code},
    })


def execute_overlay(context, inputs):
    """Consume ordinary Runtime Observations and return one tagged JSON object."""
    return {"value": {"kind": "json", "value": overlay_objects(
        inputs["base"]["value"]["value"], inputs["overrides"]["value"]["value"])}}
