"""Bounded terminal JSON enumeration with literal, detached paths."""

from plaina.api import ApiError, detached
from plaina.serialization import Limits, SerializationError, decode_json, encode_json

__all__ = ["leaf_paths", "paths_definition", "execute_paths"]

_LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=16384)
_JSON = {"type": "object", "required": ["kind", "value"],
         "additionalProperties": False,
         "properties": {"kind": {"const": "json"}, "value": {}}}
_MESSAGE = "JSON terminal paths rejected the request"


def _refuse(code="invalid_command"):
    raise ApiError(code, _MESSAGE) from None


def _copy(value):
    """Validate and detach a complete tagged request or result."""
    try:
        return decode_json(encode_json(value, limits=_LIMITS), limits=_LIMITS)
    except SerializationError as error:
        if error.code in {"invalid_unicode", "invalid_utf8"}:
            _refuse("invalid_utf8")
        if error.code in {"byte_limit", "depth_limit", "value_limit", "number_limit"}:
            _refuse("size_limit")
        _refuse()


def _paths(tagged):
    request = _copy(tagged)
    if (type(request) is not dict or set(request) != {"kind", "value"}
            or request["kind"] != "json"):
        _refuse()
    records = []

    def visit(value, path):
        if type(value) is dict and value:
            for key in sorted(value):
                visit(value[key], path + [key])
        elif type(value) is list and value:
            for index, child in enumerate(value):
                visit(child, path + [index])
        else:
            if len(records) == 1024:
                _refuse("size_limit")
            records.append({"path": path, "value": value})

    visit(request["value"], [])
    # Path duplication and record wrappers can exceed the input budget. Validate
    # the whole tagged result before exposing any records.
    return _copy({"kind": "json", "value": records})


def leaf_paths(value):
    """Enumerate scalars and empty containers in key/index order.

    Keys stay literal strings; array indices are nonnegative built-in integers.
    Empty containers, including a root container, each produce one record.
    """
    return _paths({"kind": "json", "value": value})["value"]


def paths_definition(code):
    """Declare a pure retained leaf without publishing or evaluating it."""
    code = detached(code)
    code["entrypoint"] = "execute_paths"
    return detached({
        "ports": [
            {"id": "input", "direction": "in", "type": _JSON,
             "cardinality": "one", "mode": "value"},
            {"id": "run", "direction": "in", "type": {"type": "null"},
             "cardinality": "one", "mode": "action"},
            {"id": "value", "direction": "out", "type": _JSON,
             "cardinality": "one", "mode": "value"}],
        "defaults": {},
        "state": {"schema": {"type": "object", "additionalProperties": False},
                  "initial": {}},
        "execution": {"behavior": "pure", "effects": []},
        "implementation": {"kind": "python", "code": code}})


def execute_paths(context, inputs):
    """Consume a supplied Runtime Observation without resolving references."""
    if (type(inputs) is not dict or type(inputs.get("input")) is not dict
            or "value" not in inputs["input"]):
        _refuse()
    return {"value": _paths(inputs["input"]["value"])}
