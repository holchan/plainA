"""Exact finite range mapping through an ordinary pure Runtime leaf."""

from fractions import Fraction
import math

from plaina.api import ApiError, validate_record
from plaina.math_nodes import math_definition
from plaina.serialization import Limits, SerializationError, decode_json, encode_json

__all__ = ["interpolate_value", "interpolation_definition", "execute_interpolate"]

_LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=32768)
_NUMBERS = ("input", "input_start", "input_end", "output_start", "output_end")
_INPUTS = (*_NUMBERS, "clamp")


def _refuse(code):
    raise ApiError(code, "Interpolation rejected: " + code) from None


def _copy(value):
    """Validate every supplied value before detaching, without coercion."""
    try:
        return decode_json(encode_json(value, limits=_LIMITS), limits=_LIMITS)
    except SerializationError as error:
        if error.code in ("byte_limit", "depth_limit", "value_limit", "number_limit"):
            _refuse("size_limit")
        if error.code in ("invalid_unicode", "invalid_utf8"):
            _refuse("invalid_utf8")
        _refuse("invalid_command")


def _interpolate(operands):
    if (any(type(operands[name]) not in (int, float) for name in _NUMBERS)
            or type(operands["clamp"]) is not bool):
        _refuse("invalid_command")
    # The complete boundary has already rejected nonfinite floats. Preserve
    # their exact binary values and avoid overflow in all intermediate steps.
    value, start, end, output_start, output_end = (
        Fraction(operands[name]) for name in _NUMBERS)
    if start == end:
        _refuse("invalid_selection")
    position = (value - start) / (end - start)
    if operands["clamp"]:
        position = min(Fraction(1), max(Fraction(0), position))
    result = output_start + position * (output_end - output_start)
    if result.denominator == 1:
        return result.numerator
    try:
        rounded = float(result)
    except OverflowError:
        _refuse("invalid_result")
    if not math.isfinite(rounded):
        _refuse("invalid_result")
    return rounded


def _output(operands):
    output = _copy({"value": {"kind": "json", "value": _interpolate(operands)}})
    validate_record("Value", output["value"])
    return output


def interpolate_value(value: int | float, input_start: int | float,
                      input_end: int | float, output_start: int | float,
                      output_end: int | float, clamp: bool) -> int | float:
    """Map explicit directed ranges exactly, rounding only nonintegral results.

    Require finite built-in numbers and a built-in bool. Equal input endpoints
    fail even when clamped. Integral results stay integers, including results
    from float operands, and remain subject to the public serialization budgets.
    """
    request = _copy({name: {"kind": "json", "value": operand}
                     for name, operand in zip(_INPUTS, (
                         value, input_start, input_end, output_start, output_end, clamp))})
    return _output({name: request[name]["value"] for name in _INPUTS})["value"]["value"]


def interpolation_definition(code):
    """Declare detached required Math-number/boolean ports without execution."""
    code = _copy(code)
    try:
        validate_record("Code", code)
    except ApiError:
        _refuse("invalid_command")
    body = math_definition(code, "add")
    number = body["ports"][1]
    boolean = math_definition(code, "greater_than")["ports"][-1]["type"]
    body["ports"] = [body["ports"][0], *[
        {**_copy(number), "id": name} for name in _NUMBERS],
        {**_copy(number), "id": "clamp", "type": boolean}, body["ports"][-1]]
    body["implementation"]["code"]["entrypoint"] = "execute_interpolate"
    return _copy(body)


def execute_interpolate(context, inputs):
    """Consume complete Observations; Runtime owns occurrences and provenance."""
    inputs = _copy(inputs)
    if type(inputs) is not dict or set(inputs) != set(_INPUTS):
        _refuse("invalid_command")
    operands = {}
    for name in _INPUTS:
        try:
            observation = validate_record("Observation", inputs[name])
        except ApiError:
            _refuse("invalid_command")
        if observation["value"]["kind"] != "json":
            _refuse("invalid_command")
        operands[name] = observation["value"]["value"]
    return _output(operands)
