"""Strict supplied zoned timestamps and exact UTC millisecond interchange."""

from datetime import date
import re

from plaina.api import ApiError, detached, validate_record
from plaina.serialization import Limits, SerializationError, decode_json, encode_json

__all__ = ["parse_timestamp", "format_timestamp", "timestamp_definition",
           "execute_parse", "execute_format"]

_LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=16384)
_MINIMUM = -62135596800000
_MAXIMUM = 253402300799999
_EPOCH_ORDINAL = date(1970, 1, 1).toordinal()
_DAY_MS = 86400000
_MESSAGE = "Timestamp conversion rejected"
_TIMESTAMP = re.compile(
    r"([0-9]{4})-([0-9]{2})-([0-9]{2})T([0-9]{2}):([0-9]{2}):([0-9]{2})"
    r"(?:\.([0-9]{1,3}))?(Z|[+-][0-9]{2}:[0-9]{2})")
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


def _milliseconds(value):
    if type(value) is not int or not _MINIMUM <= value <= _MAXIMUM:
        raise ApiError("invalid_command", _MESSAGE)
    return value


def parse_timestamp(text: str) -> int:
    """Parse one complete ASCII zoned timestamp, with at most millisecond precision."""
    if type(text) is not str:
        raise ApiError("invalid_command", _MESSAGE)
    text = _copy(text)
    match = _TIMESTAMP.fullmatch(text)
    if match is None:
        raise ApiError("invalid_command", _MESSAGE)
    year, month, day, hour, minute, second = map(int, match.groups()[:6])
    fraction, zone = match.groups()[6:]
    if hour > 23 or minute > 59 or second > 59 or zone == "-00:00":
        raise ApiError("invalid_command", _MESSAGE)
    try:
        ordinal = date(year, month, day).toordinal()
    except ValueError:
        raise ApiError("invalid_command", _MESSAGE) from None
    offset = 0
    if zone != "Z":
        offset_hour, offset_minute = int(zone[1:3]), int(zone[4:6])
        if offset_hour > 23 or offset_minute > 59:
            raise ApiError("invalid_command", _MESSAGE)
        offset = (offset_hour * 60 + offset_minute) * 60000
        if zone[0] == "-":
            offset = -offset
    milliseconds = ((ordinal - _EPOCH_ORDINAL) * _DAY_MS
                    + ((hour * 60 + minute) * 60 + second) * 1000
                    + int((fraction or "0").ljust(3, "0")) - offset)
    result = _milliseconds(milliseconds)
    return _copy({"kind": "json", "value": result})["value"]


def format_timestamp(milliseconds: int) -> str:
    """Format a built-in integer as UTC YYYY-MM-DDTHH:MM:SS.mmmZ."""
    milliseconds = _copy(_milliseconds(milliseconds))
    days, remainder = divmod(milliseconds, _DAY_MS)
    calendar = date.fromordinal(_EPOCH_ORDINAL + days)
    hour, remainder = divmod(remainder, 3600000)
    minute, remainder = divmod(remainder, 60000)
    second, fraction = divmod(remainder, 1000)
    result = (f"{calendar.year:04d}-{calendar.month:02d}-{calendar.day:02d}T"
              f"{hour:02d}:{minute:02d}:{second:02d}.{fraction:03d}Z")
    return _copy({"kind": "text", "value": result})["value"]


def timestamp_definition(code: dict, operation: str) -> dict:
    """Declare a pure retained parse/format leaf without reading or executing code."""
    if type(operation) is not str or operation not in {"parse", "format"}:
        raise ApiError("invalid_declaration", "Unsupported timestamp operation")
    try:
        code = detached(code)
        validate_record("Code", code, "invalid_declaration")
    except ApiError:
        raise ApiError("invalid_declaration", "Invalid timestamp Code record") from None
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
    """Consume an ordinary Text Observation; Runtime owns occurrence evidence."""
    return _copy({"value": {"kind": "json", "value": parse_timestamp(_input(inputs, "text"))}})


def execute_format(context, inputs):
    """Consume the existing numeric envelope, requiring an integer at use."""
    return _copy({"value": {"kind": "text", "value": format_timestamp(_input(inputs, "json"))}})
