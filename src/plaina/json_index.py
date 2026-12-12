"""Bounded unique literal string indexes over complete supplied JSON records."""

from plaina.api import ApiError, validate_record
from plaina.node_library import node_definition
from plaina.serialization import Limits, SerializationError, decode_json, encode_json

__all__ = ["index_records", "index_definition", "execute_index"]

_LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=16384)
_MESSAGE = "Literal JSON indexing rejected the request"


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


def index_records(records, path):
    """Index detached complete objects, refusing missing or duplicate string keys.

    Validate the entire combined request before traversal, including unselected
    fields. String selectors address object keys; integers address array indices.
    The complete tagged result, including repeated key bytes, must also fit.
    """
    if type(records) is not list or type(path) is not list:
        raise ApiError("invalid_command", _MESSAGE)
    if len(records) > 1024 or len(path) > 32:
        raise ApiError("size_limit", _MESSAGE)
    if any(type(part) is not str and (type(part) is not int or part < 0) for part in path):
        raise ApiError("invalid_command", _MESSAGE)
    request = _copy({"records": records, "path": path})
    if any(type(record) is not dict for record in request["records"]):
        raise ApiError("invalid_command", _MESSAGE)
    result = {}
    for record in request["records"]:
        selected = record
        for part in request["path"]:
            if type(part) is str:
                if type(selected) is not dict or part not in selected:
                    raise ApiError("invalid_selection", _MESSAGE)
            elif type(selected) is not list or part >= len(selected):
                raise ApiError("invalid_selection", _MESSAGE)
            selected = selected[part]
        if type(selected) is not str or selected in result:
            raise ApiError("invalid_selection", _MESSAGE)
        result[selected] = record
    return _copy({"kind": "json", "value": result})["value"]


def index_definition(code):
    """Declare a stateless pure leaf with Select's existing JSON/path schemas."""
    definition = node_definition(code, "select")
    definition["implementation"]["code"]["entrypoint"] = "execute_index"
    return definition


def execute_index(context, inputs):
    """Validate complete Observations, including sources, before indexing."""
    inputs = _copy(inputs)
    if type(inputs) is not dict or set(inputs) != {"input", "path"}:
        raise ApiError("invalid_command", _MESSAGE)
    for observation in inputs.values():
        try:
            validate_record("Observation", observation)
        except ApiError as error:
            raise ApiError(error.error["code"], _MESSAGE) from None
        if observation["value"]["kind"] != "json":
            raise ApiError("invalid_command", _MESSAGE)
    return {"value": {"kind": "json", "value": index_records(
        inputs["input"]["value"]["value"], inputs["path"]["value"]["value"])}}
