"""Select one literal field set across a complete, bounded JSON record list."""

from plaina.api import ApiError
from plaina.node_library import node_definition
from plaina.serialization import Limits, SerializationError, decode_json, encode_json

__all__ = ["pick_records", "record_pick_definition", "execute_pick_records"]

_LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=16384)
_MESSAGE = "Literal JSON record selection rejected the request"


def _copy(value):
    try:
        return decode_json(encode_json(value, limits=_LIMITS), limits=_LIMITS)
    except SerializationError as error:
        if error.code in {"invalid_utf8", "invalid_unicode"}:
            code = "invalid_utf8"
        elif error.code in {"byte_limit", "depth_limit", "value_limit", "number_limit"}:
            code = "size_limit"
        else:
            code = "invalid_command"
        raise ApiError(code, _MESSAGE) from None


def pick_records(records, keys):
    """Return detached rows containing exactly the supplied literal field names.

    Validate both operands together, including unused and later data, before
    selection. Missing or duplicate names refuse the whole request. The complete
    tagged result is validated under the same inclusive serialization budgets.
    """
    if type(records) is not list or type(keys) is not list:
        raise ApiError("invalid_command", _MESSAGE)
    if len(records) > 1024 or len(keys) > 1024:
        raise ApiError("size_limit", _MESSAGE)
    if any(type(key) is not str for key in keys):
        raise ApiError("invalid_command", _MESSAGE)
    request = _copy({"records": records, "keys": keys})
    records, keys = request["records"], request["keys"]
    if any(type(record) is not dict for record in records):
        raise ApiError("invalid_command", _MESSAGE)
    if len(set(keys)) != len(keys):
        raise ApiError("invalid_selection", _MESSAGE)
    if any(key not in record for record in records for key in keys):
        raise ApiError("invalid_selection", _MESSAGE)
    result = [{key: record[key] for key in keys} for record in records]
    return _copy({"kind": "json", "value": result})["value"]


def record_pick_definition(code):
    """Declare a detached, stateless pure leaf using ordinary generic JSON ports."""
    body = node_definition(code, "encode_json")
    schema = body["ports"][0]["type"]
    body["ports"].insert(1, {
        "id": "keys", "direction": "in", "type": schema,
        "cardinality": "one", "mode": "value"})
    body["ports"][-1]["type"] = schema
    body["implementation"]["code"]["entrypoint"] = "execute_pick_records"
    return body


def execute_pick_records(context, inputs):
    """Consume Runtime Observations and return one complete tagged JSON list."""
    return {"value": {"kind": "json", "value": pick_records(
        inputs["input"]["value"]["value"], inputs["keys"]["value"]["value"])}}
