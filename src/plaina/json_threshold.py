"""Bounded ordered threshold selection through the ordinary pure leaf ABI."""

from operator import ge, gt, le, lt

from plaina.api import ApiError, detached, validate_record
from plaina.node_library import node_definition
from plaina.serialization import Limits, SerializationError, decode_json, encode_json

__all__ = ["threshold_values", "threshold_definition", "execute_threshold"]

_LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=16384)
_MESSAGE = "Literal JSON threshold rejected the request"
_RELATIONS = {"lt": lt, "le": le, "gt": gt, "ge": ge}


def _refuse(code):
    raise ApiError(code, _MESSAGE)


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
        _refuse(code)


def threshold_values(values, path, threshold, relation):
    """Select complete rows in source order using a literal ordered comparison.

    Numbers (built-in int/finite float, excluding bool) form one family; strict
    strings form the other. Every selected key must belong to the threshold's
    family, even in later/nonmatching rows. Validate and detach the entire
    combined request before traversal, including fields not used for selection.
    """
    if type(values) is not list or type(path) is not list:
        _refuse("invalid_command")
    if len(values) > 1024 or len(path) > 32:
        _refuse("size_limit")
    for segment in path:
        if type(segment) is int:
            if segment < 0:
                _refuse("invalid_command")
            if segment.bit_length() > 256:
                _refuse("size_limit")
        elif type(segment) is not str:
            _refuse("invalid_command")
    if type(threshold) not in (str, int, float) or type(relation) is not str:
        _refuse("invalid_command")
    request = _copy({"values": values, "path": path,
                     "threshold": threshold, "relation": relation})
    if request["relation"] not in _RELATIONS:
        _refuse("invalid_command")
    compare = _RELATIONS[request["relation"]]
    threshold = request["threshold"]
    family = (str,) if type(threshold) is str else (int, float)
    result = []
    for record in request["values"]:
        key = record
        for segment in request["path"]:
            if type(segment) is str:
                if type(key) is not dict or segment not in key:
                    _refuse("invalid_selection")
            elif type(key) is not list or segment >= len(key):
                _refuse("invalid_selection")
            key = key[segment]
        if type(key) not in family:
            _refuse("invalid_selection")
        # Python compares ints exactly, including mixed int/float comparisons;
        # Unicode strings use code point order without normalization or locale.
        if compare(key, threshold):
            result.append(record)
    tagged = _copy({"kind": "json", "value": result})
    validate_record("Observation", {"value": tagged, "sources": []})
    return tagged["value"]


def threshold_definition(code):
    """Declare a detached stateless leaf with existing generic JSON/Text ports.

    Runtime owns publication and verification of the supplied retained Code.
    Construction neither reads source nor creates an execution occurrence.
    """
    body = node_definition(code, "encode_json")
    json_schema = body["ports"][0]["type"]
    text_schema = body["ports"][-1]["type"]
    body["ports"][1:1] = [
        {"id": name, "direction": "in", "type": schema,
         "cardinality": "one", "mode": "value"}
        for name, schema in (("path", json_schema), ("threshold", json_schema),
                             ("relation", text_schema))
    ]
    body["ports"][-1]["type"] = json_schema
    body["implementation"]["code"]["entrypoint"] = "execute_threshold"
    return detached(body)


def execute_threshold(context, inputs):
    """Consume Runtime Observations and return one retained tagged JSON result."""
    return {"value": {"kind": "json", "value": threshold_values(
        inputs["input"]["value"]["value"], inputs["path"]["value"]["value"],
        inputs["threshold"]["value"]["value"], inputs["relation"]["value"]["value"])}}
