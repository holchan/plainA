"""Finite arithmetic and numeric comparisons through ordinary Python leaves."""

import math
import operator
from types import MappingProxyType

from plaina.api import ApiError, detached

__all__ = ["calculate", "sum_values", "product_values", "minimum_values", "maximum_values",
           "math_definition"]

_OPERATIONS = MappingProxyType({
    "add": operator.add,
    "subtract": operator.sub,
    "multiply": operator.mul,
    "divide": operator.truediv,
    "equal": operator.eq,
    "not_equal": operator.ne,
    "less_than": operator.lt,
    "less_equal": operator.le,
    "greater_than": operator.gt,
    "greater_equal": operator.ge,
})
_COMPARISONS = frozenset({
    "equal", "not_equal", "less_than", "less_equal", "greater_than", "greater_equal",
})


def _operation(name):
    if type(name) is not str or name not in _OPERATIONS:
        raise ApiError("invalid_declaration", "Unknown arithmetic or comparison operation")
    return _OPERATIONS[name]


def calculate(operation: str, left: int | float, right: int | float) -> int | float | bool:
    """Compute with finite built-in numbers; reject coercion and nonfinite results.

    Integers retain Python precision. Division and mixed float arithmetic use
    Python floating-point semantics. Booleans are not numeric operands.
    """
    function = _operation(operation)
    for name, value in (("left", left), ("right", right)):
        if type(value) not in (int, float):
            raise ApiError("invalid_command", f"{name} must be an integer or float, excluding booleans")
        if type(value) is float and not math.isfinite(value):
            raise ApiError("invalid_command", f"{name} must be finite")
    if operation == "divide" and right == 0:
        raise ApiError("invalid_result", "Division by zero; supply a nonzero right input")
    try:
        result = function(left, right)
    except OverflowError:
        raise ApiError("invalid_result", "Arithmetic overflow; use smaller operands") from None
    if type(result) is float and not math.isfinite(result):
        raise ApiError("invalid_result", "Arithmetic result is nonfinite; use smaller operands")
    return result


def sum_values(values: list[int | float]) -> int | float:
    """Fold at most 1024 finite built-in numbers left from integer zero.

    Only a built-in list is accepted. Order, duplicates and Python numeric
    semantics are preserved, and the caller's list is never modified.
    """
    if type(values) is not list or len(values) > 1024:
        raise ApiError("invalid_command", "values must be a list of at most 1024 numbers")
    total = 0
    for value in values:
        total = calculate("add", total, value)
    return total


def execute_sum(context, inputs):
    values = [value["value"] for value in inputs["values"]["value"]["value"]]
    return {"value": {"kind": "json", "value": sum_values(values)}}


def product_values(values: list[int | float]) -> int | float:
    """Validate all factors, then multiply left from integer one without mutation.

    Accept only a built-in list of at most 1024 finite built-in numbers. Each
    multiplication uses calculate's finite arithmetic boundary, even after zero.
    """
    if type(values) is not list or len(values) > 1024:
        raise ApiError("invalid_command", "values must be a list of at most 1024 numbers")
    for value in values:
        if type(value) not in (int, float):
            raise ApiError("invalid_command", "values must contain only integers or floats, excluding booleans")
        if type(value) is float and not math.isfinite(value):
            raise ApiError("invalid_command", "values must contain only finite numbers")
    product = 1
    for value in values:
        product = calculate("multiply", product, value)
    return product


def execute_product(context, inputs):
    values = [value["value"] for value in inputs["values"]["value"]["value"]]
    return {"value": {"kind": "json", "value": product_values(values)}}


def _extremum_values(values, select):
    if type(values) is not list or not 1 <= len(values) <= 1024:
        raise ApiError("invalid_command", "values must be a nonempty list of at most 1024 numbers")
    for value in values:
        if type(value) not in (int, float):
            raise ApiError("invalid_command", "values must contain only integers or floats, excluding booleans")
        if type(value) is float and not math.isfinite(value):
            raise ApiError("invalid_command", "values must contain only finite numbers")
    return select(values)


def minimum_values(values: list[int | float]) -> int | float:
    """Select the first smallest operand from 1–1024 finite built-in numbers.

    Validate the entire built-in list without mutation or numeric coercion.
    Equal values retain the first operand's type and signed zero.
    """
    return _extremum_values(values, min)


def maximum_values(values: list[int | float]) -> int | float:
    """Select the first largest operand with the same contract as minimum_values."""
    return _extremum_values(values, max)


def execute_minimum(context, inputs):
    values = [value["value"] for value in inputs["values"]["value"]["value"]]
    return {"value": {"kind": "json", "value": minimum_values(values)}}


def execute_maximum(context, inputs):
    values = [value["value"] for value in inputs["values"]["value"]["value"]]
    return {"value": {"kind": "json", "value": maximum_values(values)}}


def _execute(operation, inputs):
    result = calculate(operation, inputs["left"]["value"]["value"],
                       inputs["right"]["value"]["value"])
    return {"value": {"kind": "json", "value": result}}


def execute_add(context, inputs):
    return _execute("add", inputs)


def execute_subtract(context, inputs):
    return _execute("subtract", inputs)


def execute_multiply(context, inputs):
    return _execute("multiply", inputs)


def execute_divide(context, inputs):
    return _execute("divide", inputs)


def execute_equal(context, inputs):
    return _execute("equal", inputs)


def execute_not_equal(context, inputs):
    return _execute("not_equal", inputs)


def execute_less_than(context, inputs):
    return _execute("less_than", inputs)


def execute_less_equal(context, inputs):
    return _execute("less_equal", inputs)


def execute_greater_than(context, inputs):
    return _execute("greater_than", inputs)


def execute_greater_equal(context, inputs):
    return _execute("greater_equal", inputs)


def _value_type(kind):
    return {"type": "object", "required": ["kind", "value"],
            "additionalProperties": False,
            "properties": {"kind": {"const": "json"}, "value": {"type": kind}}}


def math_definition(code: dict, operation: str) -> dict:
    """Declare a stateless pure leaf backed by a retained copy of this module.

    Supply the ordinary Code record with the source capture, its SHA256 and the
    installed host artifact SHA256. Only the detached entrypoint is replaced.
    Publication and source/artifact validation belong to Runtime.
    """
    if type(operation) is not str or operation not in ("sum", "product", "minimum", "maximum"):
        _operation(operation)
    code = detached(code)
    code["entrypoint"] = "execute_" + operation
    inputs = ([{"id": "values", "direction": "in", "mode": "value",
                "cardinality": "many", "type": _value_type("number")}]
              if operation in ("sum", "product", "minimum", "maximum") else [
                  {"id": name, "direction": "in", "mode": "value",
                   "cardinality": "one", "type": _value_type("number")}
                  for name in ("left", "right")])
    return {
        "ports": [
            {"id": "run", "direction": "in", "mode": "action",
             "cardinality": "one", "type": {"type": "null"}},
            *inputs,
            {"id": "value", "direction": "out", "mode": "value",
             "cardinality": "one",
             "type": _value_type("boolean" if operation in _COMPARISONS else "number")},
        ],
        "defaults": {},
        "state": {"schema": {"type": "object", "additionalProperties": False}, "initial": {}},
        "execution": {"behavior": "pure", "effects": []},
        "implementation": {"kind": "python", "code": code},
    }
