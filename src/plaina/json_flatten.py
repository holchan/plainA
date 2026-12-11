"""One-level JSON array flattening through the ordinary pure leaf ABI."""

from plaina.api import ApiError, detached
from plaina.serialization import Limits, SerializationError, decode_json, encode_json

__all__ = ["flatten_values", "flatten_definition", "execute_flatten"]


# Use the shared strict JSON serialization limits for the complete leaf
# request and result. Runtime also applies public-record and cumulative
# execution budgets when observations are admitted and retained.
_LIMITS = Limits()
_MESSAGE = "JSON array flatten rejected the request"


def _copy(value):
    """Validate, serialize and detach one complete JSON value."""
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


def flatten_values(values):
    """Flatten exactly one built-in array level in source order.

    The complete request is validated and detached before its shape is read.
    Each outer member must be a built-in list; its children are copied into the
    result without recursively flattening grandchildren, sorting or deduping.
    """
    if type(values) is not list:
        raise ApiError("invalid_command", _MESSAGE)
    request = _copy({"values": values})
    outer = request["values"]
    if any(type(member) is not list for member in outer):
        raise ApiError("invalid_command", _MESSAGE)
    result = []
    for member in outer:
        result.extend(member)
    return _copy(result)


def flatten_definition(code):
    """Declare a stateless pure flatten leaf; Runtime owns publication/capture."""
    code = detached(code)
    code["entrypoint"] = "execute_flatten"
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
             "cardinality": "one", "mode": "value"},
        ],
        "defaults": {},
        "state": {"schema": {"type": "object", "additionalProperties": False},
                  "initial": {}},
        "execution": {"behavior": "pure", "effects": []},
        "implementation": {"kind": "python", "code": code},
    })


def execute_flatten(context, inputs):
    """Consume a Runtime Observation and return one tagged JSON array."""
    return {"value": {"kind": "json", "value": flatten_values(
        inputs["input"]["value"]["value"]
    )}}
