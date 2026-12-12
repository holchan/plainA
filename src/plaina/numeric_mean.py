"""A bounded exact-accumulation mean through the ordinary Runtime leaf ABI."""

from fractions import Fraction
import math

from plaina.api import ApiError, validate_record
from plaina.node_library import node_definition
from plaina.serialization import Limits, SerializationError, decode_json, encode_json

__all__ = ["mean_value", "mean_definition", "execute_mean"]

_LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=16384)


def _refuse(code):
    raise ApiError(code, "Numeric mean rejected: " + code) from None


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


def mean_value(values: list[int | float]) -> int | float:
    """Average 1..1024 finite built-in numbers exactly before rounding once.

    An integral all-integer mean stays an exact integer. Other means return a
    finite float; mixed/float inputs always return a float, with positive zero
    for an exact zero. The caller's list is never changed.
    """
    values = _copy({"values": values})["values"]
    if type(values) is not list:
        _refuse("invalid_command")
    if len(values) > 1024:
        _refuse("size_limit")
    if not values or any(type(value) not in (int, float) for value in values):
        _refuse("invalid_selection")
    # Fraction retains each integer and each float's exact binary value. Divide
    # before conversion so intermediate overflow and cancellation lose nothing.
    exact = sum((Fraction(value) for value in values), Fraction(0)) / len(values)
    if all(type(value) is int for value in values) and exact.denominator == 1:
        result = exact.numerator
    else:
        try:
            result = float(exact)
        except OverflowError:
            _refuse("invalid_result")
        if not math.isfinite(result):
            _refuse("invalid_result")
    return _copy({"kind": "json", "value": result})["value"]


def mean_definition(code):
    """Declare a validated, detached pure leaf; Runtime owns publication."""
    code = _copy(code)
    if type(code) is not dict:
        _refuse("invalid_command")
    body = node_definition(code, "length")
    body["implementation"]["code"]["entrypoint"] = "execute_mean"
    try:
        validate_record("Definition", body)
    except ApiError:
        _refuse("invalid_command")
    return body


def execute_mean(context, inputs):
    """Consume complete Observations; Runtime owns occurrences and provenance."""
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
    result = mean_value(tagged["value"])
    return _copy({"value": {"kind": "json", "value": result}})
