"""Exact, bounded fixed-scale interchange between decimal Text and integers."""

import re

from plaina.api import ApiError, detached
from plaina.serialization import Limits, SerializationError, encode_json

__all__ = [
    "parse_scaled", "format_scaled", "scaled_decimal_definition",
    "execute_parse", "execute_format",
]

_LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=16384)
_COEFFICIENT_LIMIT = 10**256
_DECIMAL = re.compile(r"-?(0|[1-9][0-9]*)(\.[0-9]+)?")


def _bounded(value):
    try:
        encode_json(value, limits=_LIMITS)
    except SerializationError as error:
        if error.code in ("invalid_unicode", "invalid_utf8"):
            raise ApiError("invalid_utf8", "Scaled decimal requires strict Unicode") from None
        if error.code in ("byte_limit", "depth_limit", "value_limit", "number_limit"):
            raise ApiError("size_limit", "Scaled decimal exceeds resource limits") from None
        raise ApiError("invalid_command", "Scaled decimal requires bounded built-in values") from None


def _scale(scale):
    if type(scale) is not int or not 0 <= scale <= 18:
        raise ApiError("invalid_command", "Scale must be a built-in integer from 0 to 18")


def _coefficient(integer):
    # Compare before decimal conversion, including for arbitrarily large inputs.
    if abs(integer) >= _COEFFICIENT_LIMIT:
        raise ApiError("size_limit", "Scaled decimal coefficient exceeds 256 digits")


def _tag(value, kind="json"):
    return {"kind": kind, "value": value}


def parse_scaled(text: str, scale: int) -> int:
    """Parse ASCII decimal Text into units of 10**-scale without rounding."""
    _scale(scale)
    if type(text) is not str:
        raise ApiError("invalid_command", "Decimal input must be built-in Text")
    _bounded({"input": _tag(text, "text"), "scale": _tag(scale)})
    if _DECIMAL.fullmatch(text) is None:
        raise ApiError("invalid_command", "Decimal Text has invalid grammar")
    unsigned = text.removeprefix("-")
    whole, _, fraction = unsigned.partition(".")
    if len(fraction) > scale:
        raise ApiError("invalid_command", "Decimal Text exceeds the selected fractional precision")
    if len(whole) + len(fraction) > 256:
        raise ApiError("size_limit", "Scaled decimal coefficient exceeds 256 digits")
    integer = int(whole + fraction) * 10**(scale - len(fraction))
    if text.startswith("-"):
        integer = -integer
    _coefficient(integer)
    _bounded(_tag(integer))
    return integer


def format_scaled(integer: int, scale: int) -> str:
    """Render an integer coefficient with exactly scale fractional digits."""
    _scale(scale)
    if type(integer) is not int:
        raise ApiError("invalid_command", "Decimal coefficient must be a built-in integer")
    _coefficient(integer)
    _bounded({"input": _tag(integer), "scale": _tag(scale)})
    digits = str(abs(integer)).zfill(scale + 1)
    result = digits if scale == 0 else digits[:-scale] + "." + digits[-scale:]
    if integer < 0:
        result = "-" + result
    _bounded(_tag(result, "text"))
    return result


def _execute(operation, inputs):
    if type(inputs) is not dict or set(inputs) != {"input", "scale"}:
        raise ApiError("invalid_command", "Scaled decimal requires input and scale observations")
    values = {}
    for name, kind in (("input", "text" if operation == "parse" else "json"), ("scale", "json")):
        observation = inputs[name]
        if (type(observation) is not dict or set(observation) != {"value", "sources"}
                or type(observation["sources"]) is not list):
            raise ApiError("invalid_command", "Scaled decimal observation is malformed")
        tagged = observation["value"]
        if (type(tagged) is not dict or set(tagged) != {"kind", "value"}
                or type(tagged["kind"]) is not str or tagged["kind"] != kind):
            raise ApiError("invalid_command", "Scaled decimal input has an invalid tag")
        values[name] = tagged["value"]
    if operation == "parse":
        outputs = {"value": _tag(parse_scaled(values["input"], values["scale"]))}
    else:
        outputs = {"value": _tag(format_scaled(values["input"], values["scale"]), "text")}
    # Include observation metadata in the ABI budget as well as the operands.
    _bounded(inputs)
    _bounded(outputs)
    return outputs


def execute_parse(context, inputs):
    """Retained Runtime entrypoint; consume exact resolved Text and scale."""
    return _execute("parse", inputs)


def execute_format(context, inputs):
    """Retained Runtime entrypoint; consume exact integer coefficients."""
    return _execute("format", inputs)


def scaled_decimal_definition(code: dict, operation: str) -> dict:
    """Declare one pure, stateless codec leaf using ordinary retained Code."""
    if type(operation) is not str or operation not in ("parse", "format"):
        raise ApiError("invalid_declaration", "Unknown scaled decimal operation")
    code = detached(code)
    code["entrypoint"] = "execute_" + operation

    def schema(kind):
        return {"type": "object", "required": ["kind", "value"],
                "additionalProperties": False,
                "properties": {"kind": {"const": kind},
                               "value": {"type": "string" if kind == "text" else "number"}}}

    return {
        "ports": [
            {"id": "run", "direction": "in", "mode": "action",
             "cardinality": "one", "type": {"type": "null"}},
            *[{"id": name, "direction": direction, "mode": "value",
               "cardinality": "one", "type": schema(kind)}
              for name, direction, kind in (
                  ("input", "in", "text" if operation == "parse" else "json"),
                  ("scale", "in", "json"),
                  ("value", "out", "json" if operation == "parse" else "text"))],
        ],
        "defaults": {},
        "state": {"schema": {"type": "object", "additionalProperties": False}, "initial": {}},
        "execution": {"behavior": "pure", "effects": []},
        "implementation": {"kind": "python", "code": code},
    }
