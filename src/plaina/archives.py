"""Bounded ZIP operators; binary helpers are a native library boundary.

Public capture transport is explicit base64 text. See docs/archives.md for
format limits, capture sources and the non-atomic File publication boundary.
"""

import base64
import binascii
from dataclasses import dataclass
from hashlib import sha256
from io import BytesIO
from itertools import islice
import re
import stat
import struct
import unicodedata
import zipfile
import zlib

from plaina.sources import SourceError, validate_owned_relative_path


class ArchiveError(ValueError):
    """A deliberate format, selection or resource refusal."""

    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class Limits:
    archive_bytes: int = 1_048_576
    entries: int = 128
    member_bytes: int = 1_048_576
    total_bytes: int = 4_194_304
    ratio: int = 100
    depth: int = 16
    path_chars: int = 1024
    component_chars: int = 255

    def __post_init__(self):
        ceilings = (1_048_576, 128, 1_048_576, 4_194_304, 100, 16, 1024, 255)
        for (name, value), ceiling in zip(vars(self).items(), ceilings):
            if type(value) is not int or not 1 <= value <= ceiling:
                raise ArchiveError("invalid_limit", f"{name} must be within 1..{ceiling}")


@dataclass(frozen=True)
class Member:
    name: str
    data: bytes
    directory: bool
    crc32: int


@dataclass(frozen=True)
class Archive:
    """Validated exact bytes and bounded members; no filesystem authority."""

    data: bytes
    members: tuple
    sources: tuple = ()

    @property
    def sha256(self):
        return sha256(self.data).hexdigest()


def _bounded(items, count, label):
    result = tuple(islice(iter(items), count + 1))
    if len(result) > count:
        raise ArchiveError("size_limit", f"Too many {label}")
    return result


def _path(name, limits, *, directory=False):
    if type(name) is not str or not name or len(name) > limits.path_chars:
        raise ArchiveError("unsafe_path", "Use a bounded portable relative ZIP name")
    try:
        name.encode("utf-8", errors="strict")
    except UnicodeError as exc:
        raise ArchiveError("unsafe_path", "ZIP name is not strict Unicode") from exc
    path = name[:-1] if directory and name.endswith("/") else name
    parts = path.split("/")
    if len(parts) > limits.depth:
        raise ArchiveError("size_limit", "ZIP path exceeds the depth limit")
    reserved = {"CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$",
                *(f"COM{i}" for i in "123456789\u00b9\u00b2\u00b3"),
                *(f"LPT{i}" for i in "123456789\u00b9\u00b2\u00b3")}
    for part in parts:
        if (not part or part in {".", ".."} or len(part) > limits.component_chars
                or part[-1] in " ." or re.search(r'[<>:"\\|?*\x00-\x1f\x7f]', part)
                or part.split(".")[0].rstrip(" ").upper() in reserved):
            raise ArchiveError("unsafe_path", "Use a bounded portable relative ZIP name")
    return parts


def _names(entries, limits):
    """Check explicit names and implicit parents without normalizing originals."""
    explicit, paths = set(), {}
    for name, directory in entries:
        parts = _path(name, limits, directory=directory)
        key = unicodedata.normalize("NFC", "/".join(parts)).casefold()
        if key in explicit:
            raise ArchiveError("name_collision", "Duplicate or case-colliding ZIP names")
        explicit.add(key)
        for index in range(1, len(parts) + 1):
            original = "/".join(parts[:index])
            folded = unicodedata.normalize("NFC", original).casefold()
            is_directory = index < len(parts) or directory
            previous = paths.get(folded)
            if previous is not None and previous != (original, is_directory):
                raise ArchiveError("name_collision", "ZIP paths collide with a file or directory")
            paths[folded] = (original, is_directory)


