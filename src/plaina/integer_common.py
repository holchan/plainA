"""Exact bounded common factors and repeat intervals as ordinary pure leaves."""

from math import gcd

from plaina.api import ApiError, validate_record
from plaina.serialization import Limits, SerializationError, decode_json, encode_json

__all__ = ["gcd_values", "lcm_values", "common_definition", "execute_gcd", "execute_lcm"]

_LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=16384)
_MAXIMUM = (1 << 256) - 1


def _reject(code):
    raise ApiError(code, "Integer common calculation rejected: " + code)


def _copy(value, limits=_LIMITS):
    """Validate the entire boundary before selection, and detach containers."""
    try:
        return decode_json(encode_json(value, limits=limits), limits=limits)
    except SerializationError as error:
        if error.code in ("byte_limit", "depth_limit", "value_limit", "number_limit"):
            _reject("size_limit")
        if error.code in ("invalid_unicode", "invalid_utf8"):
            _reject("invalid_utf8")
        _reject("invalid_command")


def _operands(values):
    request = _copy({"values": {"kind": "json", "value": values}})
    values = request["values"]["value"]
    if type(values) is not list:
        _reject("invalid_command")
    if len(values) > 1024:
        _reject("size_limit")
    # Validate all members before a zero or unit can determine the answer.
    for value in values:
        if type(value) is not int:
            _reject("invalid_command")
        if value.bit_length() > 256:
            _reject("size_limit")
    return values


def gcd_values(values: list[int]) -> int:
    """Return the nonnegative GCD of at most 1024 signed 256-bit integers.

    The empty collection yields zero. Floats, bools and subclasses are refused;
    the complete tagged request and result obey the public strict JSON limits.
    """
    values = _operands(values)
    result = 0
    for value in values:
        result = gcd(result, value)
    return _copy({"kind": "json", "value": result})["value"]


def lcm_values(values: list[int]) -> int:
    """Return the nonnegative LCM, refusing any intermediate over 256 bits.

    The empty collection yields one. Divide before multiplying, and check the
    product bound before constructing it. An earlier zero never skips validation.
    """
    values = _operands(values)
    result = 1
    for value in values:
        magnitude = abs(value)
        if result == 0 or magnitude == 0:
            result = 0
            continue
        quotient = result // gcd(result, magnitude)
        if quotient > _MAXIMUM // magnitude:
            _reject("size_limit")
        result = quotient * magnitude
    return _copy({"kind": "json", "value": result})["value"]


def common_definition(code: dict, operation: str) -> dict:
    """Declare a detached retained Python leaf for exactly gcd or lcm."""
    if type(operation) is not str or operation not in ("gcd", "lcm"):
        _reject("invalid_selection")
    code = _copy(code, Limits())
    try:
        validate_record("Code", code)
    except ApiError:
        _reject("invalid_command")
    code["entrypoint"] = "execute_" + operation
    json_type = {"type": "object", "required": ["kind", "value"],
                 "additionalProperties": False,
                 "properties": {"kind": {"const": "json"}, "value": {}}}
    number_type = _copy(json_type)
    number_type["properties"]["value"] = {"type": "number"}
    return _copy({
        "ports": [
            {"id": "run", "direction": "in", "mode": "action",
             "cardinality": "one", "type": {"type": "null"}},
            {"id": "values", "direction": "in", "mode": "value",
             "cardinality": "one", "type": json_type},
            {"id": "value", "direction": "out", "mode": "value",
             "cardinality": "one", "type": number_type},
        ],
        "defaults": {},
        "state": {"schema": {"type": "object", "additionalProperties": False},
                  "initial": {}},
        "execution": {"behavior": "pure", "effects": []},
        "implementation": {"kind": "python", "code": code},
    }, Limits())


def _execute(inputs, calculate):
    # Observation/provenance retain their ordinary public budgets. Only the
    # combined tagged operand request and tagged result use the leaf budget.
    inputs = _copy(inputs, Limits())
    if type(inputs) is not dict or set(inputs) != {"values"}:
        _reject("invalid_command")
    try:
        validate_record("Observation", inputs["values"])
    except ApiError:
        _reject("invalid_command")
    value = inputs["values"]["value"]
    if value["kind"] != "json":
        _reject("invalid_command")
    return {"value": {"kind": "json", "value": calculate(value["value"])}}


def execute_gcd(context, inputs):
    """Consume resolved Observations; Runtime owns occurrence retention."""
    return _execute(inputs, gcd_values)


def execute_lcm(context, inputs):
    """Consume resolved Observations; Runtime owns occurrence retention."""
    return _execute(inputs, lcm_values)
