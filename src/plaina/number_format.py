"""Bounded finite measurement reports through an ordinary pure Runtime leaf."""

from decimal import Context, Decimal, ROUND_HALF_EVEN, localcontext

from plaina.api import ApiError, validate_record
from plaina.node_library import node_definition
from plaina.serialization import Limits, SerializationError, decode_json, encode_json

__all__ = ["format_number", "format_definition", "execute_format"]

_LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=32768)
_INTEGER_BITS = 4096


def _refuse(code):
    raise ApiError(code, "Number format rejected: " + code) from None


def _integer_budget(value):
    if type(value) is int and value.bit_length() > _INTEGER_BITS:
        _refuse("size_limit")


def _copy(value):
    """Validate the complete boundary before selection and detach all aliases."""
    try:
        return decode_json(encode_json(value, limits=_LIMITS), limits=_LIMITS)
    except SerializationError as error:
        if error.code in {"byte_limit", "depth_limit", "value_limit", "number_limit"}:
            _refuse("size_limit")
        if error.code in {"invalid_unicode", "invalid_utf8"}:
            _refuse("invalid_utf8")
        _refuse("invalid_command")


def _format(value, mode, precision):
    if (type(value) not in (int, float) or type(mode) is not str
            or mode not in {"fixed", "scientific"} or type(precision) is not int
            or not 0 <= precision <= 18):
        _refuse("invalid_command")
    specifier = "." + str(precision) + ("f" if mode == "fixed" else "e")
    if type(value) is float:
        # The public codec has already rejected nonfinite inputs. Python rounds
        # the supplied binary float, preserving its sign even for negative zero.
        result = format(value, specifier)
    else:
        bits = value.bit_length()
        _integer_budget(value)
        # log10(2) < 0.302: bound decimal conversion and the entire encoded
        # output before allocation. Integers never pass through binary floats.
        digits_bound = max(1, (bits * 302 + 999) // 1000)
        output_bound = (digits_bound + 1 + (precision + 1 if precision else 0)
                        if mode == "fixed" else precision + 10)
        if output_bound + len(encode_json({"value": {"kind": "text", "value": ""}},
                                          limits=_LIMITS)) > _LIMITS.max_bytes:
            _refuse("size_limit")
        if mode == "scientific" and value == 0:
            result = "0" + ("." + "0" * precision if precision else "") + "e+00"
        else:
            # Decimal(int) is exact. A fresh context prevents caller rounding,
            # precision or traps from changing a single nearest-even rounding.
            with localcontext(Context(prec=digits_bound + precision + 2,
                                      rounding=ROUND_HALF_EVEN)):
                result = format(Decimal(value), specifier)
            if mode == "scientific":
                coefficient, exponent = result.split("e")
                result = coefficient + "e" + exponent[0] + exponent[1:].zfill(2)
    return _copy({"value": {"kind": "text", "value": result}})


def format_number(value: int | float, mode: str, precision: int) -> str:
    """Render a finite built-in number with 0..18 fractional report digits.

    Modes are exactly fixed/scientific. Floats use Python f/e rounding; integers
    retain their exact value, up to 4096 magnitude bits. No parsing, scaling,
    locale, grouping or caller-supplied format language is supported.
    """
    _integer_budget(value)
    _integer_budget(precision)
    request = _copy({"value": value, "mode": mode, "precision": precision})
    return _format(**request)["value"]["value"]


def format_definition(code):
    """Declare detached Math number / generic JSON inputs and Text output."""
    code = _copy(code)
    try:
        validate_record("Code", code)
    except ApiError:
        _refuse("invalid_command")
    body = node_definition(code, "encode_json")
    generic = body["ports"].pop(0)
    number = node_definition(code, "length")["ports"][-1]["type"]
    body["ports"][:0] = [
        {**generic, "id": "input", "type": number},
        {**_copy(generic), "id": "mode"},
        {**_copy(generic), "id": "precision"},
    ]
    body["implementation"]["code"]["entrypoint"] = "execute_format"
    return _copy(body)


def execute_format(context, inputs):
    """Consume complete Observations; Runtime owns retained revisions/evidence."""
    if type(inputs) is dict:
        for name in ("input", "precision"):
            observation = inputs.get(name)
            if type(observation) is dict:
                tagged = observation.get("value")
                if type(tagged) is dict:
                    _integer_budget(tagged.get("value"))
    request = _copy(inputs)
    if type(request) is not dict or set(request) != {"input", "mode", "precision"}:
        _refuse("invalid_command")
    operands = {}
    for name in ("input", "mode", "precision"):
        try:
            observation = validate_record("Observation", request[name])
        except ApiError:
            _refuse("invalid_command")
        if observation["value"]["kind"] != "json":
            _refuse("invalid_command")
        operands["value" if name == "input" else name] = observation["value"]["value"]
    return _format(**operands)
