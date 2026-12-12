"""Stable ordering of complete JSON records by several literal keys."""

from plaina.api import ApiError, detached, validate_record
from plaina.json_sort import sort_values
from plaina.node_library import node_definition
from plaina.serialization import Limits, SerializationError, decode_json, encode_json

__all__ = ["sort_by_keys", "sort_keys_definition", "execute_sort_keys"]

_LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=16384)


def _refuse(code):
    raise ApiError(code, "JSON sort keys rejected: " + code) from None


def _encode(value):
    try:
        return encode_json(value, limits=_LIMITS)
    except SerializationError as error:
        if error.code in ("byte_limit", "depth_limit", "value_limit", "number_limit"):
            _refuse("size_limit")
        if error.code in ("invalid_unicode", "invalid_utf8"):
            _refuse("invalid_utf8")
        _refuse("invalid_command")


def sort_by_keys(values, keys):
    """Return detached records, first key primary, preserving full ties.

    Each exact key object contains a literal path and a built-in boolean
    descending flag. Validate the whole request, including unused fields and
    selectors on empty input, before any ordering.
    """
    if type(values) is not list or type(keys) is not list:
        _refuse("invalid_command")
    if len(values) > 1024 or not 1 <= len(keys) <= 16:
        _refuse("size_limit")
    for key in keys:
        if type(key) is not dict or set(key) != {"path", "descending"}:
            _refuse("invalid_command")
        if type(key["path"]) is not list or type(key["descending"]) is not bool:
            _refuse("invalid_command")
        if len(key["path"]) > 32:
            _refuse("size_limit")
        for segment in key["path"]:
            if type(segment) is int:
                if segment < 0:
                    _refuse("invalid_command")
                if segment.bit_length() > 256:
                    _refuse("size_limit")
            elif type(segment) is not str:
                _refuse("invalid_command")

    request = decode_json(_encode({"values": values, "keys": keys}), limits=_LIMITS)
    result = request["values"]
    try:
        # Stable least-significant-key passes retain earlier passes within ties.
        for key in reversed(request["keys"]):
            result = sort_values(result, key["path"], descending=key["descending"])
    except ApiError as error:
        _refuse(error.error["code"])
    tagged = {"kind": "json", "value": result}
    _encode(tagged)
    validate_record("Observation", {"value": tagged, "sources": []})
    return result


def sort_keys_definition(code):
    """Declare a pure generic JSON leaf without publishing or reading Code."""
    body = node_definition(code, "select")
    body["implementation"]["code"]["entrypoint"] = "execute_sort_keys"
    body["ports"][1]["id"] = "keys"
    body["ports"][1]["type"] = detached(body["ports"][0]["type"])
    return body


def execute_sort_keys(context, inputs):
    """Consume Observations; Runtime retains inputs and inherited provenance."""
    result = sort_by_keys(inputs["input"]["value"]["value"],
                          inputs["keys"]["value"]["value"])
    return {"value": {"kind": "json", "value": result}}
