"""A bounded median of one JSON numeric array, with retained Runtime wiring."""

from fractions import Fraction
import math

from plaina.api import ApiError, validate_record
from plaina.node_library import node_definition
from plaina.serialization import Limits, SerializationError, decode_json, encode_json

__all__ = ["median_value", "median_definition", "execute_median"]

_LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=16384)


def _refuse(code):
    raise ApiError(code, "Numeric median rejected: " + code)


def _copy(value):
    """Validate the complete boundary and detach without numeric coercion."""
    try:
        return decode_json(encode_json(value, limits=_LIMITS), limits=_LIMITS)
    except SerializationError as error:
        if error.code in ("byte_limit", "depth_limit", "value_limit", "number_limit"):
            _refuse("size_limit")
        if error.code in ("invalid_unicode", "invalid_utf8"):
            _refuse("invalid_utf8")
        _refuse("invalid_command")


def median_value(values: list[int | float]) -> int | float:
    """Return the median of 1..1024 finite built-in numbers without mutation.

    Stable, exact numeric sorting preserves the odd middle operand's type and
    floating-zero sign. An integral integer-pair midpoint stays an exact integer;
    other midpoints round once to a finite float, or fail with invalid_result.
    """
    if type(values) is not list:
        _refuse("invalid_command")
    if len(values) > 1024:
        _refuse("size_limit")
    values = _copy({"values": values})["values"]
    if not values or any(type(value) not in (int, float) for value in values):
        _refuse("invalid_selection")
    values.sort()
    middle = len(values) // 2
    if len(values) % 2:
        result = values[middle]
    else:
        left, right = values[middle - 1:middle + 1]
        if type(left) is int and type(right) is int and (left + right) % 2 == 0:
            result = (left + right) // 2
        else:
            # Form the exact midpoint before float conversion: neither a large
            # same-sign sum nor conversion of a huge integer may overflow early.
            try:
                result = float((Fraction(left) + Fraction(right)) / 2)
            except OverflowError:
                _refuse("invalid_result")
            if not math.isfinite(result):
                _refuse("invalid_result")
    return _copy({"kind": "json", "value": result})["value"]


def median_definition(code):
    """Declare a detached pure leaf with generic JSON in and math number out."""
    body = node_definition(code, "length")
    body["implementation"]["code"]["entrypoint"] = "execute_median"
    return body


def execute_median(context, inputs):
    """Consume complete Observations; Runtime owns revisions and provenance."""
    inputs = _copy(inputs)
    if type(inputs) is not dict or set(inputs) != {"input"}:
        _refuse("invalid_command")
    try:
        observation = validate_record("Observation", inputs["input"])
    except ApiError:
        _refuse("invalid_command")
    tagged = observation["value"]
    if tagged["kind"] != "json":
        _refuse("invalid_command")
    result = median_value(tagged["value"])
    return _copy({"value": {"kind": "json", "value": result}})
