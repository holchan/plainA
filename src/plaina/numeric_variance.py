"""Bounded exact population variance through an ordinary pure Runtime leaf."""

from fractions import Fraction
import math

from plaina.api import ApiError, validate_record
from plaina.node_library import node_definition
from plaina.serialization import Limits, SerializationError, decode_json, encode_json

__all__ = ["population_variance", "variance_definition", "execute_variance"]

_LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=16384)


def _refuse(code):
    raise ApiError(code, "Numeric variance rejected: " + code) from None


def _copy(value):
    """Validate and detach the complete boundary without numeric coercion."""
    try:
        return decode_json(encode_json(value, limits=_LIMITS), limits=_LIMITS)
    except SerializationError as error:
        if error.code in ("byte_limit", "depth_limit", "value_limit", "number_limit"):
            _refuse("size_limit")
        if error.code in ("invalid_unicode", "invalid_utf8"):
            _refuse("invalid_utf8")
        _refuse("invalid_command")


def population_variance(values: list[int | float]) -> int | float:
    """Return population variance for 1..1024 finite built-in numbers.

    Floats contribute their exact binary rational values. All accumulation is
    exact; integral results stay integers and other results round once to float.
    The caller's list is never changed.
    """
    if type(values) is not list:
        _refuse("invalid_command")
    if len(values) > 1024:
        _refuse("size_limit")
    values = _copy({"values": values})["values"]
    if not values or any(type(value) not in (int, float) for value in values):
        _refuse("invalid_selection")

    exact = [Fraction(value) for value in values]
    mean = sum(exact, Fraction()) / len(exact)
    variance = sum(((value - mean) ** 2 for value in exact), Fraction()) / len(exact)
    if variance.denominator == 1:
        result = variance.numerator
    else:
        try:
            result = float(variance)
        except OverflowError:
            _refuse("invalid_result")
        if not math.isfinite(result):
            _refuse("invalid_result")
    return _copy({"kind": "json", "value": result})["value"]


def variance_definition(code):
    """Declare generic JSON input, math number output and an explicit run."""
    body = node_definition(code, "length")
    body["implementation"]["code"]["entrypoint"] = "execute_variance"
    return body


def execute_variance(context, inputs):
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
    result = population_variance(tagged["value"])
    return _copy({"value": {"kind": "json", "value": result}})
