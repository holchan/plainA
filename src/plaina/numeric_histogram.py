"""Count supplied measurements against explicit, exactly compared cut points."""

from bisect import bisect_right

from plaina.api import ApiError, detached, validate_record
from plaina.serialization import Limits, SerializationError, decode_json, encode_json

__all__ = ["histogram_values", "histogram_definition", "execute_histogram"]

_LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=16384)


def _refuse(code):
    raise ApiError(code, "Numeric histogram rejected: " + code)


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


def histogram_values(values: list[int | float], boundaries: list[int | float]) -> dict:
    """Return detached boundaries and counts for lower-inclusive numeric bins.

    Accept 0..1024 measurements and 0..1023 strictly increasing cuts. All
    members must be finite built-in numbers. Neither input is sorted or
    normalized; Python's numeric comparisons keep huge integers exact.
    """
    if type(values) is not list or type(boundaries) is not list:
        _refuse("invalid_command")
    if len(values) > 1024 or len(boundaries) > 1023:
        _refuse("size_limit")
    request = _copy({"values": values, "boundaries": boundaries})
    values, boundaries = request["values"], request["boundaries"]
    if any(type(value) not in (int, float) for value in values + boundaries):
        _refuse("invalid_selection")
    if any(left >= right for left, right in zip(boundaries, boundaries[1:])):
        _refuse("invalid_selection")

    counts = [0] * (len(boundaries) + 1)
    for value in values:
        counts[bisect_right(boundaries, value)] += 1
    # Budget the entire tagged ABI result even for a direct Python call.
    return _copy({"value": {"kind": "json", "value": {
        "boundaries": boundaries, "counts": counts}}})["value"]["value"]


def histogram_definition(code):
    """Declare a pure leaf with two required generic JSON inputs and output."""
    code = detached(code)
    code["entrypoint"] = "execute_histogram"
    schema = {"type": "object", "required": ["kind", "value"],
              "additionalProperties": False,
              "properties": {"kind": {"const": "json"}, "value": {}}}
    return detached({
        "ports": [{"id": name, "direction": "in", "type": schema,
                   "cardinality": "one", "mode": "value"}
                  for name in ("values", "boundaries")] + [
            {"id": "run", "direction": "in", "type": {"type": "null"},
             "cardinality": "one", "mode": "action"},
            {"id": "value", "direction": "out", "type": schema,
             "cardinality": "one", "mode": "value"}],
        "defaults": {},
        "state": {"schema": {"type": "object", "additionalProperties": False},
                  "initial": {}},
        "execution": {"behavior": "pure", "effects": []},
        "implementation": {"kind": "python", "code": code},
    })


def execute_histogram(context, inputs):
    """Consume complete Observations; Runtime owns revisions and provenance."""
    inputs = _copy(inputs)
    if type(inputs) is not dict or set(inputs) != {"values", "boundaries"}:
        _refuse("invalid_command")
    operands = {}
    for name, observation in inputs.items():
        try:
            observation = validate_record("Observation", observation)
        except ApiError:
            _refuse("invalid_command")
        if observation["value"]["kind"] != "json":
            _refuse("invalid_command")
        operands[name] = observation["value"]["value"]
    result = histogram_values(**operands)
    return _copy({"value": {"kind": "json", "value": result}})
