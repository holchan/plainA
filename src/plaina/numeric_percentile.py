"""Bounded nearest-rank selection through an ordinary pure Runtime leaf."""

from plaina.api import ApiError, validate_record
from plaina.node_library import node_definition
from plaina.serialization import Limits, SerializationError, decode_json, encode_json

__all__ = ["percentile_value", "percentile_definition", "execute_percentile"]

_LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=16384)


def _refuse(code):
    raise ApiError(code, "Numeric percentile rejected: " + code) from None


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


def percentile_value(values: list[int | float], percentile: int) -> int | float:
    """Select a supplied operand using nearest rank; zero selects the minimum.

    Accept 1..1024 finite built-in numbers and a built-in integer percentile
    0..100. Stable exact numeric sorting preserves ties' types and zero signs.
    There is no interpolation, float conversion or mutation of caller values.
    """
    request = _copy({"values": values, "percentile": percentile})
    values, percentile = request["values"], request["percentile"]
    if type(values) is not list or type(percentile) is not int or not 0 <= percentile <= 100:
        _refuse("invalid_command")
    if len(values) > 1024:
        _refuse("size_limit")
    if any(type(value) not in (int, float) for value in values):
        _refuse("invalid_command")
    if not values:
        _refuse("invalid_selection")
    values.sort()
    index = max(0, (len(values) * percentile + 99) // 100 - 1)
    return _copy({"kind": "json", "value": values[index]})["value"]


def percentile_definition(code):
    """Declare required JSON measurements, tagged percentile and number output."""
    body = node_definition(code, "length")
    body["ports"].insert(1, {
        "id": "percentile", "direction": "in", "cardinality": "one", "mode": "value",
        "type": {"type": "object", "required": ["kind", "value"],
                 "additionalProperties": False,
                 "properties": {"kind": {"const": "json"},
                                "value": {"type": "integer", "minimum": 0, "maximum": 100}}},
    })
    body["implementation"]["code"]["entrypoint"] = "execute_percentile"
    return body


def execute_percentile(context, inputs):
    """Consume complete Observations; Runtime owns revisions and provenance."""
    inputs = _copy(inputs)
    if type(inputs) is not dict or set(inputs) != {"input", "percentile"}:
        _refuse("invalid_command")
    operands = {}
    for name in ("input", "percentile"):
        try:
            observation = validate_record("Observation", inputs[name])
        except ApiError:
            _refuse("invalid_command")
        if observation["value"]["kind"] != "json":
            _refuse("invalid_command")
        operands[name] = observation["value"]["value"]
    result = percentile_value(operands["input"], operands["percentile"])
    return _copy({"value": {"kind": "json", "value": result}})
