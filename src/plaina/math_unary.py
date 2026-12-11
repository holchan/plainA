"""Bounded absolute-value and negation operations for ordinary numeric leaves."""

import math
import operator
from types import MappingProxyType

from plaina.api import ApiError, detached
from plaina.serialization import SerializationError, encode_json

__all__ = [
    "absolute",
    "negate",
    "unary_definition",
    "execute_absolute",
    "execute_negate",
]

_OPERATIONS = MappingProxyType({"absolute": abs, "negate": operator.neg})
_EMPTY_STATE = {"schema": {"type": "object", "additionalProperties": False}, "initial": {}}


def _operation(name):
    if type(name) is not str or name not in _OPERATIONS:
        raise ApiError("invalid_declaration", "Unknown unary numeric operation")
    return _OPERATIONS[name]


def _number(value):
    if type(value) not in (int, float):
        raise ApiError("invalid_command", "value must be a built-in integer or float")
    if type(value) is float and not math.isfinite(value):
        raise ApiError("invalid_command", "value must be finite")


def absolute(value: int | float) -> int | float:
    """Return the absolute finite built-in number without coercing its type."""
    _number(value)
    return abs(value)


def negate(value: int | float) -> int | float:
    """Negate a finite built-in number, including the sign of floating zero."""
    _number(value)
    return -value


def _bounded_json(value, error_code, message):
    try:
        encode_json(value)
    except SerializationError as error:
        code = ("size_limit" if error.code in {
            "byte_limit", "depth_limit", "value_limit", "number_limit",
        } else error_code)
        raise ApiError(code, message) from None


def _execute(operation, inputs):
    function = _operation(operation)
    _bounded_json(inputs, "invalid_command", "Unary numeric input is not bounded JSON")
    if type(inputs) is not dict or set(inputs) != {"input"}:
        raise ApiError("invalid_command", "Unary numeric input must contain one observation")
    observation = inputs["input"]
    if (type(observation) is not dict or set(observation) != {"value", "sources"}
            or type(observation["sources"]) is not list):
        raise ApiError("invalid_command", "Unary numeric input observation is malformed")
    tagged = observation["value"]
    if (type(tagged) is not dict or set(tagged) != {"kind", "value"}
            or tagged["kind"] != "json"):
        raise ApiError("invalid_command", "Unary numeric input must be tagged JSON")
    value = tagged["value"]
    _number(value)
    result = function(value)
    if type(result) is float and not math.isfinite(result):
        raise ApiError("invalid_result", "Unary numeric result must be finite")
    outputs = {"value": {"kind": "json", "value": result}}
    _bounded_json(outputs, "invalid_result", "Unary numeric result is not bounded JSON")
    return outputs


def execute_absolute(context, inputs):
    """Runtime ABI entrypoint for the absolute-value operation."""
    return _execute("absolute", inputs)


def execute_negate(context, inputs):
    """Runtime ABI entrypoint for the negation operation."""
    return _execute("negate", inputs)


def _number_type():
    return {
        "type": "object",
        "required": ["kind", "value"],
        "additionalProperties": False,
        "properties": {"kind": {"const": "json"}, "value": {"type": "number"}},
    }


def unary_definition(code: dict, operation: str) -> dict:
    """Declare one stateless pure unary leaf backed by retained Python source."""
    _operation(operation)
    code = detached(code)
    code["entrypoint"] = "execute_" + operation
    return {
        "ports": [
            {"id": "run", "direction": "in", "mode": "action",
             "cardinality": "one", "type": {"type": "null"}},
            {"id": "input", "direction": "in", "mode": "value",
             "cardinality": "one", "type": _number_type()},
            {"id": "value", "direction": "out", "mode": "value",
             "cardinality": "one", "type": _number_type()},
        ],
        "defaults": {},
        "state": detached(_EMPTY_STATE),
        "execution": {"behavior": "pure", "effects": []},
        "implementation": {"kind": "python", "code": code},
    }
