"""Pure inspection of a complete supplied ZIP, without filesystem authority."""

from plaina.api import ApiError, detached, validate_record
from plaina.archives import ArchiveError, Limits as ArchiveLimits, open_archive
from plaina.serialization import Limits, SerializationError, decode_json, encode_json

__all__ = ["unpack_zip", "unpack_definition", "execute_unpack"]

_LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=32768)
_ARCHIVE_LIMITS = ArchiveLimits(archive_bytes=16384, entries=32,
                              member_bytes=16384, total_bytes=16384)
_MESSAGE = "ZIP inspection rejected"
_OCTETS = {"type": "object", "required": ["kind", "value"], "additionalProperties": False,
           "properties": {"kind": {"const": "json"}, "value": {
               "type": "array", "items": {"type": "integer", "minimum": 0, "maximum": 255}}}}
_JSON = {"type": "object", "required": ["kind", "value"], "additionalProperties": False,
         "properties": {"kind": {"const": "json"}, "value": {}}}


def _copy(value):
    try:
        return decode_json(encode_json(value, limits=_LIMITS), limits=_LIMITS)
    except SerializationError as error:
        if error.code in {"byte_limit", "depth_limit", "value_limit", "number_limit"}:
            code = "size_limit"
        elif error.code in {"invalid_unicode", "invalid_utf8"}:
            code = "invalid_utf8"
        else:
            code = "invalid_command"
        raise ApiError(code, _MESSAGE) from None


def _octets(value):
    if type(value) is not list:
        raise ApiError("invalid_command", _MESSAGE)
    for item in value:
        if type(item) is not int or not 0 <= item <= 255:
            raise ApiError("invalid_command", _MESSAGE)
    if len(value) > 16384:
        raise ApiError("size_limit", _MESSAGE)


def unpack_zip(octets):
    """Return every validated member in archive order, preserving names/bytes.

    Both complete tagged values are detached under the public codec budgets.
    Callers must not mutate inputs during validation. No partial result escapes.
    """
    _octets(octets)
    supplied = _copy({"kind": "json", "value": octets})["value"]
    try:
        archive = open_archive(bytes(supplied), limits=_ARCHIVE_LIMITS)
    except ArchiveError as error:
        code = {"size_limit": "size_limit", "unsupported_archive": "unsupported_operation",
                "unsafe_path": "invalid_selection", "name_collision": "invalid_selection"}.get(
                    error.code, "invalid_command")
        raise ApiError(code, _MESSAGE) from None
    result = [{"name": member.name, "directory": member.directory, "octets": list(member.data)}
              for member in archive.members]
    return _copy({"kind": "json", "value": result})["value"]


def unpack_definition(code):
    """Declare an ordinary pure leaf; Runtime verifies retained source pins."""
    code = detached(code)
    validate_record("Code", code, "invalid_declaration")
    code["entrypoint"] = "execute_unpack"
    return detached({
        "ports": [
            {"id": "input", "direction": "in", "type": _OCTETS,
             "cardinality": "one", "mode": "value"},
            {"id": "run", "direction": "in", "type": {"type": "null"},
             "cardinality": "one", "mode": "action"},
            {"id": "value", "direction": "out", "type": _JSON,
             "cardinality": "one", "mode": "value"}],
        "defaults": {},
        "state": {"schema": {"type": "object", "additionalProperties": False}, "initial": {}},
        "execution": {"behavior": "pure", "effects": []},
        "implementation": {"kind": "python", "code": code}})


def execute_unpack(context, inputs):
    """Consume one Runtime observation, leaving provenance and runs to Runtime."""
    if type(inputs) is not dict or set(inputs) != {"input"}:
        raise ApiError("invalid_command", _MESSAGE)
    observation = inputs["input"]
    if (type(observation) is not dict or set(observation) != {"value", "sources"}
            or type(observation["sources"]) is not list):
        raise ApiError("invalid_command", _MESSAGE)
    value = observation["value"]
    if (type(value) is not dict or set(value) != {"kind", "value"}
            or type(value["kind"]) is not str or value["kind"] != "json"):
        raise ApiError("invalid_command", _MESSAGE)
    _octets(value["value"])
    request = _copy(inputs)
    try:
        validate_record("Observation", request["input"])
    except ApiError:
        raise ApiError("invalid_command", _MESSAGE) from None
    result = unpack_zip(request["input"]["value"]["value"])
    return _copy({"value": {"kind": "json", "value": result}})
