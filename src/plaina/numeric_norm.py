"""Overflow-safe Euclidean magnitude through an ordinary pure Runtime leaf."""

import math

from plaina.api import ApiError, validate_record
from plaina.node_library import node_definition
from plaina.serialization import Limits, SerializationError, decode_json, encode_json

__all__ = ["norm_value", "norm_definition", "execute_norm"]

_LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=16384)


def _refuse(code):
    raise ApiError(code, "Numeric norm rejected: " + code) from None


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


def norm_value(values: list[int | float]) -> float:
    """Return the finite magnitude of 0..1024 finite built-in components.

    Scaled standard-library arithmetic avoids intermediate square overflow and
    underflow. Empty and all-zero vectors return positive zero. Validation of
    the complete request precedes arithmetic and leaves the caller untouched.
    """
    return _norm_output(values)["value"]["value"]


def _norm_output(values):
    values = _copy({"input": {"kind": "json", "value": values}})["input"]["value"]
    if type(values) is not list:
        _refuse("invalid_command")
    if len(values) > 1024:
        _refuse("size_limit")
    if any(type(value) not in (int, float) for value in values):
        _refuse("invalid_selection")
    try:
        result = math.hypot(*values)
    except OverflowError:
        _refuse("invalid_result")
    if not math.isfinite(result):
        _refuse("invalid_result")
    return _copy({"value": {"kind": "json", "value": result}})


def norm_definition(code):
    """Declare detached generic JSON input, math number output and run action."""
    code = _copy(code)
    try:
        validate_record("Code", code)
    except ApiError:
        _refuse("invalid_command")
    body = node_definition(code, "length")
    body["implementation"]["code"]["entrypoint"] = "execute_norm"
    return _copy(body)


def execute_norm(context, inputs):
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
    return _norm_output(tagged["value"])
