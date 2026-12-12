"""Reverse supplied JSON array positions without comparing their members."""

from plaina.api import ApiError, detached
from plaina.serialization import Limits, SerializationError, decode_json, encode_json

__all__ = ["reverse_values", "reverse_definition", "execute_reverse"]

_LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=16384)
_MESSAGE = "JSON reverse request rejected"


def _refuse(code="invalid_command"):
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


def _reverse(request):
    # Count the port and JSON tag as part of the combined payload budget. Copy
    # before inspecting members so even later or otherwise unused data is strict.
    request = _copy(request)
    value = request["input"]
    if (type(value) is not dict or set(value) != {"kind", "value"}
            or value["kind"] != "json" or type(value["value"]) is not list):
        _refuse()
    values = value["value"]
    if len(values) > 1024:
        _refuse("size_limit")
    return _copy({"value": {"kind": "json", "value": values[::-1]}})


def reverse_values(values):
    """Return a detached positional reversal of at most 1024 JSON members.

    Nested arrays retain their order; duplicates and numeric types/signs survive.
    Complete tagged input and output use 64 KiB, depth 16 and 16384-value bounds.
    Callers must not mutate inputs during validation.
    """
    return _reverse({"input": {"kind": "json", "value": values}})["value"]["value"]


def reverse_definition(code):
    """Declare an inert pure leaf pinned to caller-retained Python Code."""
    code = detached(code)
    code["entrypoint"] = "execute_reverse"
    schema = {"type": "object", "required": ["kind", "value"],
              "additionalProperties": False,
              "properties": {"kind": {"const": "json"}, "value": {}}}
    return detached({
        "ports": [
            {"id": "input", "direction": "in", "type": schema,
             "cardinality": "one", "mode": "value"},
            {"id": "run", "direction": "in", "type": {"type": "null"},
             "cardinality": "one", "mode": "action"},
            {"id": "value", "direction": "out", "type": schema,
             "cardinality": "one", "mode": "value"}],
        "defaults": {},
        "state": {"schema": {"type": "object", "additionalProperties": False},
                  "initial": {}},
        "execution": {"behavior": "pure", "effects": []},
        "implementation": {"kind": "python", "code": code}})


def execute_reverse(context, inputs):
    """Consume one tagged JSON Observation through the ordinary Runtime ABI."""
    if (type(inputs) is not dict or set(inputs) != {"input"}
            or type(inputs["input"]) is not dict or "value" not in inputs["input"]):
        _refuse()
    return _reverse({"input": inputs["input"]["value"]})