def _directory_count(data, limits):
    # Bound central-directory allocation before zipfile constructs ZipInfo objects.
    # ZIP64, split volumes, prefixes and trailing bytes are deliberately unsupported.
    position = data.rfind(b"PK\x05\x06", max(0, len(data) - 65_557))
    if position < 0 or position + 22 > len(data):
        raise ArchiveError("invalid_archive", "Missing or truncated ZIP directory")
    _, disk, start_disk, disk_count, count, size, offset, comment = struct.unpack_from(
        "<4s4H2LH", data, position)
    if (disk or start_disk or disk_count != count or count == 65_535
            or size == 0xffffffff or offset == 0xffffffff):
        raise ArchiveError("unsupported_archive", "ZIP64 and split/encrypted volumes are unsupported")
    if (position + 22 + comment != len(data) or offset + size != position
            or count == 0 and offset != 0):
        raise ArchiveError("invalid_archive", "ZIP directory offsets or length differ")
    if count > limits.entries:
        raise ArchiveError("size_limit", "ZIP entry count exceeds the limit")
    # Do not trust a forged EOCD count to bound zipfile's parser.
    cursor = offset
    for _ in range(count):
        if cursor + 46 > position or data[cursor:cursor + 4] != b"PK\x01\x02":
            raise ArchiveError("invalid_archive", "Malformed ZIP directory entry")
        lengths = struct.unpack_from("<3H", data, cursor + 28)
        cursor += 46 + sum(lengths)
    if cursor != position:
        raise ArchiveError("invalid_archive", "ZIP directory entry count or size differs")
    return count, offset


def _member_bytes(data, info, end, budget):
    """Validate a complete local member within its physical and output bounds."""
    header = struct.unpack_from("<4s5H3I2H", data, info.header_offset)
    signature, version, flags, compression, _, _, crc, compressed, expanded, name, extra = header
    if (signature != b"PK\x03\x04" or version > 20
            or flags != info.flag_bits or compression != info.compress_type):
        raise ArchiveError("invalid_archive", "ZIP local header differs from directory")
    expected = (info.CRC, info.compress_size, info.file_size)
    if flags & 8:
        if any(local not in (0, actual) for local, actual in zip((crc, compressed, expanded), expected)):
            raise ArchiveError("invalid_archive", "ZIP local sizes or CRC differ")
    elif (crc, compressed, expanded) != expected:
        raise ArchiveError("invalid_archive", "ZIP local sizes or CRC differ")
    begin = info.header_offset + 30 + name + extra
    stop = begin + info.compress_size
    if not begin <= stop <= end:
        raise ArchiveError("invalid_archive", "ZIP member overlaps another record")
    trailer = data[stop:end]
    if flags & 8:
        if len(trailer) == 16 and trailer[:4] == b"PK\x07\x08":
            trailer = trailer[4:]
        if len(trailer) != 12 or struct.unpack("<3I", trailer) != expected:
            raise ArchiveError("invalid_archive", "ZIP data descriptor differs")
    elif trailer:
        raise ArchiveError("invalid_archive", "Unexpected bytes after ZIP member")
    compressed_body = data[begin:stop]
    if compression == zipfile.ZIP_DEFLATED:
        # ZipExtFile truncates output to untrusted file_size before its CRC check.
        # Bound raw inflation independently and require the actual stream end.
        inflater = zlib.decompressobj(-15)
        body = inflater.decompress(compressed_body, budget + 1)
        if len(body) > budget:
            raise ArchiveError("size_limit", "ZIP actual decompressed size or ratio exceeds the limit")
        if not inflater.eof or inflater.unconsumed_tail or inflater.unused_data:
            raise ArchiveError("invalid_archive", "ZIP DEFLATE stream is incomplete or has extra data")
    else:
        body = compressed_body
    if len(body) > budget:
        raise ArchiveError("size_limit", "ZIP actual decompressed size exceeds the limit")
    if len(body) != info.file_size or zlib.crc32(body) != info.CRC:
        raise ArchiveError("invalid_archive", "ZIP complete member size or CRC differs")
    return body


