"""Inspect bounded native path spelling without accessing the filesystem."""

import os

from plaina.api import ApiError, detached, validate_record
from plaina.serialization import Limits, SerializationError, decode_json, encode_json

__all__ = ["path_parts", "path_parts_definition", "execute_parts"]

_LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=16384)
_MESSAGE = "Native path inspection rejected the request"


def _reject(code):
    raise ApiError(code, _MESSAGE) from None


def _copy(value):
    try:
        return decode_json(encode_json(value, limits=_LIMITS), limits=_LIMITS)
    except SerializationError as error:
        if error.code in {"invalid_unicode", "invalid_utf8"}:
            _reject("invalid_utf8")
        if error.code in {"byte_limit", "depth_limit", "value_limit", "number_limit"}:
            _reject("size_limit")
        _reject("invalid_command")


def path_parts(path: str) -> dict[str, str | bool]:
    """Return drive/directory/name/stem/suffix/is_absolute using native semantics.

    Empty and relative paths are valid. No normalization, expansion, working
    directory resolution, File registration or native file inspection occurs.
    """
    if type(path) is not str:
        _reject("invalid_command")
    path = _copy({"path": {"kind": "text", "value": path}})["path"]["value"]
    if len(path) > 4096 or len(path.encode("utf-8")) > 16384:
        _reject("size_limit")
    if "\x00" in path:
        _reject("invalid_command")
    drive, _ = os.path.splitdrive(path)
    directory, name = os.path.split(path)
    stem, suffix = os.path.splitext(name)
    return _copy({"value": {"kind": "json", "value": {
        "drive": drive, "directory": directory, "name": name,
        "stem": stem, "suffix": suffix, "is_absolute": os.path.isabs(path),
    }}})["value"]["value"]


def path_parts_definition(code):
    """Declare an ordinary detached pure Python leaf with retained Code pins."""
    code = detached(code)
    validate_record("Code", code, "invalid_declaration")
    code["entrypoint"] = "execute_parts"

    def tagged(kind, payload):
        return {"type": "object", "required": ["kind", "value"],
                "additionalProperties": False,
                "properties": {"kind": {"const": kind}, "value": payload}}

    return detached({
        "ports": [
            {"id": "path", "direction": "in", "mode": "value", "cardinality": "one",
             "type": tagged("text", {"type": "string"})},
            {"id": "run", "direction": "in", "mode": "action", "cardinality": "one",
             "type": {"type": "null"}},
            {"id": "value", "direction": "out", "mode": "value", "cardinality": "one",
             "type": tagged("json", {})},
        ],
        "defaults": {},
        "state": {"schema": {"type": "object", "additionalProperties": False}, "initial": {}},
        "execution": {"behavior": "pure", "effects": []},
        "implementation": {"kind": "python", "code": code},
    })


def execute_parts(context, inputs):
    """Validate complete resolved Observations before inspecting their Text."""
    inputs = _copy(inputs)
    if type(inputs) is not dict or set(inputs) != {"path"}:
        _reject("invalid_command")
    try:
        validate_record("Observation", inputs["path"])
    except ApiError:
        _reject("invalid_command")
    tagged = inputs["path"]["value"]
    if tagged["kind"] != "text":
        _reject("invalid_command")
    return _copy({"value": {"kind": "json", "value": path_parts(tagged["value"])}})
