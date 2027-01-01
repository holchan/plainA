"""Pure serialization and collection leaves for the ordinary Runtime ABI."""

from copy import deepcopy
from functools import wraps

from plaina.api import ApiError, detached, validate_record
from plaina.serialization import (
    Limits,
    SerializationError,
    decode_json,
    decode_text,
    encode_json,
    encode_text,
)

__all__ = ["node_definition"]


def _value_type(kind, payload):
    return {"type": "object", "required": ["kind", "value"],
            "additionalProperties": False,
            "properties": {"kind": {"const": kind}, "value": payload}}


_JSON = _value_type("json", {})
_NUMBER = _value_type("json", {"type": "number"})
_TEXT = _value_type("text", {"type": "string"})
_BYTES = _value_type("json", {"type": "array", "items": {
    "type": "integer", "minimum": 0, "maximum": 255}})
_PATH = _value_type("json", {"type": "array", "items": {"oneOf": [
    {"type": "string"}, {"type": "integer", "minimum": 0}]}})


def node_definition(code, operation):
    """Return a detached definition using a retained capture of this module.

    ``code`` is the Runtime Python code record, including source/digest/artifact.
    This function selects the entrypoint; definition.put verifies the capture.
    Value evaluation stays pure; submitting ``run`` retains an occurrence.
    No registration, persistence or execution occurs here.
    """
    operations = {
        "decode_json": ([('input', _TEXT, 'one')], _JSON),
        "encode_json": ([('input', _JSON, 'one')], _TEXT),
        "encode_text": ([('input', _TEXT, 'one')], _BYTES),
        "decode_text": ([('input', _BYTES, 'one')], _TEXT),
        "select": ([('input', _JSON, 'one'), ('path', _PATH, 'one')], _JSON),
        "object": ([('key', _TEXT, 'one'), ('input', _JSON, 'one')], _JSON),
        "collect": ([('items', _JSON, 'many')], _JSON),
        "concat": ([('items', _JSON, 'many')], _JSON),
        "merge": ([('items', _JSON, 'many')], _JSON),
        "length": ([('input', _JSON, 'one')], _NUMBER),
    }
    if type(operation) is not str or operation not in operations:
        raise ApiError("invalid_declaration", "Unsupported data transformation")
    inputs, output = operations[operation]
    code = detached(code)
    code["entrypoint"] = "execute_" + operation
    result = {
        "ports": [{"id": key, "direction": "in", "type": schema,
                   "cardinality": cardinality, "mode": "value"}
                  for key, schema, cardinality in inputs] + [
                      {"id": "run", "direction": "in", "type": {"type": "null"},
                       "cardinality": "one", "mode": "action"},
                      {"id": "value", "direction": "out", "type": output,
                       "cardinality": "one", "mode": "value"}],
        "defaults": {},
        "state": {"schema": {"type": "object", "additionalProperties": False},
                  "initial": {}},
        "execution": {"behavior": "pure", "effects": []},
        "implementation": {"kind": "python", "code": code},
    }
    return detached(result)


def _codec(function, value):
    try:
        return function(value)
    except SerializationError as error:
        raise ApiError(error.code, "Data transformation rejected: " + error.code) from None


def _json_output(value):
    # Apply the existing codec's finite-value, Unicode and resource budgets even
    # to transforms which do not need a wire representation themselves.
    _codec(encode_json, value)
    return {"value": {"kind": "json", "value": value}}


def _capture_errors(function):
    @wraps(function)
    def execute(context, inputs):
        try:
            return function(context, inputs)
        except ApiError as error:
            if context is None or context.execution is None:
                raise
            # Preview can report leaf-specific codes. Persisted executions use
            # Runtime's closed Error vocabulary; keep the safe detail in message.
            try:
                validate_record("Error", error.error)
            except ApiError:
                raise ApiError("invalid_result",
                               "Data transformation rejected: " + error.error["code"]) from None
            raise
    return execute


@_capture_errors
def execute_decode_json(context, inputs):
    return {"value": {"kind": "json", "value":
                      _codec(decode_json, inputs["input"]["value"]["value"])}}


@_capture_errors
def execute_encode_json(context, inputs):
    data = _codec(encode_json, inputs["input"]["value"]["value"])
    return {"value": {"kind": "text", "value": _codec(decode_text, data)}}


@_capture_errors
def execute_encode_text(context, inputs):
    data = _codec(encode_text, inputs["input"]["value"]["value"])
    return {"value": {"kind": "json", "value": list(data)}}


@_capture_errors
def execute_decode_text(context, inputs):
    octets = inputs["input"]["value"]["value"]
    # Port schemas enforce these constraints in Runtime; keep the conversion
    # strict for trusted Python callers too (bytes([True]) would coerce a bool).
    if (type(octets) is not list or any(type(item) is not int or not 0 <= item <= 255
                                         for item in octets)):
        raise ApiError("invalid_bytes", "UTF-8 input requires integer octets")
    if len(octets) > Limits().max_bytes:
        raise ApiError("byte_limit", "Data transformation rejected: byte_limit")
    return {"value": {"kind": "text", "value": _codec(decode_text, bytes(octets))}}


@_capture_errors
def execute_select(context, inputs):
    value = inputs["input"]["value"]["value"]
    path = inputs["path"]["value"]["value"]
    _codec(encode_json, value)
    _codec(encode_json, path)
    if type(path) is not list:
        raise ApiError("invalid_path", "Selection requires an array path")
    if any(type(segment) is not str and not (type(segment) is int and segment >= 0)
           for segment in path):
        raise ApiError("invalid_path", "Path segments require strings or nonnegative integers")
    for segment in path:
        if type(segment) is str:
            if type(value) is not dict:
                raise ApiError("invalid_selection", "String path segment requires an object")
            if segment not in value:
                raise ApiError("missing_key", "Selection key does not exist")
        else:
            if type(value) is not list:
                raise ApiError("invalid_selection", "Integer path segment requires an array")
            if segment >= len(value):
                raise ApiError("invalid_index", "Selection index is outside the array")
        value = value[segment]
    return {"value": {"kind": "json", "value": deepcopy(value)}}


@_capture_errors
def execute_object(context, inputs):
    key = inputs["key"]["value"]["value"]
    return _json_output({key: inputs["input"]["value"]["value"]})


@_capture_errors
def execute_collect(context, inputs):
    # A many input is one Observation containing ordered tagged Values, not an
    # untagged Python list or a list of Observations.
    return _json_output([item["value"] for item in inputs["items"]["value"]["value"]])


@_capture_errors
def execute_concat(context, inputs):
    result = []
    for item in inputs["items"]["value"]["value"]:
        value = item["value"]
        if type(value) is not list:
            raise ApiError("invalid_collection", "Concatenation requires arrays")
        result.extend(value)
    return _json_output(result)


@_capture_errors
def execute_merge(context, inputs):
    result = {}
    for item in inputs["items"]["value"]["value"]:
        value = item["value"]
        if type(value) is not dict:
            raise ApiError("invalid_collection", "Merge requires objects")
        for key, child in value.items():
            if key in result:
                raise ApiError("duplicate_key", "Merge keys must be disjoint")
            result[key] = child
    return _json_output(result)


@_capture_errors
def execute_length(context, inputs):
    value = inputs["input"]["value"]["value"]
    # Validate the complete payload before inspecting its outer size. This keeps
    # nested unsupported values and all codec limits visible to this operation.
    _codec(encode_json, value)
    if type(value) not in (list, dict, str):
        raise ApiError("invalid_length_input", "Length requires an array, object, or string")
    return _json_output(len(value))
