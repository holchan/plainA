"""Bounded ordered selection from a supplied JSON array or object."""

from plaina.api import ApiError, detached, validate_record
from plaina.serialization import Limits, SerializationError, decode_json, encode_json

__all__ = ["gather_values", "gather_definition", "execute_gather",
           "gather_keys", "key_gather_definition", "execute_key_gather"]

_LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=16384)
_MESSAGE = "JSON gather request rejected"


def _copy(value):
    try:
        return decode_json(encode_json(value, limits=_LIMITS), limits=_LIMITS)
    except SerializationError as error:
        if error.code in {"invalid_unicode", "invalid_utf8"}:
            code = "invalid_utf8"
        elif error.code in {"byte_limit", "depth_limit", "value_limit", "number_limit"}:
            code = "size_limit"
        else:
            code = "invalid_command"
        raise ApiError(code, _MESSAGE) from None


def gather_values(values, indices):
    """Return members in index order, preserving repeated selections.

    Validate the complete combined request, including unselected members, before
    selection. Validate and detach the complete tagged result so that repeated
    nested members are independent of the caller and one another. Callers must
    not mutate either input during validation. No references are dereferenced.
    """
    if type(values) is not list or type(indices) is not list:
        raise ApiError("invalid_command", _MESSAGE)
    if len(values) > 1024 or len(indices) > 1024:
        raise ApiError("size_limit", _MESSAGE)
    for index in indices:
        if type(index) is not int or index < 0:
            raise ApiError("invalid_command", _MESSAGE)
        if index.bit_length() > 256:
            raise ApiError("size_limit", _MESSAGE)
    request = _copy({"values": values, "indices": indices})
    result = []
    for index in request["indices"]:
        # Compare arbitrary-precision positions before indexing a Python list.
        if index >= len(request["values"]):
            raise ApiError("invalid_selection", _MESSAGE)
        result.append(request["values"][index])
    return _copy({"kind": "json", "value": result})["value"]


def gather_definition(code):
    """Declare a stateless pure leaf using detached retained Python Code."""
    return _definition(code, "execute_gather", ("input", "indices"))


def gather_keys(index, keys):
    """Select literal object members in manifest order, including repeats and nulls."""
    if type(index) is not dict or type(keys) is not list:
        raise ApiError("invalid_command", _MESSAGE)
    if len(index) > 1024 or len(keys) > 1024:
        raise ApiError("size_limit", _MESSAGE)
    if any(type(key) is not str for key in keys):
        raise ApiError("invalid_command", _MESSAGE)
    request = _copy({"index": index, "keys": keys})
    result = []
    for key in request["keys"]:
        if key not in request["index"]:
            raise ApiError("invalid_selection", _MESSAGE)
        result.append(request["index"][key])
    return _copy({"kind": "json", "value": result})["value"]


def key_gather_definition(code):
    """Declare ordered object selection on two generic tagged JSON inputs."""
    return _definition(code, "execute_key_gather", ("index", "keys"))


def _definition(code, entrypoint, operands):
    code = detached(code)
    code["entrypoint"] = entrypoint
    schema = {"type": "object", "required": ["kind", "value"],
              "additionalProperties": False,
              "properties": {"kind": {"const": "json"}, "value": {}}}
    return detached({
        "ports": [
            {"id": name, "direction": "in", "type": schema,
             "cardinality": "one", "mode": "value"}
            for name in operands
        ] + [
            {"id": "run", "direction": "in", "type": {"type": "null"},
             "cardinality": "one", "mode": "action"},
            {"id": "value", "direction": "out", "type": schema,
             "cardinality": "one", "mode": "value"},
        ],
        "defaults": {},
        "state": {"schema": {"type": "object", "additionalProperties": False}, "initial": {}},
        "execution": {"behavior": "pure", "effects": []},
        "implementation": {"kind": "python", "code": code},
    })


def execute_gather(context, inputs):
    """Consume ordinary Runtime Observations and return one tagged JSON array."""
    if type(inputs) is not dict or set(inputs) != {"input", "indices"}:
        raise ApiError("invalid_command", _MESSAGE)
    values = {}
    for name, observation in inputs.items():
        if type(observation) is not dict:
            raise ApiError("invalid_command", _MESSAGE)
        value = observation.get("value")
        if (type(value) is not dict or set(value) != {"kind", "value"}
                or type(value["kind"]) is not str or value["kind"] != "json"):
            raise ApiError("invalid_command", _MESSAGE)
        values[name] = value["value"]
    return {"value": {"kind": "json", "value": gather_values(values["input"], values["indices"])}}


def execute_key_gather(context, inputs):
    """Validate complete Observations before resolving the manifest."""
    inputs = _copy(inputs)
    if type(inputs) is not dict or set(inputs) != {"index", "keys"}:
        raise ApiError("invalid_command", _MESSAGE)
    for observation in inputs.values():
        try:
            validate_record("Observation", observation)
        except ApiError as error:
            raise ApiError(error.error["code"], _MESSAGE) from None
        if observation["value"]["kind"] != "json":
            raise ApiError("invalid_command", _MESSAGE)
    result = gather_keys(inputs["index"]["value"]["value"], inputs["keys"]["value"]["value"])
    return {"value": {"kind": "json", "value": result}}
