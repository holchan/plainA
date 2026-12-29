"""Bounded literal string indexes and conflict reports over complete JSON records."""

from copy import deepcopy

from plaina.api import ApiError, validate_record
from plaina.node_library import node_definition
from plaina.serialization import Limits, SerializationError, decode_json, encode_json

__all__ = ["index_records", "index_definition", "execute_index",
           "index_conflicts", "conflict_definition", "execute_conflicts"]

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


def _selected_records(records, path):
    """Validate and detach the entire request before yielding literal keys and rows."""
    if type(records) is not list or type(path) is not list:
        raise ApiError("invalid_command", _MESSAGE)
    if len(records) > 1024 or len(path) > 32:
        raise ApiError("size_limit", _MESSAGE)
    if any(type(part) is not str and (type(part) is not int or part < 0) for part in path):
        raise ApiError("invalid_command", _MESSAGE)
    request = _copy({"records": records, "path": path})
    if any(type(record) is not dict for record in request["records"]):
        raise ApiError("invalid_command", _MESSAGE)
    for record in request["records"]:
        selected = record
        for part in request["path"]:
            if type(part) is str:
                if type(selected) is not dict or part not in selected:
                    raise ApiError("invalid_selection", _MESSAGE)
            elif type(selected) is not list or part >= len(selected):
                raise ApiError("invalid_selection", _MESSAGE)
            selected = selected[part]
        if type(selected) is not str:
            raise ApiError("invalid_selection", _MESSAGE)
        yield selected, record


def index_records(records, path):
    """Index detached complete objects, refusing missing or duplicate string keys."""
    result = {}
    for selected, record in _selected_records(records, path):
        if selected in result:
            raise ApiError("invalid_selection", _MESSAGE)
        result[selected] = record
    return _copy({"kind": "json", "value": result})["value"]


def index_conflicts(records, path):
    """List repeated keys in first-seen order with every zero-based row position."""
    positions = {}
    for position, (key, _record) in enumerate(_selected_records(records, path)):
        positions.setdefault(key, []).append(position)
    conflicts = [{"key": key, "positions": rows} for key, rows in positions.items() if len(rows) > 1]
    return _copy({"kind": "json", "value": conflicts})["value"]


def index_definition(code):
    """Declare a stateless pure leaf with Select's existing JSON/path schemas."""
    definition = node_definition(code, "select")
    definition["implementation"]["code"]["entrypoint"] = "execute_index"
    return definition


def conflict_definition(code):
    """Declare a pure conflict report and a boolean for an equality gate."""
    definition = node_definition(code, "select")
    definition["implementation"]["code"]["entrypoint"] = "execute_conflicts"
    report = next(port for port in definition["ports"] if port["id"] == "value")
    report["id"] = "conflicts"
    unique = deepcopy(report)
    unique["id"] = "unique"
    unique["type"]["properties"]["value"] = {"type": "boolean"}
    definition["ports"].append(unique)
    return definition


def _operands(inputs):
    """Validate complete Observations, including sources, before selection."""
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
    return inputs["input"]["value"]["value"], inputs["path"]["value"]["value"]


def execute_index(context, inputs):
    return {"value": {"kind": "json", "value": index_records(*_operands(inputs))}}


def execute_conflicts(context, inputs):
    conflicts = index_conflicts(*_operands(inputs))
    return {"conflicts": {"kind": "json", "value": conflicts},
            "unique": {"kind": "json", "value": not conflicts}}
