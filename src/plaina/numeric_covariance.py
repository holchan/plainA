"""Bounded exact population covariance through an ordinary pure Runtime leaf."""

from fractions import Fraction
import math
import sys

from plaina.api import ApiError, validate_record
from plaina.node_library import node_definition
from plaina.serialization import Limits, SerializationError, decode_json, encode_json

__all__ = ["population_covariance", "covariance_definition", "execute_covariance"]

_LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=16384)


def _refuse(code):
    raise ApiError(code, "Numeric covariance rejected: " + code) from None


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


def _covariance(left, right):
    # Complete serialization precedes semantic validation, even for unequal lists.
    if type(left) is not list or type(right) is not list:
        _refuse("invalid_command")
    if len(left) > 1024 or len(right) > 1024:
        _refuse("size_limit")
    if (not left or len(left) != len(right)
            or any(type(value) not in (int, float) for array in (left, right) for value in array)):
        _refuse("invalid_selection")

    x, y = [Fraction(value) for value in left], [Fraction(value) for value in right]
    count = len(x)
    mean_x, mean_y = sum(x, Fraction()) / count, sum(y, Fraction()) / count
    exact = sum(((x[i] - mean_x) * (y[i] - mean_y) for i in range(count)), Fraction()) / count
    if exact.denominator == 1:
        return exact.numerator
    if abs(exact) > int(sys.float_info.max):
        _refuse("invalid_result")
    try:
        result = float(exact)
    except OverflowError:
        _refuse("invalid_result")
    if not math.isfinite(result):
        _refuse("invalid_result")
    return result


def population_covariance(left: list[int | float], right: list[int | float]) -> int | float:
    """Return exact population covariance, rounding a nonintegral result once.

    Both series contain 1..1024 finite built-in numbers, excluding booleans.
    Pairing is positional; floats contribute their exact binary rational values.
    Integral results, including exact zero, stay integers. Inputs remain intact.
    """
    request = _copy({"left": {"kind": "json", "value": left},
                     "right": {"kind": "json", "value": right}})
    result = _covariance(request["left"]["value"], request["right"]["value"])
    return _copy({"kind": "json", "value": result})["value"]


def covariance_definition(code):
    """Declare required generic JSON inputs and the existing Math number output."""
    code = _copy(code)
    if type(code) is not dict:
        _refuse("invalid_command")
    body = node_definition(code, "length")
    value_input = body["ports"].pop(0)
    body["ports"] = [{**_copy(value_input), "id": name} for name in ("left", "right")] + body["ports"]
    body["implementation"]["code"]["entrypoint"] = "execute_covariance"
    try:
        validate_record("Definition", body)
    except ApiError:
        _refuse("invalid_command")
    return body


def execute_covariance(context, inputs):
    """Consume complete Observations; Runtime owns revisions and provenance."""
    inputs = _copy(inputs)
    if type(inputs) is not dict or set(inputs) != {"left", "right"}:
        _refuse("invalid_command")
    operands = {}
    for name in ("left", "right"):
        try:
            observation = validate_record("Observation", inputs[name])
        except ApiError:
            _refuse("invalid_command")
        if observation["value"]["kind"] != "json":
            _refuse("invalid_command")
        operands[name] = observation["value"]["value"]
    result = _covariance(operands["left"], operands["right"])
    return _copy({"value": {"kind": "json", "value": result}})