def open_archive(data, *, limits=Limits()):
    """Validate all metadata, inflate within bounds and verify every member CRC.

    Nested archives remain opaque files. No member is ever extracted to a path.
    """
    if type(data) is not bytes:
        raise ArchiveError("invalid_archive", "Expected exact ZIP bytes")
    if len(data) > limits.archive_bytes:
        raise ArchiveError("size_limit", "ZIP input exceeds the byte limit")
    count, directory_offset = _directory_count(data, limits)
    try:
        with zipfile.ZipFile(BytesIO(data)) as archive:
            infos = archive.infolist()
            if len(infos) != count:
                raise ArchiveError("invalid_archive", "ZIP directory count differs")
            _names(((info.orig_filename, info.is_dir()) for info in infos), limits)
            total = 0
            for info in infos:
                mode = info.external_attr >> 16
                kind = stat.S_IFMT(mode)
                if (info.flag_bits & (1 | 64) or info.volume or info.extract_version > 20 or info.compress_type not in
                        {zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED}):
                    raise ArchiveError("unsupported_archive", "Encrypted or unsupported ZIP compression")
                if (kind not in {0, stat.S_IFREG, stat.S_IFDIR}
                        or kind != 0 and (kind == stat.S_IFDIR) != info.is_dir()):
                    raise ArchiveError("unsafe_path", "ZIP links and special files are unsupported")
                if info.orig_filename != info.filename:
                    raise ArchiveError("unsafe_path", "ZIP name contains a NUL")
                if info.is_dir() and info.file_size:
                    raise ArchiveError("invalid_archive", "ZIP directories must be empty")
                if info.compress_type == zipfile.ZIP_STORED and info.file_size != info.compress_size:
                    raise ArchiveError("invalid_archive", "Stored ZIP sizes differ")
                total += info.file_size
                if (info.file_size > limits.member_bytes or total > limits.total_bytes
                        or info.file_size > limits.ratio * max(1, info.compress_size)):
                    raise ArchiveError("size_limit", "ZIP decompressed size or ratio exceeds the limit")
            members = []
            offsets = sorted(info.header_offset for info in infos)
            if offsets and offsets[0] != 0:
                raise ArchiveError("unsupported_archive", "Prefixed ZIP archives are unsupported")
            if len(set(offsets)) != len(offsets):
                raise ArchiveError("invalid_archive", "ZIP members share a local header")
            ends = dict(zip(offsets, offsets[1:] + [directory_offset]))
            total = 0
            for info in infos:
                # Keep zipfile's local name, flags and overlap validation, but do
                # not use its size-truncated decompression as the content oracle.
                with archive.open(info):
                    pass
                budget = min(limits.member_bytes, limits.total_bytes - total,
                             limits.ratio * max(1, info.compress_size))
                body = _member_bytes(data, info, ends[info.header_offset], budget)
                total += len(body)
                members.append(Member(info.filename, body, info.is_dir(), info.CRC))
            return Archive(data, tuple(members))
    except (zipfile.BadZipFile, EOFError, zlib.error, UnicodeError, struct.error) as exc:
        raise ArchiveError("invalid_archive", "Malformed, truncated or CRC-damaged ZIP") from exc
    except NotImplementedError as exc:
        raise ArchiveError("unsupported_archive", "Unsupported ZIP member flags") from exc


