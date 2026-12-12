"""Exact, bounded fixed-scale interchange between decimal Text and integers."""

import re

from plaina.api import ApiError, detached, validate_record
from plaina.serialization import Limits, SerializationError, decode_json, encode_json

__all__ = [
    "parse_scaled", "format_scaled", "scaled_decimal_definition",
    "execute_parse", "execute_format",
    "rescale_integer", "rescale_definition", "execute_rescale",
]

_LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=16384)
_RESCALE_LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=32768)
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


def _rescale_copy(value):
    try:
        return decode_json(encode_json(value, limits=_RESCALE_LIMITS), limits=_RESCALE_LIMITS)
    except SerializationError as error:
        if error.code in ("invalid_unicode", "invalid_utf8"):
            code = "invalid_utf8"
        elif error.code in ("byte_limit", "depth_limit", "value_limit", "number_limit"):
            code = "size_limit"
        else:
            code = "invalid_command"
        raise ApiError(code, "Scaled decimal rescale rejected") from None


def rescale_integer(integer: int, from_scale: int, to_scale: int, rounding: str) -> int:
    """Change coefficient scale using an explicit, integer-only rounding policy."""
    request = _rescale_copy({"input": _tag(integer), "from_scale": _tag(from_scale),
                             "to_scale": _tag(to_scale), "rounding": _tag(rounding, "text")})
    integer, from_scale, to_scale, rounding = (
        request[name]["value"] for name in ("input", "from_scale", "to_scale", "rounding"))
    _scale(from_scale)
    _scale(to_scale)
    if type(integer) is not int:
        raise ApiError("invalid_command", "Decimal coefficient must be a built-in integer")
    _coefficient(integer)
    if type(rounding) is not str or rounding not in ("reject", "toward_zero", "half_even"):
        raise ApiError("invalid_command", "Unknown scaled decimal rounding policy")
    if to_scale >= from_scale:
        result = integer * 10**(to_scale - from_scale)
    else:
        divisor = 10**(from_scale - to_scale)
        quotient, remainder = divmod(abs(integer), divisor)
        if remainder and rounding == "reject":
            raise ApiError("invalid_command", "Rescale would discard fractional precision")
        if rounding == "half_even" and (2 * remainder > divisor
                                       or 2 * remainder == divisor and quotient % 2):
            quotient += 1
        result = -quotient if integer < 0 else quotient
    _coefficient(result)
    return _rescale_copy({"value": _tag(result)})["value"]["value"]


def execute_rescale(context, inputs):
    """Consume detached complete Observations; Runtime retains their evidence."""
    inputs = _rescale_copy(inputs)
    if type(inputs) is not dict or set(inputs) != {"input", "from_scale", "to_scale", "rounding"}:
        raise ApiError("invalid_command", "Scaled decimal rescale requires four observations")
    for name, observation in inputs.items():
        try:
            validate_record("Observation", observation)
        except ApiError:
            raise ApiError("invalid_command", "Scaled decimal rescale observation is malformed") from None
        if observation["value"]["kind"] != ("text" if name == "rounding" else "json"):
            raise ApiError("invalid_command", "Scaled decimal rescale input has an invalid tag")
    result = rescale_integer(*(inputs[name]["value"]["value"]
                              for name in ("input", "from_scale", "to_scale", "rounding")))
    return _rescale_copy({"value": _tag(result)})


def _schema(kind):
    return {"type": "object", "required": ["kind", "value"],
            "additionalProperties": False,
            "properties": {"kind": {"const": kind},
                           "value": {"type": "string" if kind == "text" else "number"}}}


def rescale_definition(code: dict) -> dict:
    """Declare a detached pure leaf with required numeric and Text value ports."""
    code = _rescale_copy(code)
    try:
        validate_record("Code", code, "invalid_declaration")
    except ApiError:
        raise ApiError("invalid_declaration", "Invalid scaled decimal Code") from None
    code["entrypoint"] = "execute_rescale"
    return detached({
        "ports": [
            {"id": "run", "direction": "in", "mode": "action",
             "cardinality": "one", "type": {"type": "null"}},
            *[{"id": name, "direction": "out" if name == "value" else "in",
               "mode": "value", "cardinality": "one",
               "type": _schema("text" if name == "rounding" else "json")}
              for name in ("input", "from_scale", "to_scale", "rounding", "value")],
        ],
        "defaults": {},
        "state": {"schema": {"type": "object", "additionalProperties": False}, "initial": {}},
        "execution": {"behavior": "pure", "effects": []},
        "implementation": {"kind": "python", "code": code},
    })


def scaled_decimal_definition(code: dict, operation: str) -> dict:
    """Declare one pure, stateless codec leaf using ordinary retained Code."""
    if type(operation) is not str or operation not in ("parse", "format"):
        raise ApiError("invalid_declaration", "Unknown scaled decimal operation")
    code = detached(code)
    code["entrypoint"] = "execute_" + operation

    return {
        "ports": [
            {"id": "run", "direction": "in", "mode": "action",
             "cardinality": "one", "type": {"type": "null"}},
            *[{"id": name, "direction": direction, "mode": "value",
               "cardinality": "one", "type": _schema(kind)}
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
