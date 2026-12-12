"""Expand literal nested arrays into bounded, correlated JSON report rows."""

from plaina.api import ApiError, detached
from plaina.node_library import node_definition
from plaina.serialization import Limits, SerializationError, decode_json, encode_json

__all__ = ["explode_records", "explode_definition", "execute_explode"]

_LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=16384)
_MESSAGE = "JSON record expansion rejected the request"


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


def explode_records(records, path):
    """Return complete parents, original positions and literal selected items.

    Validate both tagged operands together before selecting any path. Preflight
    every selection and the total row count before constructing report rows.
    Repeated parents count in full in the complete tagged result budgets.
    """
    if type(records) is not list or type(path) is not list:
        raise ApiError("invalid_command", _MESSAGE)
    if len(records) > 1024 or len(path) > 32:
        raise ApiError("size_limit", _MESSAGE)
    request = _copy({"records": {"kind": "json", "value": records},
                     "path": {"kind": "json", "value": path}})
    records, path = request["records"]["value"], request["path"]["value"]
    if (any(type(record) is not dict for record in records)
            or any(not (type(segment) is str or
                        (type(segment) is int and segment >= 0)) for segment in path)):
        raise ApiError("invalid_command", _MESSAGE)

    selections = []
    count = 0
    for record in records:
        selected = record
        for segment in path:
            if type(segment) is str:
                if type(selected) is not dict or segment not in selected:
                    raise ApiError("invalid_selection", _MESSAGE)
            elif type(selected) is not list or segment >= len(selected):
                raise ApiError("invalid_selection", _MESSAGE)
            selected = selected[segment]
        if type(selected) is not list:
            raise ApiError("invalid_selection", _MESSAGE)
        selections.append(selected)
        count += len(selected)
    if count > 1024:
        raise ApiError("size_limit", _MESSAGE)

    rows = [{"record": record, "record_index": record_index,
             "item_index": item_index, "item": item}
            for record_index, (record, items) in enumerate(zip(records, selections))
            for item_index, item in enumerate(items)]
    # Round-tripping breaks aliases between rows, parents, items and caller data.
    return _copy({"kind": "json", "value": rows})["value"]


def explode_definition(code):
    """Declare a detached stateless pure leaf with ordinary generic JSON ports."""
    body = node_definition(code, "encode_json")
    schema = body["ports"][0]["type"]
    body["ports"].insert(1, {
        "id": "path", "direction": "in", "type": schema,
        "cardinality": "one", "mode": "value"})
    body["ports"][-1]["type"] = schema
    body["implementation"]["code"]["entrypoint"] = "execute_explode"
    return detached(body)


def execute_explode(context, inputs):
    """Consume Runtime Observations and return one complete tagged report."""
    return {"value": {"kind": "json", "value": explode_records(
        inputs["input"]["value"]["value"], inputs["path"]["value"]["value"])}}