def read_archive(runtime, capture, *, limits=Limits()):
    """Read strict base64 ZIP text through public read(capture); never refresh."""
    observation = runtime.read({"kind": "capture", "capture": capture})
    if "error" in observation:
        raise ArchiveError(observation["error"]["code"], observation["error"]["message"])
    value = observation["value"]
    if value["kind"] != "text" or type(value["value"]) is not str:
        raise ArchiveError("unsupported_transport", "ZIP capture must contain strict base64 text")
    text = value["value"]
    if len(text) > 4 * ((limits.archive_bytes + 2) // 3):
        raise ArchiveError("size_limit", "Base64 ZIP input exceeds the byte limit")
    try:
        data = base64.b64decode(text, validate=True)
    except (ValueError, binascii.Error) as exc:
        raise ArchiveError("unsupported_transport", "ZIP capture must contain strict base64 text") from exc
    if base64.b64encode(data).decode("ascii") != text:
        raise ArchiveError("unsupported_transport", "ZIP base64 must use canonical padding and no whitespace")
    archive = open_archive(data, limits=limits)
    return Archive(archive.data, archive.members, tuple(observation["sources"]))


def list_members(archive):
    return tuple({"name": m.name, "directory": m.directory, "bytes": len(m.data),
                  "crc32": m.crc32} for m in archive.members)


def select_members(archive, names):
    """Select exact file names in caller order; directories are not file inputs."""
    names = _bounded(names, len(archive.members), "selected members")
    members = {m.name: m for m in archive.members if not m.directory}
    if any(type(name) is not str or name not in members for name in names):
        raise ArchiveError("invalid_selection", "Select exact non-directory member names")
    if len(set(names)) != len(names):
        raise ArchiveError("invalid_selection", "Select each member once")
    return tuple(members[name] for name in names)


def decode_text(archive, name, *, selection=None):
    """Decode strict UTF-8; optional half-open Unicode code-point selection."""
    member, = select_members(archive, [name])
    return _decode_member(member, selection)


def _decode_member(member, selection):
    try:
        text = member.data.decode("utf-8", errors="strict")
    except UnicodeError as exc:
        raise ArchiveError("invalid_utf8", "Selected ZIP member is not strict UTF-8") from exc
    if selection is None:
        return text
    if (type(selection) is not dict or set(selection) != {"start", "end"}
            or any(type(selection[k]) is not int for k in selection)
            or not 0 <= selection["start"] <= selection["end"] <= len(text)):
        raise ArchiveError("invalid_selection", "Use bounded start/end code-point offsets")
    return text[selection["start"]:selection["end"]]


def export_archive(runtime, selections, *, limits=Limits()):
    """Export explicit (safe relative name, retained capture Ref) pairs to bytes.

    Public retained text is UTF-8 encoded exactly, including a capture's saved
    code-point selection. No current File reads or publication occur here.
    """
    selections = _bounded(selections, limits.entries, "export captures")
    _names(((name, False) for name, _ in selections), limits)
    output, sources, total = BytesIO(), [], 0
    with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_STORED) as archive:
        for name, capture in selections:
            observation = runtime.read({"kind": "capture", "capture": capture})
            if "error" in observation:
                raise ArchiveError(observation["error"]["code"], observation["error"]["message"])
            if observation["value"]["kind"] != "text":
                raise ArchiveError("unsupported_transport", "Export requires retained UTF-8 text")
            try:
                body = observation["value"]["value"].encode("utf-8", errors="strict")
            except UnicodeError as exc:
                raise ArchiveError("invalid_utf8", "Export requires strict UTF-8") from exc
            total += len(body)
            if len(body) > limits.member_bytes or total > min(limits.total_bytes, limits.archive_bytes):
                raise ArchiveError("size_limit", "Export exceeds the byte limit")
            info = zipfile.ZipInfo(name)
            info.external_attr = (stat.S_IFREG | 0o600) << 16
            archive.writestr(info, body)
            sources.extend(observation["sources"])
    result = open_archive(output.getvalue(), limits=limits)
    return Archive(result.data, result.members, tuple(sources))


class PublicationError(ArchiveError):
    """Prior receipts survive rejection or an unacknowledged publication attempt."""

    def __init__(self, message, receipts, member, *, unknown):
        super().__init__("publication_unknown" if unknown else "publication_rejected", message)
        self.receipts = tuple(receipts)
        self.member = member
        self.unknown = unknown


def publish_text(runtime, archive, names, *, owner, prefix, command_id):
    """Publish selected UTF-8 members via separate public file.create commands.

    Validate the entire archive, selection, target paths and UTF-8 before the
    first command. An accepted file is never rolled back after a later failure.
    """
    # Revalidate bytes so a manually constructed Archive cannot bypass checks.
    checked = open_archive(archive.data)
    selected = select_members(checked, names)
    limits = Limits()
    _path(prefix, limits)
    if type(command_id) is not str or not command_id:
        raise ArchiveError("invalid_command", "Supply an explicit publication command id")
    pending = [(m.name, prefix + "/" + m.name, _decode_member(m, None)) for m in selected]
    _names(((path, False) for _, path, _ in pending), limits)
    try:
        validate_owned_relative_path(prefix)
        for _, path, _ in pending:
            validate_owned_relative_path(path)
    except SourceError as exc:
        raise ArchiveError("unsafe_path", str(exc)) from exc
    receipts = []
    for index, (name, path, text) in enumerate(pending):
        command = {"id": f"{command_id}:{index}", "op": "file.create", "args": {
            "owner": owner, "relative_path": path, "content": text,
            "encoding": "utf-8", "immutable": True}}
        try:
            receipt = runtime.invoke(command)
        except Exception as exc:
            raise PublicationError("Publication acknowledgement unavailable; reconcile before retrying",
                                   receipts, name, unknown=True) from exc
        receipts.append({"member": name, "receipt": receipt})
        if receipt["disposition"] != "accepted":
            raise PublicationError("File publication rejected; prior receipts remain valid",
                                   receipts, name, unknown=False)
    return tuple(receipts)


def execute_text(context, inputs):
    """Ordinary read leaf: retained base64 capture + exact member -> UTF-8 text."""
    return _execute(context, inputs, "text")


