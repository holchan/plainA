"""Pure, bounded ZIP packaging of ordered supplied binary members."""

from io import BytesIO
import stat
import warnings
import zipfile

from plaina.api import ApiError, detached, validate_record
from plaina.archives import ArchiveError, Limits as ArchiveLimits, open_archive
from plaina.serialization import Limits, SerializationError, decode_json, encode_json

__all__ = ["pack_zip", "pack_definition", "execute_pack"]

_LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=32768)
_ARCHIVE_LIMITS = ArchiveLimits(archive_bytes=16384, entries=32,
                              member_bytes=8192, total_bytes=8192)
_MESSAGE = "ZIP packaging rejected"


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


def _pack(entries):
    if type(entries) is not list:
        raise ApiError("invalid_command", _MESSAGE)
    if len(entries) > 32:
        raise ApiError("size_limit", _MESSAGE)
    total, container_size = 0, 22  # Empty ZIP end-of-central-directory record.
    for entry in entries:
        if type(entry) is not dict or set(entry) != {"name", "octets"}:
            raise ApiError("invalid_command", _MESSAGE)
        name, octets = entry["name"], entry["octets"]
        if (type(name) is not str or not name or type(octets) is not list
                or any(type(item) is not int or not 0 <= item <= 255 for item in octets)):
            raise ApiError("invalid_command", _MESSAGE)
        # ZipInfo truncates NULs and can translate backslashes on Windows. Refuse
        # those before construction; completed ZIP validation owns path policy.
        if "\x00" in name or "\\" in name or name.endswith("/"):
            raise ApiError("invalid_command", _MESSAGE)
        total += len(octets)
        # Stored members have 30-byte local and 46-byte directory headers,
        # each carrying the same ASCII or UTF-8 name, with no extra metadata.
        container_size += 76 + 2 * len(name.encode("utf-8")) + len(octets)
    if total > 8192 or container_size > 16384:
        raise ApiError("size_limit", _MESSAGE)

    output = BytesIO()
    # zipfile warns with the supplied name for exact duplicates. The public
    # validator below rejects them with a payload-free error instead.
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", UserWarning)
        with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_STORED,
                             allowZip64=False) as archive:
            for entry in entries:
                info = zipfile.ZipInfo(entry["name"], date_time=(1980, 1, 1, 0, 0, 0))
                info.create_system = 3
                info.external_attr = (stat.S_IFREG | 0o600) << 16
                archive.writestr(info, bytes(entry["octets"]))
    data = output.getvalue()
    if len(data) > 16384:
        raise ApiError("size_limit", _MESSAGE)
    try:
        open_archive(data, limits=_ARCHIVE_LIMITS)
    except ArchiveError as error:
        code = error.code if error.code in {"size_limit", "invalid_utf8"} else "invalid_command"
        raise ApiError(code, _MESSAGE) from None
    return list(data)


def pack_zip(entries):
    """Return a complete ZIP octet list; callers must not mutate inputs mid-call.

    Validate/detach the combined tagged request and result. No paths or captures
    are read, and no Files, publications or execution occurrences are created.
    """
    request = _copy({"kind": "json", "value": entries})
    return _copy({"kind": "json", "value": _pack(request["value"])})["value"]


def pack_definition(code):
    """Declare one ordinary pure Python leaf without loading or executing it."""
    code = detached(code)
    validate_record("Code", code, "invalid_declaration")
    code["entrypoint"] = "execute_pack"
    incoming = {"type": "object", "required": ["kind", "value"],
                "additionalProperties": False,
                "properties": {"kind": {"const": "json"}, "value": {}}}
    outgoing = {"type": "object", "required": ["kind", "value"],
                "additionalProperties": False,
                "properties": {"kind": {"const": "json"}, "value": {
                    "type": "array", "items": {"type": "integer", "minimum": 0, "maximum": 255}}}}
    return detached({
        "ports": [
            {"id": "input", "direction": "in", "type": incoming,
             "cardinality": "one", "mode": "value"},
            {"id": "run", "direction": "in", "type": {"type": "null"},
             "cardinality": "one", "mode": "action"},
            {"id": "value", "direction": "out", "type": outgoing,
             "cardinality": "one", "mode": "value"}],
        "defaults": {},
        "state": {"schema": {"type": "object", "additionalProperties": False}, "initial": {}},
        "execution": {"behavior": "pure", "effects": []},
        "implementation": {"kind": "python", "code": code}})


def execute_pack(context, inputs):
    """Runtime leaf ABI; Runtime retains resolved observations and execution."""
    request = _copy(inputs)
    if type(request) is not dict or set(request) != {"input"}:
        raise ApiError("invalid_command", _MESSAGE)
    try:
        validate_record("Observation", request["input"])
    except ApiError:
        raise ApiError("invalid_command", _MESSAGE) from None
    value = request["input"]["value"]
    if value["kind"] != "json":
        raise ApiError("invalid_command", _MESSAGE)
    return _copy({"value": {"kind": "json", "value": _pack(value["value"])}})
