"""Bounded, detached object and array entry conversions for ordinary pure nodes."""

from plaina.api import ApiError, detached
from plaina.serialization import Limits, SerializationError, decode_json, encode_json

__all__ = ["object_entries", "object_from_entries", "array_entries", "entries_definition",
           "execute_entries", "execute_from_entries", "execute_array_entries"]

_LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=16384)
_JSON = {"type": "object", "required": ["kind", "value"],
         "additionalProperties": False,
         "properties": {"kind": {"const": "json"}, "value": {}}}


def _refuse(code="invalid_command"):
    raise ApiError(code, "JSON entry conversion rejected: " + code)


def _copy(value):
    """Use the public strict codec for validation and complete detachment."""
    try:
        return decode_json(encode_json(value, limits=_LIMITS), limits=_LIMITS)
    except SerializationError as error:
        if error.code in ("invalid_unicode", "invalid_utf8"):
            _refuse("invalid_utf8")
        if error.code in ("byte_limit", "depth_limit", "value_limit", "number_limit"):
            _refuse("size_limit")
        _refuse()


def _result(value):
    # Entry wrappers and the tag consume budget too. Never return a prefix when
    # the complete transformed value cannot fit the same strict boundary.
    return _copy({"kind": "json", "value": value})["value"]


def object_entries(value):
    """Return literal key/value records in Unicode code-point key order."""
    if type(value) is not dict:
        _refuse()
    if len(value) > 1024:
        _refuse("size_limit")
    value = _copy(value)
    return _result([{"key": key, "value": value[key]} for key in sorted(value)])


def object_from_entries(entries):
    """Reconstruct a detached object; reject every duplicate or malformed row."""
    if type(entries) is not list:
        _refuse()
    if len(entries) > 1024:
        _refuse("size_limit")
    entries = _copy(entries)
    result = {}
    for row in entries:
        if (type(row) is not dict or set(row) != {"key", "value"}
                or type(row["key"]) is not str or row["key"] in result):
            _refuse()
        result[row["key"]] = row["value"]
    return _result(result)


def array_entries(values):
    """Return detached index/value records in original, zero-based array order."""
    if type(values) is not list:
        _refuse()
    if len(values) > 1024:
        _refuse("size_limit")
    values = _copy(values)
    return _result([{"index": index, "value": value} for index, value in enumerate(values)])


def entries_definition(code, operation):
    """Declare an editable retained leaf without registering or evaluating it."""
    if type(operation) is not str or operation not in ("entries", "from_entries", "array_entries"):
        raise ApiError("invalid_declaration", "Unsupported JSON entry conversion")
    code = detached(code)
    code["entrypoint"] = "execute_" + operation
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


def _input(inputs):
    if (type(inputs) is not dict or type(inputs.get("input")) is not dict
            or type(inputs["input"].get("value")) is not dict):
        _refuse()
    tagged = inputs["input"]["value"]
    if set(tagged) != {"kind", "value"} or type(tagged["kind"]) is not str or tagged["kind"] != "json":
        _refuse()
    return tagged["value"]


def execute_entries(context, inputs):
    """Consume a Runtime Observation; preview and explicit run share validation."""
    return {"value": {"kind": "json", "value": object_entries(_input(inputs))}}


def execute_from_entries(context, inputs):
    """Consume a supplied entry list without resolving any reference data."""
    return {"value": {"kind": "json", "value": object_from_entries(_input(inputs))}}


def execute_array_entries(context, inputs):
    """Retain original positions without resolving references or joining values."""
    return {"value": {"kind": "json", "value": array_entries(_input(inputs))}}
