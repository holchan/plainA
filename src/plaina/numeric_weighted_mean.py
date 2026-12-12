"""Exact supplied-data weighted means through an ordinary pure Python leaf."""

from fractions import Fraction
import math

from plaina.api import ApiError, validate_record
from plaina.node_library import node_definition
from plaina.serialization import Limits, SerializationError, decode_json, encode_json

__all__ = ["weighted_mean", "weighted_mean_definition", "execute_weighted_mean"]

_LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=16384)


def _refuse(code):
    raise ApiError(code, "Weighted mean rejected: " + code) from None


def _copy(value):
    """Validate the complete boundary, preserving numeric types and no aliases."""
    try:
        return decode_json(encode_json(value, limits=_LIMITS), limits=_LIMITS)
    except SerializationError as error:
        if error.code in ("byte_limit", "depth_limit", "value_limit", "number_limit"):
            _refuse("size_limit")
        if error.code in ("invalid_unicode", "invalid_utf8"):
            _refuse("invalid_utf8")
        _refuse("invalid_command")


def _mean(values, weights):
    # Serialization precedes semantic selection, including ignored measurements.
    if type(values) is not list or type(weights) is not list:
        _refuse("invalid_command")
    if len(values) > 1024 or len(weights) > 1024:
        _refuse("size_limit")
    if any(type(value) not in (int, float) for array in (values, weights) for value in array):
        _refuse("invalid_selection")
    if (not values or len(values) != len(weights)
            or any(weight < 0 for weight in weights) or not any(weights)):
        _refuse("invalid_selection")
    total = Fraction(0)
    weight_sum = Fraction(0)
    for value, weight in zip(values, weights):
        exact_weight = Fraction(weight)
        total += Fraction(value) * exact_weight
        weight_sum += exact_weight
    try:
        result = float(total / weight_sum)
    except OverflowError:
        _refuse("invalid_result")
    if not math.isfinite(result):
        _refuse("invalid_result")
    return result


def weighted_mean(values: list[int | float], weights: list[int | float]) -> float:
    """Round the exact rational weighted mean once to a finite built-in float.

    Both arrays contain 1..1024 finite built-in numbers, excluding booleans.
    Weights are nonnegative with at least one positive. Exact zero becomes +0.0.
    The complete combined tagged request and tagged result use strict JSON limits.
    """
    request = _copy({name: {"kind": "json", "value": value}
                     for name, value in (("values", values), ("weights", weights))})
    result = _mean(request["values"]["value"], request["weights"]["value"])
    return _copy({"kind": "json", "value": result})["value"]


def weighted_mean_definition(code):
    """Declare required generic JSON inputs and the existing Math number output."""
    body = node_definition(code, "length")
    value_input = body["ports"].pop(0)
    body["ports"] = [{**_copy(value_input), "id": name} for name in ("values", "weights")] + body["ports"]
    body["implementation"]["code"]["entrypoint"] = "execute_weighted_mean"
    return body


def execute_weighted_mean(context, inputs):
    """Consume complete Observations; Runtime retains revisions and provenance."""
    inputs = _copy(inputs)
    if type(inputs) is not dict or set(inputs) != {"values", "weights"}:
        _refuse("invalid_command")
    operands = {}
    for name in ("values", "weights"):
        try:
            observation = validate_record("Observation", inputs[name])
        except ApiError:
            _refuse("invalid_command")
        if observation["value"]["kind"] != "json":
            _refuse("invalid_command")
        operands[name] = observation["value"]["value"]
    result = _mean(operands["values"], operands["weights"])
    return _copy({"value": {"kind": "json", "value": result}})
