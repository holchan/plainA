"""Stable ordering of complete JSON records by literal keys or label priority."""

from plaina.api import ApiError, detached, validate_record
from plaina.json_projection import project_values
from plaina.json_sort import sort_values
from plaina.node_library import node_definition
from plaina.serialization import Limits, SerializationError, decode_json, encode_json

__all__ = ["sort_by_keys", "sort_keys_definition", "execute_sort_keys",
           "sort_by_priority", "priority_sort_definition", "execute_priority_sort"]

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


def _validate_path(path):
    if type(path) is not list:
        _refuse("invalid_command")
    if len(path) > 32:
        _refuse("size_limit")
    for segment in path:
        if type(segment) is int:
            if segment < 0:
                _refuse("invalid_command")
            if segment.bit_length() > 256:
                _refuse("size_limit")
        elif type(segment) is not str:
            _refuse("invalid_command")


def _checked_result(result):
    tagged = {"kind": "json", "value": result}
    _encode(tagged)
    validate_record("Observation", {"value": tagged, "sources": []})
    return result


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
        if type(key["descending"]) is not bool:
            _refuse("invalid_command")
        _validate_path(key["path"])

    request = decode_json(_encode({"values": values, "keys": keys}), limits=_LIMITS)
    result = request["values"]
    try:
        # Stable least-significant-key passes retain earlier passes within ties.
        for key in reversed(request["keys"]):
            result = sort_values(result, key["path"], descending=key["descending"])
    except ApiError as error:
        _refuse(error.error["code"])
    return _checked_result(result)


def sort_by_priority(values, path, priorities):
    """Rank exact string selections, preserving ties and one unlisted tail."""
    if type(values) is not list or type(priorities) is not list:
        _refuse("invalid_command")
    if len(values) > 1024 or len(priorities) > 128:
        _refuse("size_limit")
    _validate_path(path)
    request = decode_json(_encode({"values": values, "path": path, "priorities": priorities}),
                          limits=_LIMITS)
    ranks = {}
    for label in request["priorities"]:
        if type(label) is not str or label in ranks:
            _refuse("invalid_command")
        ranks[label] = len(ranks)
    try:
        labels = project_values(request["values"], request["path"])
    except ApiError as error:
        _refuse(error.error["code"])
    if any(type(label) is not str for label in labels):
        _refuse("invalid_selection")
    pairs = zip(labels, request["values"], strict=True)
    ordered = sorted(pairs, key=lambda pair: ranks.get(pair[0], len(ranks)))
    return _checked_result([record for _, record in ordered])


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


def priority_sort_definition(code):
    """Declare a pure Sort Keys variant with a wireable JSON priority list."""
    body = node_definition(code, "select")
    body["implementation"]["code"]["entrypoint"] = "execute_priority_sort"
    body["ports"].insert(2, {**detached(body["ports"][0]), "id": "priorities"})
    return body


def execute_priority_sort(context, inputs):
    """Order the supplied observations without interpreting their labels."""
    result = sort_by_priority(inputs["input"]["value"]["value"],
                              inputs["path"]["value"]["value"],
                              inputs["priorities"]["value"]["value"])
    return {"value": {"kind": "json", "value": result}}
