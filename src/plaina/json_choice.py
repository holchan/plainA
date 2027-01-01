"""Bounded selection of one complete supplied JSON value."""

from plaina.api import ApiError, check_schema, detached, validate_record
from plaina.serialization import Limits, SerializationError, decode_json, encode_json

__all__ = ["choose_value", "choice_definition", "execute_choose"]

_LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=16384)
_MESSAGE = "JSON value choice rejected the request"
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


def choose_value(condition, when_true, when_false):
    """Validate both branches, then return a detached complete selected value.

    Only a built-in bool is a decision. Neither branch is evaluated as a path,
    reference or action. Callers must not mutate inputs during validation.
    """
    if type(condition) is not bool:
        raise ApiError("invalid_command", _MESSAGE)
    request = _copy({"condition": condition, "when_true": when_true, "when_false": when_false})
    selected = request["when_true"] if request["condition"] else request["when_false"]
    value = _copy({"kind": "json", "value": selected})
    observation = {"value": value, "sources": []}
    validate_record("Observation", observation)
    return observation["value"]["value"]


def _check_reference_targets(schema):
    locations = set()
    references = set()

    def visit(node, path):
        locations.add(path)
        if type(node) is bool:
            return
        for keyword, value in node.items():
            if keyword == "$ref":
                references.add(tuple(part.replace("~1", "/").replace("~0", "~")
                                     for part in value[2:].split("/")))
            elif keyword in ("properties", "$defs"):
                for name, child in value.items():
                    visit(child, path + (keyword, name))
            elif keyword in ("items", "additionalProperties", "not", "if", "then", "else"):
                visit(value, path + (keyword,))
            elif keyword in ("oneOf", "anyOf", "allOf"):
                for index, child in enumerate(value):
                    visit(child, path + (keyword, str(index)))

    visit(schema, ())
    if not references.issubset(locations):
        raise ApiError("unsupported_schema", "Choice reference does not name a schema location")


def _branch_type(schema):
    schema = detached(schema)
    check_schema(schema)
    _check_reference_targets(schema)
    if (type(schema) is not dict or schema.get("type") != "object"
            or schema.get("additionalProperties") is not False
            or set(schema.get("required", ())) != {"kind", "value"}
            or set(schema.get("properties", {})) != {"kind", "value"}):
        raise ApiError("invalid_declaration", "Expected a complete tagged JSON Value schema")
    tag = schema["properties"]["kind"]
    if type(tag) is not dict or tag.get("const") != "json":
        raise ApiError("invalid_declaration", "Choice branches must declare kind as constant json")
    return schema


def choice_definition(code, *, value_schema=_UNSET):
    """Optionally pin both operands and the result to one complete JSON Value type."""
    code = detached(code)
    code["entrypoint"] = "execute_choose"
    generic = {"type": "object", "required": ["kind", "value"],
               "additionalProperties": False,
               "properties": {"kind": {"const": "json"}, "value": {}}}
    boolean = detached(generic)
    boolean["properties"]["value"] = {"type": "boolean"}
    branch = generic if value_schema is _UNSET else _branch_type(value_schema)
    return detached({
        "ports": [
            {"id": name, "direction": "in", "type": schema,
             "cardinality": "one", "mode": "value"}
            for name, schema in (("condition", boolean), ("when_true", branch),
                                 ("when_false", branch))
        ] + [
            {"id": "run", "direction": "in", "type": {"type": "null"},
             "cardinality": "one", "mode": "action"},
            {"id": "value", "direction": "out", "type": branch,
             "cardinality": "one", "mode": "value"}],
        "defaults": {},
        "state": {"schema": {"type": "object", "additionalProperties": False}, "initial": {}},
        "execution": {"behavior": "pure", "effects": []},
        "implementation": {"kind": "python", "code": code}})


def execute_choose(context, inputs):
    """Consume all three resolved Observations through the retained Python ABI."""
    return {"value": {"kind": "json", "value": choose_value(
        inputs["condition"]["value"]["value"], inputs["when_true"]["value"]["value"],
        inputs["when_false"]["value"]["value"])}}
