"""Replace an explicit contiguous segment of a supplied JSON array."""

from plaina.api import ApiError, detached, validate_record
from plaina.serialization import Limits, SerializationError, decode_json, encode_json

__all__ = ["splice_values", "splice_definition", "execute_splice"]

_LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=16384)
_MESSAGE = "JSON splice request rejected"


def _refuse(code):
    raise ApiError(code, _MESSAGE)


def _copy(value):
    try:
        return decode_json(encode_json(value, limits=_LIMITS), limits=_LIMITS)
    except SerializationError as error:
        if error.code in ("invalid_unicode", "invalid_utf8"):
            code = "invalid_utf8"
        elif error.code in ("byte_limit", "depth_limit", "value_limit", "number_limit"):
            code = "size_limit"
        else:
            code = "invalid_command"
        raise ApiError(code, _MESSAGE) from None


def splice_values(values, start, delete_count, items):
    """Return a detached array with exactly the selected segment replaced.

    Validate the complete combined request, including discarded members, before
    selecting anything. Selectors never clamp, wrap or create missing positions.
    Callers must not mutate operands during validation.
    """
    if (type(values) is not list or type(items) is not list
            or type(start) is not int or start < 0
            or type(delete_count) is not int or delete_count < 0):
        _refuse("invalid_command")
    if (len(values) > 1024 or len(items) > 1024
            or start.bit_length() > 256 or delete_count.bit_length() > 256):
        _refuse("size_limit")
    request = _copy({"input": values, "start": start,
                     "delete_count": delete_count, "items": items})
    values, items = request["input"], request["items"]
    # Compare arbitrary-precision selectors before using native array indices.
    if start > len(values) or delete_count > len(values) - start:
        _refuse("invalid_selection")
    if len(values) - delete_count + len(items) > 1024:
        _refuse("size_limit")
    result = values[:start] + items + values[start + delete_count:]
    return _copy({"kind": "json", "value": result})["value"]


def splice_definition(code):
    """Declare a pure leaf; publication and source validation belong to Runtime."""
    code = detached(code)
    validate_record("Code", code, "invalid_declaration")
    code["entrypoint"] = "execute_splice"
    generic = {"type": "object", "required": ["kind", "value"],
               "additionalProperties": False,
               "properties": {"kind": {"const": "json"}, "value": {}}}
    return detached({
        "ports": [
            {"id": key, "direction": "in", "type": generic,
             "cardinality": "one", "mode": "value"}
            for key in ("input", "start", "delete_count", "items")
        ] + [
            {"id": "run", "direction": "in", "type": {"type": "null"},
             "cardinality": "one", "mode": "action"},
            {"id": "value", "direction": "out", "type": generic,
             "cardinality": "one", "mode": "value"}],
        "defaults": {},
        "state": {"schema": {"type": "object", "additionalProperties": False},
                  "initial": {}},
        "execution": {"behavior": "pure", "effects": []},
        "implementation": {"kind": "python", "code": code}})


def execute_splice(context, inputs):
    """Consume tagged JSON Observations; Runtime retains deliberate runs."""
    if type(inputs) is not dict or set(inputs) != {"input", "start", "delete_count", "items"}:
        _refuse("invalid_command")
    operands = {}
    for key, observation in inputs.items():
        if type(observation) is not dict:
            _refuse("invalid_command")
        value = observation.get("value")
        if (type(value) is not dict or set(value) != {"kind", "value"}
                or type(value["kind"]) is not str or value["kind"] != "json"):
            _refuse("invalid_command")
        operands[key] = value["value"]
    return {"value": {"kind": "json", "value": splice_values(
        operands["input"], operands["start"], operands["delete_count"], operands["items"])}}
