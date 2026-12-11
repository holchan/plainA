"""Canonical, bounded integer text in an explicitly supplied radix, without I/O."""

from plaina.api import ApiError, detached, validate_record
from plaina.serialization import Limits, SerializationError, decode_json, encode_json

__all__ = ["encode_integer", "decode_integer", "radix_definition",
           "execute_encode", "execute_decode"]

_LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=16384)
_DIGITS = "0123456789abcdefghijklmnopqrstuvwxyz"
_MESSAGE = "Integer radix conversion rejected"
_TEXT = {"type": "object", "required": ["kind", "value"], "additionalProperties": False,
         "properties": {"kind": {"const": "text"}, "value": {"type": "string"}}}
_NUMBER = {"type": "object", "required": ["kind", "value"], "additionalProperties": False,
           "properties": {"kind": {"const": "json"}, "value": {"type": "number"}}}


def _copy(value):
    try:
        return decode_json(encode_json(value, limits=_LIMITS), limits=_LIMITS)
    except SerializationError as error:
        if error.code in {"byte_limit", "depth_limit", "value_limit", "number_limit"}:
            code = "size_limit"
        elif error.code in {"invalid_unicode", "invalid_utf8"}:
            code = "invalid_utf8"
        else:
            code = "invalid_command"
        raise ApiError(code, _MESSAGE) from None


def _integer(value):
    if type(value) is not int:
        raise ApiError("invalid_command", _MESSAGE)
    if value.bit_length() > 256:
        raise ApiError("size_limit", _MESSAGE)


def _convert(operation, value, base):
    if type(base) is not int or not 2 <= base <= 36:
        raise ApiError("invalid_command", _MESSAGE)
    if operation == "encode":
        _integer(value)
        negative = value < 0
        remaining = abs(value)
        digits = []
        while remaining:
            remaining, digit = divmod(remaining, base)
            digits.append(_DIGITS[digit])
        return ("-" if negative else "") + ("".join(reversed(digits)) or "0")
    if type(value) is not str:
        raise ApiError("invalid_command", _MESSAGE)
    # Bound conversion before calling int(), even for otherwise valid text.
    if len(value) > 257:
        raise ApiError("size_limit", _MESSAGE)
    digits = value[1:] if value.startswith("-") else value
    if (not digits or any(character not in _DIGITS[:base] for character in digits)
            or (digits.startswith("0") and (len(digits) != 1 or value.startswith("-")))):
        raise ApiError("invalid_command", _MESSAGE)
    result = int(value, base)
    _integer(result)
    return result


def _tag(kind, value):
    return {"kind": kind, "value": value}


def _helper(operation, value, base):
    kind = "json" if operation == "encode" else "text"
    supplied = _copy({"input": _tag(kind, value), "base": _tag("json", base)})
    result = _convert(operation, supplied["input"]["value"], supplied["base"]["value"])
    return _copy(_tag("text" if operation == "encode" else "json", result))["value"]


def encode_integer(value, base):
    """Encode an exact built-in integer (at most 256 magnitude bits) in base 2..36.

    Callers must not mutate supplied data during validation. No float conversion,
    base inference, prefix, padding or positive sign is used.
    """
    return _helper("encode", value, base)


def decode_integer(text, base):
    """Decode complete canonical lowercase ASCII text, with no normalization."""
    return _helper("decode", text, base)


def radix_definition(code, operation):
    """Declare an ordinary pure retained leaf; never read or execute its source."""
    if type(operation) is not str or operation not in {"encode", "decode"}:
        raise ApiError("invalid_declaration", "Unsupported integer radix operation")
    try:
        code = _copy(code)
        validate_record("Code", code, "invalid_declaration")
    except ApiError:
        raise ApiError("invalid_declaration", "Invalid integer radix Code") from None
    code["entrypoint"] = "execute_" + operation
    incoming, outgoing = (_NUMBER, _TEXT) if operation == "encode" else (_TEXT, _NUMBER)
    return detached({
        "ports": [
            {"id": name, "direction": "in", "type": schema,
             "cardinality": "one", "mode": "value"}
            for name, schema in (("input", incoming), ("base", _NUMBER))] + [
            {"id": "run", "direction": "in", "type": {"type": "null"},
             "cardinality": "one", "mode": "action"},
            {"id": "value", "direction": "out", "type": outgoing,
             "cardinality": "one", "mode": "value"}],
        "defaults": {},
        "state": {"schema": {"type": "object", "additionalProperties": False}, "initial": {}},
        "execution": {"behavior": "pure", "effects": []},
        "implementation": {"kind": "python", "code": code}})


def _execute(operation, inputs):
    # Detach the complete combined request, including every inherited Source and
    # unexpected field, before inspecting payloads or starting transformation.
    request = _copy(inputs)
    if type(request) is not dict or set(request) != {"input", "base"}:
        raise ApiError("invalid_command", _MESSAGE)
    for name, kind in (("input", "json" if operation == "encode" else "text"), ("base", "json")):
        try:
            validate_record("Observation", request[name])
        except ApiError:
            raise ApiError("invalid_command", _MESSAGE) from None
        if request[name]["value"]["kind"] != kind:
            raise ApiError("invalid_command", _MESSAGE)
    result = _convert(operation, request["input"]["value"]["value"],
                      request["base"]["value"]["value"])
    return _copy({"value": _tag("text" if operation == "encode" else "json", result)})


def execute_encode(context, inputs):
    """Runtime ABI: encode resolved observations; Runtime owns retained evidence."""
    return _execute("encode", inputs)


def execute_decode(context, inputs):
    """Runtime ABI: decode resolved Text and an explicitly supplied numeric base."""
    return _execute("decode", inputs)
