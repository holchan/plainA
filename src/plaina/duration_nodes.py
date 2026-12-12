"""Exact signed millisecond durations, independent of calendar timestamps."""

import re

from plaina.api import ApiError, detached, validate_record
from plaina.serialization import Limits, SerializationError, decode_json, encode_json

__all__ = ["parse_duration", "format_duration", "duration_definition",
           "execute_parse", "execute_format"]

_LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=32768)
_MAXIMUM = 2**63 - 1
_MAX_HOURS = "2562047788015"
_MESSAGE = "Duration conversion rejected"
_DURATION = re.compile(r"(-?)(0|[1-9][0-9]*):([0-5][0-9]):([0-5][0-9])\.([0-9]{3})")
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


def _output(kind, value):
    return _copy({"value": {"kind": kind, "value": value}})


def parse_duration(text: str) -> int:
    """Parse exactly canonical [-]H+:MM:SS.mmm into integer milliseconds."""
    text = _copy({"text": text})["text"]
    if type(text) is not str:
        raise ApiError("invalid_command", _MESSAGE)
    match = _DURATION.fullmatch(text)
    if match is None:
        raise ApiError("invalid_command", _MESSAGE)
    sign, hours, minutes, seconds, fraction = match.groups()
    # Bound the magnitude before decimal conversion, including Python's own
    # integer-string limit. Equal-width ASCII decimal fields compare exactly.
    if (len(hours) > len(_MAX_HOURS)
            or (len(hours) == len(_MAX_HOURS)
                and (hours, minutes, seconds, fraction) > (_MAX_HOURS, "12", "55", "807"))):
        raise ApiError("size_limit", _MESSAGE)
    magnitude = ((int(hours) * 60 + int(minutes)) * 60 + int(seconds)) * 1000 + int(fraction)
    if sign and magnitude == 0:
        raise ApiError("invalid_command", _MESSAGE)
    return _output("json", -magnitude if sign else magnitude)["value"]["value"]


def format_duration(milliseconds: int) -> str:
    """Format a built-in integer with absolute value at most 2**63-1."""
    if type(milliseconds) is int and abs(milliseconds) > _MAXIMUM:
        raise ApiError("size_limit", _MESSAGE)
    milliseconds = _copy({"milliseconds": milliseconds})["milliseconds"]
    if type(milliseconds) is not int:
        raise ApiError("invalid_command", _MESSAGE)
    hours, remainder = divmod(abs(milliseconds), 3600000)
    minutes, remainder = divmod(remainder, 60000)
    seconds, fraction = divmod(remainder, 1000)
    sign = "-" if milliseconds < 0 else ""
    result = f"{sign}{hours}:{minutes:02d}:{seconds:02d}.{fraction:03d}"
    return _output("text", result)["value"]["value"]


def duration_definition(code: dict, operation: str) -> dict:
    """Declare a detached pure parse/format leaf without reading its source."""
    try:
        request = _copy({"code": code, "operation": operation})
        code, operation = request["code"], request["operation"]
        if type(operation) is not str or operation not in {"parse", "format"}:
            raise ApiError("invalid_declaration", "Unsupported duration operation")
        validate_record("Code", code, "invalid_declaration")
    except ApiError:
        raise ApiError("invalid_declaration", "Invalid duration declaration") from None
    code["entrypoint"] = "execute_" + operation
    incoming, outgoing = (_TEXT, _NUMBER) if operation == "parse" else (_NUMBER, _TEXT)
    return detached({
        "ports": [
            {"id": "input", "direction": "in", "mode": "value",
             "cardinality": "one", "type": incoming},
            {"id": "run", "direction": "in", "mode": "action",
             "cardinality": "one", "type": {"type": "null"}},
            {"id": "value", "direction": "out", "mode": "value",
             "cardinality": "one", "type": outgoing}],
        "defaults": {},
        "state": {"schema": {"type": "object", "additionalProperties": False}, "initial": {}},
        "execution": {"behavior": "pure", "effects": []},
        "implementation": {"kind": "python", "code": code}})


def _input(inputs, kind):
    # Validate unused fields and every inherited Source before consuming a value.
    request = _copy(inputs)
    if type(request) is not dict or set(request) != {"input"}:
        raise ApiError("invalid_command", _MESSAGE)
    try:
        validate_record("Observation", request["input"])
    except ApiError:
        raise ApiError("invalid_command", _MESSAGE) from None
    value = request["input"]["value"]
    if value["kind"] != kind:
        raise ApiError("invalid_command", _MESSAGE)
    return value["value"]


def execute_parse(context, inputs):
    """Consume a complete Text Observation; Runtime owns retained evidence."""
    return _output("json", parse_duration(_input(inputs, "text")))


def execute_format(context, inputs):
    """Consume the existing number schema, requiring integer milliseconds."""
    return _output("text", format_duration(_input(inputs, "json")))
