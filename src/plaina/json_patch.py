"""Apply bounded supplied RFC 6902 edits without publishing or owning documents."""

from copy import deepcopy

from plaina.api import ApiError, detached, validate_record
from plaina.serialization import Limits, SerializationError, decode_json, encode_json

__all__ = ["apply_patch", "patch_definition", "execute_patch"]

_LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=16384)
_MESSAGES = {
    "invalid_command": "JSON Patch requires valid JSON operands and operations",
    "invalid_selection": "JSON Patch requires satisfied tests and existing path preconditions",
    "invalid_utf8": "JSON Patch requires strict Unicode",
    "size_limit": "JSON Patch exceeds its resource limits",
}


def _refuse(code):
    raise ApiError(code, _MESSAGES[code])


def _encode(value):
    try:
        return encode_json(value, limits=_LIMITS)
    except SerializationError as error:
        if error.code == "invalid_unicode":
            code = "invalid_utf8"
        elif error.code in ("byte_limit", "depth_limit", "value_limit", "number_limit"):
            code = "size_limit"
        else:
            code = "invalid_command"
        raise ApiError(code, _MESSAGES[code]) from None


def _pointer(value):
    if type(value) is not str or (value and not value.startswith("/")):
        _refuse("invalid_command")
    if not value:
        return []
    segments = value[1:].split("/", 32)
    if len(segments) > 32:
        _refuse("size_limit")
    for index, segment in enumerate(segments):
        # Decode once: ~01 means the literal ~1, not a slash.
        position = 0
        while position < len(segment):
            if segment[position] == "~":
                if position + 1 == len(segment) or segment[position + 1] not in "01":
                    _refuse("invalid_command")
                position += 1
            position += 1
        segments[index] = segment.replace("~1", "/").replace("~0", "~")
    return segments


def _operations(operations):
    if type(operations) is not list:
        _refuse("invalid_command")
    if len(operations) > 128:
        _refuse("size_limit")
    parsed = []
    for operation in operations:
        if type(operation) is not dict:
            _refuse("invalid_command")
        op = operation.get("op")
        if type(op) is not str or op not in ("add", "remove", "replace", "move", "copy", "test"):
            _refuse("invalid_command")
        path = _pointer(operation.get("path"))
        source = _pointer(operation.get("from")) if op in ("move", "copy") else None
        if op in ("add", "replace", "test") and "value" not in operation:
            _refuse("invalid_command")
        parsed.append((op, path, source, operation.get("value")))
    return parsed


def _key(parent, segment, *, adding=False):
    if type(parent) is dict:
        if not adding and segment not in parent:
            _refuse("invalid_selection")
        return segment
    if type(parent) is not list:
        _refuse("invalid_selection")
    if adding and segment == "-":
        return len(parent)
    if not segment or any(char not in "0123456789" for char in segment):
        _refuse("invalid_selection")
    if len(segment) > 1 and segment[0] == "0":
        _refuse("invalid_selection")
    # Compare decimal lengths before conversion, including hostile huge indices.
    maximum = len(parent) if adding else len(parent) - 1
    bound = str(maximum)
    if maximum < 0 or len(segment) > len(bound) or (len(segment) == len(bound) and segment > bound):
        _refuse("invalid_selection")
    return int(segment)


def _get(document, path):
    for segment in path:
        document = document[_key(document, segment)]
    return document


def _write(document, path, value, *, adding):
    if not path:
        return value
    parent = _get(document, path[:-1])
    key = _key(parent, path[-1], adding=adding)
    if adding and type(parent) is list:
        parent.insert(key, value)
    else:
        parent[key] = value
    return document


def _remove(document, path):
    if not path:
        _refuse("invalid_selection")
    parent = _get(document, path[:-1])
    del parent[_key(parent, path[-1])]


def _equal(left, right):
    if type(left) in (int, float) and type(right) in (int, float):
        return left == right
    if type(left) is not type(right):
        return False
    if type(left) is dict:
        return left.keys() == right.keys() and all(_equal(left[key], right[key]) for key in left)
    if type(left) is list:
        return len(left) == len(right) and all(_equal(a, b) for a, b in zip(left, right))
    return left == right


def apply_patch(document, operations):
    """Return a complete detached JSON document after ordered supplied edits.

    Validate the whole combined request, including ignored members and later
    values, before transforming. Each intermediate tagged result is bounded;
    failures expose no revised document and never mutate either caller operand.
    Root removal is refused because this API must return a JSON document.
    """
    request = decode_json(_encode({"document": document, "operations": operations}), limits=_LIMITS)
    parsed = _operations(request["operations"])
    result = request["document"]
    for op, path, source, value in parsed:
        if op == "test":
            if not _equal(_get(result, path), value):
                _refuse("invalid_selection")
            continue
        if op == "remove":
            _remove(result, path)
        elif op in ("add", "replace"):
            result = _write(result, path, value, adding=op == "add")
        else:
            value = _get(result, source)
            if op == "move":
                if len(path) > len(source) and path[:len(source)] == source:
                    _refuse("invalid_selection")
                if source == path:
                    continue
                _remove(result, source)
            else:
                value = deepcopy(value)
            # RFC move resolves its destination against the post-removal document.
            result = _write(result, path, value, adding=True)
        _encode({"kind": "json", "value": result})
    _encode({"kind": "json", "value": result})
    return result


def patch_definition(code):
    """Build a detached pure leaf; Runtime owns publication and provenance."""
    code = detached(code)
    validate_record("Code", code, "invalid_declaration")
    code["entrypoint"] = "execute_patch"
    generic = {"type": "object", "required": ["kind", "value"],
               "additionalProperties": False,
               "properties": {"kind": {"const": "json"}, "value": {}}}
    return detached({
        "ports": [
            {"id": key, "direction": "in", "mode": "value", "cardinality": "one", "type": generic}
            for key in ("input", "operations")
        ] + [
            {"id": "run", "direction": "in", "mode": "action", "cardinality": "one",
             "type": {"type": "null"}},
            {"id": "value", "direction": "out", "mode": "value", "cardinality": "one", "type": generic}],
        "defaults": {},
        "state": {"schema": {"type": "object", "additionalProperties": False}, "initial": {}},
        "execution": {"behavior": "pure", "effects": []},
        "implementation": {"kind": "python", "code": code},
    })


def execute_patch(context, inputs):
    """Consume input Observations; return one complete generic tagged JSON value."""
    return {"value": {"kind": "json", "value": apply_patch(
        inputs["input"]["value"]["value"], inputs["operations"]["value"]["value"])}}
