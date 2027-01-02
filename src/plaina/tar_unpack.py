"""Inspect small, supplied POSIX USTAR byte arrays without extracting files."""

from io import BytesIO
import tarfile

from plaina.api import ApiError, detached, validate_record, validate_schema
from plaina.serialization import Limits, SerializationError, decode_json, encode_json
from plaina.sources import SourceError, validate_owned_relative_path

__all__ = ["unpack_tar", "unpack_definition", "execute_unpack"]

_LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=32768)
_RAW_LIMIT = 16384
_MEMBER_LIMIT = 32
_BODY_LIMIT = 8192
_MESSAGE = "USTAR inspection rejected"
_OCTETS = {"type": "object", "required": ["kind", "value"], "additionalProperties": False,
           "properties": {"kind": {"const": "json"}, "value": {
               "type": "array", "items": {"type": "integer", "minimum": 0, "maximum": 255}}}}
_JSON = {"type": "object", "required": ["kind", "value"], "additionalProperties": False,
         "properties": {"kind": {"const": "json"}, "value": {}}}


def _error(code):
    raise ApiError(code, _MESSAGE)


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
        _error("invalid_command")
    if len(value) > _RAW_LIMIT:
        _error("size_limit")
    for item in value:
        if type(item) is not int or not 0 <= item <= 255:
            _error("invalid_command")


def _string_field(field):
    """Decode one NUL-padded USTAR string field without replacement decoding."""
    marker = field.find(b"\0")
    if marker < 0:
        content = field
    else:
        content = field[:marker]
        if any(field[marker:]):
            _error("invalid_archive")
    try:
        return content.decode("utf-8", "strict")
    except UnicodeDecodeError:
        _error("invalid_utf8")


def _number(field):
    # Base-256 is a GNU extension, not ordinary POSIX octal.
    if field and field[0] & 0x80:
        _error("unsupported_archive")
    digits, marker, padding = field.partition(b"\0")
    if marker and any(byte not in (0, 32) for byte in padding):
        _error("invalid_archive")
    value = digits.strip(b" ")
    # POSIX tar writers commonly encode zero device/time fields as an all-NUL
    # field. Treat that representation as the ordinary numeric value zero.
    if not value:
        if not any(field):
            return 0
        _error("invalid_archive")
    if any(byte < 48 or byte > 55 for byte in value):
        _error("invalid_archive")
    return int(value, 8)


def _header(block):
    if block[257:263] != b"ustar\0" or block[263:265] != b"00":
        _error("unsupported_archive")

    # Decode all USTAR text metadata, including fields irrelevant to a regular
    # member, so malformed Unicode cannot be hidden in a later record.
    name = _string_field(block[0:100])
    _string_field(block[157:257])  # linkname
    _string_field(block[265:297])  # uname
    _string_field(block[297:329])  # gname
    prefix = _string_field(block[345:500])

    checksum = _number(block[148:156])
    fields = (block[100:108], block[108:116], block[116:124], block[124:136],
              block[136:148], block[329:337], block[337:345])
    mode, uid, gid, size, mtime, devmajor, devminor = map(_number, fields)
    if any(block[500:512]):
        _error("invalid_archive")
    checked = block[:148] + b" " * 8 + block[156:]
    if sum(checked) != checksum:
        _error("invalid_archive")
    flag = block[156]
    if flag not in (0, ord("0")):
        _error("unsupported_archive")
    complete_name = prefix + "/" + name if prefix else name
    try:
        validate_owned_relative_path(complete_name)
    except SourceError:
        _error("unsafe_path")
    return complete_name, size


def _lzma_alone_header(data):
    """Recognize conventional standalone LZMA framing without decompressing it."""
    if len(data) < 18 or data[0] >= 225 or data[13] != 0:
        return False
    dictionary_size = int.from_bytes(data[1:5], "little")
    return dictionary_size >= 4096 and any(
        dictionary_size in (1 << exponent, 3 << exponent) for exponent in range(11, 32))


