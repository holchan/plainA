"""Exact, bounded integer decomposition through an ordinary retained pure leaf."""

from plaina.api import ApiError, detached, validate_record
from plaina.serialization import Limits, SerializationError, decode_json, encode_json

__all__ = ["divide_integers", "divmod_definition", "execute_divmod"]

_LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=16384)


def _reject(code):
    raise ApiError(code, "Integer decomposition rejected: " + code)


def _bounded(value, limits=_LIMITS):
    try:
        return decode_json(encode_json(value, limits=limits), limits=limits)
    except SerializationError as error:
        _reject("size_limit" if error.code in {
            "byte_limit", "depth_limit", "value_limit", "number_limit",
        } else "invalid_command")


def divide_integers(dividend: int, divisor: int) -> dict[str, int]:
    """Return floor quotient and remainder for exact built-in integers.

    Validate and detach the combined operands and complete tagged result using
    the public codec. No float conversion or integer-conversion-guard override
    occurs. A zero divisor is an invalid selection, never a default result.
    """
    operands = _bounded({"dividend": dividend, "divisor": divisor})
    if type(operands["dividend"]) is not int or type(operands["divisor"]) is not int:
        _reject("invalid_command")
    if operands["divisor"] == 0:
        _reject("invalid_selection")
    quotient, remainder = divmod(operands["dividend"], operands["divisor"])
    result = _bounded({"kind": "json", "value": {
        "quotient": quotient, "remainder": remainder,
    }})
    return result["value"]


def execute_divmod(context, inputs):
    """Consume resolved Observations; Runtime owns admission and persistence."""
    # Keep the host's ordinary Observation bounds, separately from the smaller
    # combined-operand/result budgets. Validate provenance as well as payloads.
    inputs = _bounded(inputs, Limits())
    if type(inputs) is not dict or set(inputs) != {"dividend", "divisor"}:
        _reject("invalid_command")
    for observation in inputs.values():
        validate_record("Observation", observation)
        if observation["value"]["kind"] != "json":
            _reject("invalid_command")
    result = divide_integers(inputs["dividend"]["value"]["value"],
                             inputs["divisor"]["value"]["value"])
    return {"value": {"kind": "json", "value": result}}


def divmod_definition(code: dict) -> dict:
    """Declare required generic JSON ports backed by detached retained Code."""
    code = detached(code)
    code["entrypoint"] = "execute_divmod"
    json_type = {"type": "object", "required": ["kind", "value"],
                 "additionalProperties": False,
                 "properties": {"kind": {"const": "json"}, "value": {}}}
    return detached({
        "ports": [
            {"id": "run", "direction": "in", "mode": "action",
             "cardinality": "one", "type": {"type": "null"}},
            *[{"id": name, "direction": "in", "mode": "value",
               "cardinality": "one", "type": json_type}
              for name in ("dividend", "divisor")],
            {"id": "value", "direction": "out", "mode": "value",
             "cardinality": "one", "type": json_type},
        ],
        "defaults": {},
        "state": {"schema": {"type": "object", "additionalProperties": False},
                  "initial": {}},
        "execution": {"behavior": "pure", "effects": []},
        "implementation": {"kind": "python", "code": code},
    })
