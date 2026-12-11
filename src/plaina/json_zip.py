"""Bounded positional composition of two JSON arrays through a pure leaf."""

from plaina.api import ApiError, detached
from plaina.serialization import Limits, SerializationError, decode_json, encode_json

__all__ = ["zip_values", "zip_definition", "execute_zip"]

_LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=16384)
_MESSAGE = "Positional JSON zip rejected the request"


def _copy(value):
    """Validate and detach one complete JSON value under the leaf budget."""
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


def zip_values(left, right):
    """Pair two complete built-in JSON arrays by index.

    Both operands are validated and detached before their lengths are compared
    or any pair is constructed.  A mismatch is an explicit selection error;
    values are never padded, truncated or expanded as a cartesian product.
    """
    if type(left) is not list or type(right) is not list:
        raise ApiError("invalid_command", _MESSAGE)

    request = _copy({"left": left, "right": right})
    left, right = request["left"], request["right"]
    if len(left) != len(right):
        raise ApiError("invalid_selection", _MESSAGE)

    # Validate the complete result under the same byte, depth and occurrence
    # budgets before returning it to the runtime.
    return _copy([[left[index], right[index]] for index in range(len(left))])


def zip_definition(code):
    """Declare the stateless pure positional zip leaf."""
    code = detached(code)
    code["entrypoint"] = "execute_zip"
    schema = {"type": "object", "required": ["kind", "value"],
              "additionalProperties": False,
              "properties": {"kind": {"const": "json"}, "value": {}}}
    return detached({
        "ports": [
            {"id": name, "direction": "in", "type": schema,
             "cardinality": "one", "mode": "value"}
            for name in ("left", "right")
        ] + [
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


def execute_zip(context, inputs):
    """Consume Runtime observations and return one tagged JSON array."""
    return {"value": {"kind": "json", "value": zip_values(
        inputs["left"]["value"]["value"], inputs["right"]["value"]["value"]
    )}}
