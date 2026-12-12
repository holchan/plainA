"""Bounded ordered numeric prefix totals through an ordinary retained leaf."""

from plaina.api import ApiError, validate_record
from plaina.math_nodes import calculate
from plaina.node_library import node_definition
from plaina.serialization import Limits, SerializationError, decode_json, encode_json

__all__ = ["prefix_totals", "prefix_definition", "execute_prefix"]

_LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=16384)


def _refuse(code):
    raise ApiError(code, "Numeric prefix rejected: " + code) from None


def _copy(value):
    """Validate the entire boundary and detach without numeric coercion."""
    try:
        return decode_json(encode_json(value, limits=_LIMITS), limits=_LIMITS)
    except SerializationError as error:
        if error.code in ("byte_limit", "depth_limit", "value_limit", "number_limit"):
            _refuse("size_limit")
        if error.code in ("invalid_unicode", "invalid_utf8"):
            _refuse("invalid_utf8")
        _refuse("invalid_command")


def prefix_totals(values: list[int | float]) -> list[int | float]:
    """Fold 0..1024 finite built-in numbers left from integer zero.

    Validate all members before arithmetic. Preserve each ordinary finite sum,
    including exact integers and floating rounding, without mutating the input.
    No partial result escapes an overflow or serialization limit failure.
    """
    values = _copy({"kind": "json", "value": values})["value"]
    if type(values) is not list:
        _refuse("invalid_command")
    if len(values) > 1024:
        _refuse("size_limit")
    if any(type(value) not in (int, float) for value in values):
        _refuse("invalid_command")
    total = 0
    totals = []
    for value in values:
        try:
            total = calculate("add", total, value)
        except ApiError:
            _refuse("invalid_result")
        # Bound every integer, even if a later operand would cancel it away.
        if type(total) is int:
            _copy(total)
        totals.append(total)
    return _copy({"value": {"kind": "json", "value": totals}})["value"]["value"]


def prefix_definition(code):
    """Declare a detached pure leaf with generic tagged JSON input and output."""
    body = node_definition(code, "select")
    body["ports"] = [port for port in body["ports"] if port["id"] != "path"]
    body["implementation"]["code"]["entrypoint"] = "execute_prefix"
    return body


def execute_prefix(context, inputs):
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
    return _copy({"value": {"kind": "json", "value": prefix_totals(tagged["value"])}})