def execute_list(context, inputs):
    return _execute(context, inputs, "list")


def execute_export(context, inputs):
    """Read retained text captures and return a complete canonical base64 ZIP."""
    return _execute(context, inputs, "export")


def execute_export_capture(context, inputs):
    """Export one wired retained capture under the supplied member name."""
    return _execute(context, inputs, "export_capture")


def _export_input_type():
    return {"type": "object", "required": ["kind", "value"], "additionalProperties": False,
            "properties": {"kind": {"const": "json"}, "value": {
                "type": "array", "maxItems": Limits().entries, "items": {
                    "type": "object", "required": ["name", "capture"], "additionalProperties": False,
                    "properties": {"name": {"type": "string", "minLength": 1}, "capture": {
                        "type": "object", "required": ["workspace", "object"], "additionalProperties": False,
                        "properties": {"workspace": {"type": "string", "minLength": 1},
                                       "object": {"type": "string", "minLength": 1}}}}}}}}


def _execute(context, inputs, operation):
    from plaina.api import ApiError, validate_schema

    try:
        if operation in {"export", "export_capture"}:
            if operation == "export_capture":
                selections = [(inputs["member"]["value"]["value"], inputs["capture"]["value"]["value"])]
            else:
                request = inputs["selections"]["value"]
                validate_schema(_export_input_type(), request, "invalid_selection")
                selections = [(item["name"], item["capture"]) for item in request["value"]]
            archive = export_archive(context.runtime, selections)
            value = {"kind": "text", "value": base64.b64encode(archive.data).decode("ascii")}
        else:
            archive = read_archive(context.runtime, inputs["archive"]["value"]["value"])
            if operation == "text":
                value = {"kind": "text", "value": decode_text(archive, inputs["member"]["value"]["value"])}
            else:
                value = {"kind": "json", "value": list(list_members(archive))}
        return {"value": {"value": value, "sources": list(archive.sources)}}
    except ArchiveError as exc:
        code = exc.code
        if code in {"unsupported_archive", "unsupported_transport"}:
            code = "unsupported_operation"
        elif code in {"invalid_archive", "unsafe_path", "name_collision", "invalid_limit"}:
            code = "invalid_command"
        raise ApiError(code, str(exc)) from exc


def archive_definition(code, operation="text"):
    """Declare an inspectable read leaf using caller-captured source/artifact pins."""
    if operation not in {"text", "list", "export", "export_capture"}:
        raise ArchiveError("unsupported_operation", "Archive leaf supports text, list, export or export_capture")
    if code["entrypoint"] != "execute_" + operation:
        raise ArchiveError("invalid_declaration", "Code entrypoint differs from archive operation")
    ref_type = {"type": "object", "required": ["workspace", "object"], "additionalProperties": False,
                "properties": {"workspace": {"type": "string", "minLength": 1},
                               "object": {"type": "string", "minLength": 1}}}

    def value_type(kind, payload):
        return {"type": "object", "required": ["kind", "value"], "additionalProperties": False,
                "properties": {"kind": {"const": kind}, "value": payload}}

    text_type = value_type("text", {"type": "string"})
    capture_port = "capture" if operation == "export_capture" else "archive"
    ports = [{"id": capture_port, "direction": "in", "mode": "value", "cardinality": "one",
              "type": value_type("capture", ref_type)}]
    if operation == "export":
        ports = [{"id": "run", "direction": "in", "mode": "action", "cardinality": "one",
                  "type": {"type": "null"}},
                 {"id": "selections", "direction": "in", "mode": "value", "cardinality": "one",
                  "type": _export_input_type()}]
    if operation in {"text", "export_capture"}:
        ports.append({"id": "member", "direction": "in", "mode": "value", "cardinality": "one",
                      "type": text_type})
    ports.append({"id": "value", "direction": "out", "mode": "value", "cardinality": "one",
                  "type": value_type("json", {"type": "array"}) if operation == "list" else text_type})
    if operation != "export":
        ports.append({"id": "run", "direction": "in", "mode": "action", "cardinality": "one",
                      "type": {"type": "null"}})
    return {"ports": ports, "defaults": {}, "execution": {"behavior": "read", "effects": ["local_read"]},
            "state": {"schema": {"type": "object", "additionalProperties": False}, "initial": {}},
            "implementation": {"kind": "python", "code": dict(code)}}
