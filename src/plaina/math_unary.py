"""Bounded unary operations for ordinary numeric leaves."""

import math
import operator
from types import MappingProxyType

from plaina.api import ApiError, detached
from plaina.serialization import Limits, SerializationError, encode_json

__all__ = [
    "absolute",
    "negate",
    "floor_number",
    "ceil_number",
    "unary_definition",
    "execute_absolute",
    "execute_negate",
    "execute_floor",
    "execute_ceil",
]

_OPERATIONS = MappingProxyType({
    "absolute": abs, "negate": operator.neg, "floor": math.floor, "ceil": math.ceil,
})
_JSON_LIMITS = Limits()
_ROUNDING_LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=16384)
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


def floor_number(value: int | float) -> int:
    """Return the greatest integer at or below a finite built-in number."""
    return _execute("floor", {"input": {"value": {"kind": "json", "value": value},
                                        "sources": []}})["value"]["value"]


def ceil_number(value: int | float) -> int:
    """Return the least integer at or above a finite built-in number."""
    return _execute("ceil", {"input": {"value": {"kind": "json", "value": value},
                                       "sources": []}})["value"]["value"]


def _bounded_json(value, error_code, message, limits=_JSON_LIMITS):
    try:
        encode_json(value, limits=limits)
    except SerializationError as error:
        code = ("size_limit" if error.code in {
            "byte_limit", "depth_limit", "value_limit", "number_limit",
        } else error_code)
        raise ApiError(code, message) from None


def _execute(operation, inputs):
    function = _operation(operation)
    limits = _ROUNDING_LIMITS if operation in ("floor", "ceil") else _JSON_LIMITS
    _bounded_json(inputs, "invalid_command", "Unary numeric input is not bounded JSON", limits)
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
    _bounded_json(outputs, "invalid_result", "Unary numeric result is not bounded JSON", limits)
    return outputs


def execute_absolute(context, inputs):
    """Runtime ABI entrypoint for the absolute-value operation."""
    return _execute("absolute", inputs)


def execute_negate(context, inputs):
    """Runtime ABI entrypoint for the negation operation."""
    return _execute("negate", inputs)


def execute_floor(context, inputs):
    """Runtime ABI entrypoint for rounding toward negative infinity."""
    return _execute("floor", inputs)


def execute_ceil(context, inputs):
    """Runtime ABI entrypoint for rounding toward positive infinity."""
    return _execute("ceil", inputs)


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