def _preflight(data):
    if not data:
        _error("invalid_archive")
    if len(data) > _RAW_LIMIT:
        _error("size_limit")
    compression_signatures = (b"\x1f\x8b", b"\x1f\x9d", b"\x1f\xa0", b"BZh",
                               b"\xfd7zXZ\0", b"\x28\xb5\x2f\xfd", b"\x04\x22\x4d\x18",
                               b"\x02\x21\x4c\x18")
    has_ustar_header = (len(data) >= 512 and data[257:263] == b"ustar\0"
                        and data[263:265] == b"00")
    if not has_ustar_header and (data.startswith(compression_signatures) or _lzma_alone_header(data)):
        _error("unsupported_archive")
    if len(data) % 512:
        _error("invalid_archive")

    names = []
    seen = set()
    total = 0
    offset = 0
    end = len(data)
    while offset + 512 <= end:
        header = data[offset:offset + 512]
        if not any(header):
            if offset + 1024 > end or any(data[offset:offset + 1024]):
                _error("invalid_archive")
            if any(data[offset:]):
                _error("invalid_archive")
            return names
        if len(names) >= _MEMBER_LIMIT:
            _error("size_limit")
        name, size = _header(header)
        if name in seen:
            _error("unsafe_path")
        parts = name.split("/")
        if any("/".join(parts[:index]) in seen for index in range(1, len(parts))):
            _error("unsafe_path")
        if any(prior.startswith(name + "/") for prior in seen):
            _error("unsafe_path")
        seen.add(name)

        budget = _BODY_LIMIT - total
        if size > budget:
            _error("size_limit")
        body_start = offset + 512
        body_end = body_start + size
        padded_end = body_start + ((size + 511) // 512) * 512
        if body_end > end or padded_end > end:
            _error("invalid_archive")
        if any(data[body_end:padded_end]):
            _error("invalid_archive")
        total += size
        names.append((name, size, body_start))
        offset = padded_end
    _error("invalid_archive")


def _decode_members(data, metadata):
    members = []
    try:
        with tarfile.open(fileobj=BytesIO(data), mode="r:", encoding="utf-8", errors="strict") as archive:
            for expected_name, expected_size, _ in metadata:
                member = archive.next()
                if member is None or member.name != expected_name or member.size != expected_size:
                    _error("invalid_archive")
                stream = archive.extractfile(member)
                if stream is None:
                    _error("invalid_archive")
                body = stream.read(expected_size + 1)
                if len(body) != expected_size:
                    _error("invalid_archive")
                members.append({"name": expected_name, "octets": list(body)})
            if archive.next() is not None:
                _error("invalid_archive")
    except ApiError:
        raise
    except (tarfile.TarError, OSError, EOFError, ValueError):
        _error("invalid_archive")
    return members


def unpack_tar(octets):
    """Return every regular file in a small, uncompressed POSIX USTAR value."""
    _octets(octets)
    request = _copy({"kind": "json", "value": octets})
    validate_record("Value", request, "invalid_command")
    validate_schema(_OCTETS, request, "invalid_command")
    # Validate the detached value too, so a caller mutation during copying
    # cannot make bytes() coerce a boolean or integer subclass.
    _octets(request["value"])
    data = bytes(request["value"])
    metadata = _preflight(data)
    result = _decode_members(data, metadata)
    tagged = _copy({"kind": "json", "value": result})
    validate_record("Value", tagged, "invalid_result")
    validate_schema(_JSON, tagged, "invalid_result")
    return tagged["value"]


def unpack_definition(code):
    """Declare a stateless pure retained-source USTAR inspection leaf."""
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
    """Consume one validated Observation and return detached generic JSON."""
    request = _copy(inputs)
    if type(request) is not dict or set(request) != {"input"}:
        _error("invalid_command")
    try:
        validate_record("Observation", request["input"], "invalid_command")
        validate_record("Value", request["input"]["value"], "invalid_command")
        validate_schema(_OCTETS, request["input"]["value"], "invalid_command")
    except ApiError:
        _error("invalid_command")
    try:
        result = unpack_tar(request["input"]["value"]["value"])
    except ApiError as error:
        # Runtime's public Error record predates archive-specific codes. Preserve
        # the helper's precise refusal codes while mapping them to the supported
        # leaf ABI vocabulary for durable execution records.
        code = {"invalid_archive": "invalid_command", "unsafe_path": "invalid_command",
                "unsupported_archive": "unsupported_operation"}.get(
                    error.error["code"], error.error["code"])
        raise ApiError(code, _MESSAGE) from None
    output = _copy({"value": {"kind": "json", "value": result}})
    validate_record("Value", output["value"], "invalid_result")
    validate_schema(_JSON, output["value"], "invalid_result")
    return output
