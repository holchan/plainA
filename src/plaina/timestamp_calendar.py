"""Exact UTC calendar fields from supplied integer epoch milliseconds."""

from datetime import date

from plaina.api import ApiError, detached, validate_record
from plaina.serialization import Limits, SerializationError, decode_json, encode_json

__all__ = ["calendar_fields", "calendar_definition", "execute_calendar"]

_LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=16384)
_EPOCH_ORDINAL = date(1970, 1, 1).toordinal()
_MESSAGE = "UTC calendar conversion rejected"
_NUMBER = {"type": "object", "required": ["kind", "value"], "additionalProperties": False,
           "properties": {"kind": {"const": "json"}, "value": {"type": "number"}}}
_JSON = {"type": "object", "required": ["kind", "value"], "additionalProperties": False,
         "properties": {"kind": {"const": "json"}, "value": {}}}


def _copy(value):
    """Validate the complete boundary value and detach through the public codec."""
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


def calendar_fields(milliseconds: int) -> dict:
    """Return detached calendar fields for UTC years 0001 through 9999.

    Only built-in integer milliseconds are accepted. Negative division retains
    the preceding calendar day and its positive within-day remainder exactly.
    """
    milliseconds = _copy({"milliseconds": milliseconds})["milliseconds"]
    if type(milliseconds) is not int or not -62135596800000 <= milliseconds <= 253402300799999:
        raise ApiError("invalid_command", _MESSAGE)
    days, remainder = divmod(milliseconds, 86400000)
    calendar = date.fromordinal(_EPOCH_ORDINAL + days)
    hour, remainder = divmod(remainder, 3600000)
    minute, remainder = divmod(remainder, 60000)
    second, millisecond = divmod(remainder, 1000)
    iso_year, iso_week, iso_weekday = calendar.isocalendar()
    fields = {
        "year": calendar.year, "month": calendar.month, "day": calendar.day,
        "hour": hour, "minute": minute, "second": second, "millisecond": millisecond,
        "weekday": calendar.weekday(),
        "day_of_year": calendar.toordinal() - date(calendar.year, 1, 1).toordinal() + 1,
        "iso_year": iso_year, "iso_week": iso_week, "iso_weekday": iso_weekday,
    }
    return _copy({"value": {"kind": "json", "value": fields}})["value"]["value"]


def calendar_definition(code: dict) -> dict:
    """Declare a pure leaf; definition.put owns source and artifact verification."""
    try:
        code = detached(code)
        validate_record("Code", code, "invalid_declaration")
    except ApiError:
        raise ApiError("invalid_declaration", "Invalid UTC calendar Code record") from None
    code["entrypoint"] = "execute_calendar"
    return detached({
        "ports": [
            {"id": "input", "direction": "in", "mode": "value",
             "cardinality": "one", "type": _NUMBER},
            {"id": "run", "direction": "in", "mode": "action",
             "cardinality": "one", "type": {"type": "null"}},
            {"id": "value", "direction": "out", "mode": "value",
             "cardinality": "one", "type": _JSON}],
        "defaults": {},
        "state": {"schema": {"type": "object", "additionalProperties": False}, "initial": {}},
        "execution": {"behavior": "pure", "effects": []},
        "implementation": {"kind": "python", "code": code}})


def execute_calendar(context, inputs):
    """Consume one complete numeric Observation and return a tagged field object."""
    request = _copy(inputs)
    if type(request) is not dict or set(request) != {"input"}:
        raise ApiError("invalid_command", _MESSAGE)
    try:
        validate_record("Observation", request["input"])
    except ApiError:
        raise ApiError("invalid_command", _MESSAGE) from None
    tagged = request["input"]["value"]
    if tagged["kind"] != "json":
        raise ApiError("invalid_command", _MESSAGE)
    return _copy({"value": {"kind": "json", "value": calendar_fields(tagged["value"])}})
