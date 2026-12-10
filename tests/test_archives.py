"""Archive byte oracles and real temporary-workspace File publication checks."""

import base64
from contextlib import closing
from hashlib import sha256
from io import BytesIO
from itertools import repeat
import os
from pathlib import Path
import sqlite3
import stat
import struct
import warnings
import zipfile
import zlib

import pytest

from plaina.archives import (Archive, ArchiveError, Limits, PublicationError, archive_definition,
                             decode_text, export_archive, list_members, open_archive,
                             publish_text, read_archive, select_members)
from plaina.runtime import open_workspace
import plaina.archives as archive_module
from test_runtime import EMPTY_STATE, TEXT, add, binding, edit, port, put, saved, submit


def zipped(entries, *, compression=zipfile.ZIP_STORED):
    stream = BytesIO()
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", UserWarning)
        with zipfile.ZipFile(stream, "w", compression=compression) as archive:
            for name, body in entries:
                if isinstance(name, str):
                    info = zipfile.ZipInfo(name)
                    # Preserve hostile names rather than Windows ZipInfo's
                    # convenience conversion of backslashes to separators.
                    info.filename = info.orig_filename = name
                    info.compress_type = compression
                    name = info
                archive.writestr(name, body)
    return stream.getvalue()


def deflate_fixture(body, *, raw=None, declared_size=None, declared_crc=None, good_first=False):
    """Small literal DEFLATE block with independently authored ZIP records."""
    assert len(body) <= 8192
    if raw is None:
        raw = b"\x01" + struct.pack("<HH", len(body), len(body) ^ 0xffff) + body
    size = len(body) if declared_size is None else declared_size
    crc = zlib.crc32(body) if declared_crc is None else declared_crc
    entries = [(b"bad.txt", raw, size, crc)]
    if good_first:
        entries.insert(0, (b"good.txt", b"\x01\x04\x00\xfb\xffgood", 4, zlib.crc32(b"good")))
    local, directory = bytearray(), bytearray()
    for name, compressed, expanded, checksum in entries:
        offset = len(local)
        local.extend(struct.pack("<4s5H3I2H", b"PK\x03\x04", 20, 0, 8, 0, 0,
                                 checksum, len(compressed), expanded, len(name), 0))
        local.extend(name + compressed)
        directory.extend(struct.pack("<4s6H3I5H2I", b"PK\x01\x02", 20, 20, 0, 8, 0, 0,
                                     checksum, len(compressed), expanded, len(name), 0, 0, 0, 0,
                                     (stat.S_IFREG | 0o600) << 16, offset))
        directory.extend(name)
    return bytes(local + directory + struct.pack("<4s4H2IH", b"PK\x05\x06", 0, 0,
                 len(entries), len(entries), len(directory), len(local), 0))


def raw_member(data, name="bad.txt"):
    """Read the raw range only; ZipExtFile is deliberately not the inflate oracle."""
    with zipfile.ZipFile(BytesIO(data)) as archive:
        info = archive.getinfo(name)
        name_bytes, extra_bytes = struct.unpack_from("<HH", data, info.header_offset + 26)
        start = info.header_offset + 30 + name_bytes + extra_bytes
        return data[start:start + info.compress_size]


def accepted(runtime, command_id, operation, args):
    receipt = runtime.invoke({"id": command_id, "op": operation, "args": args})
    assert receipt["disposition"] == "accepted", receipt
    return receipt


@pytest.fixture
def workspace(tmp_path):
    with open_workspace(tmp_path / "workspace") as runtime:
        owner = accepted(runtime, "page", "composition.create", {"name": "Research"})["refs"]["composition"]
        yield runtime, owner


def captured(runtime, owner, text, command_id="input"):
    return accepted(runtime, command_id, "file.create", {
        "owner": owner, "relative_path": command_id + ".txt", "content": text,
        "encoding": "utf-8", "immutable": True})["refs"]["capture"]


class CountedRuntime:
    """Observe dispatch without replacing validation, publication or persistence."""

    def __init__(self, runtime):
        self.runtime = runtime
        self.calls = []

    def invoke(self, command):
        self.calls.append(command)
        return self.runtime.invoke(command)


def database_records(root):
    """Read every persisted record independently, including receipts and journals."""
    with closing(sqlite3.connect(root / ".plaina/workspace.sqlite3")) as db:
        tables = [row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")]
        return {table: db.execute('SELECT * FROM "' + table.replace('"', '""') + '" ORDER BY rowid').fetchall()
                for table in tables}


def test_safe_roundtrip_independent_zipfile_crc_exact_bytes_and_selected_revision(workspace, tmp_path):
    runtime, owner = workspace
    source = tmp_path / "notes.txt"
    source.write_bytes("a😀e\u0301\r\nβeta\n".encode("utf-8"))
    file_ref = accepted(runtime, "link", "file.reference", {"owner": owner, "path": str(source)})["refs"]["file"]
    capture = accepted(runtime, "capture", "source.capture", {
        "file": file_ref, "selection": {"start": 1, "end": 4}})["refs"]["capture"]
    old_digest = sha256(source.read_bytes()).hexdigest()
    source.write_text("later", encoding="utf-8")
    second = captured(runtime, owner, "{\"β\": 1}\r\n", "json")
    exported = export_archive(runtime, [("研究/片段.txt", capture), ("record.json", second)])
    expected = {"研究/片段.txt": "😀e\u0301".encode(), "record.json": '{"β": 1}\r\n'.encode()}
    with zipfile.ZipFile(BytesIO(exported.data)) as independent:
        assert independent.namelist() == list(expected)
        assert independent.testzip() is None
        for name, body in expected.items():
            assert independent.read(name) == body
            assert independent.getinfo(name).CRC == zlib.crc32(body)
    assert exported.sources[0]["sha256"] == old_digest
    assert exported.sources[0]["selection"] == {"start": 1, "end": 4}
    assert exported.sources[0]["ref"] == capture
    assert decode_text(exported, "研究/片段.txt", selection={"start": 0, "end": 1}) == "😀"
    assert [m.name for m in select_members(exported, ["record.json", "研究/片段.txt"])] == ["record.json", "研究/片段.txt"]


def test_public_retained_base64_read_survives_external_delete(workspace, tmp_path):
    runtime, owner = workspace
    data = zipped([("β.txt", "old😀\r\n".encode())])
    path = tmp_path / "archive.zip.b64"
    path.write_bytes(base64.b64encode(data))
    file_ref = accepted(runtime, "link", "file.reference", {"owner": owner, "path": str(path)})["refs"]["file"]
    capture = accepted(runtime, "capture", "source.capture", {"file": file_ref})["refs"]["capture"]
    path.unlink()
    archive = read_archive(runtime, capture)
    assert archive.data == data
    assert archive.sha256 == sha256(data).hexdigest()
    assert archive.sources[0]["ref"] == capture
    assert archive.sources[0]["sha256"] == sha256(base64.b64encode(data)).hexdigest()
    assert decode_text(archive, "β.txt") == "old😀\r\n"


def test_public_publication_receipts_durable_bytes_and_idempotency(workspace):
    runtime, owner = workspace
    archive = open_archive(zipped([("a.txt", b"alpha\r\n"), ("研究/b.txt", "β😀".encode())]))
    receipts = publish_text(runtime, archive, ["a.txt", "研究/b.txt"], owner=owner,
                            prefix="Research/import", command_id="extract")
    assert len(receipts) == 2
    assert publish_text(runtime, archive, ["a.txt", "研究/b.txt"], owner=owner,
                        prefix="Research/import", command_id="extract") == receipts
    root = runtime.workspace.path
    assert (root / ".plaina/files/Research/import/a.txt").read_bytes() == b"alpha\r\n"
    assert (root / ".plaina/files/Research/import/研究/b.txt").read_bytes() == "β😀".encode()
    with closing(sqlite3.connect(root / ".plaina/workspace.sqlite3")) as db:
        assert db.execute("SELECT count(*) FROM source_files WHERE owned=1").fetchone()[0] == 2
    runtime.close()
    with open_workspace(root) as reopened:
        for item, expected in zip(receipts, ["alpha\r\n", "β😀"]):
            receipt = item["receipt"]
            assert receipt["disposition"] == "accepted"
            assert receipt["error"] is None
            assert reopened.inspect(receipt["refs"]["file"])["body"]["immutable"] is True
            assert reopened.read({"kind": "capture", "capture": receipt["refs"]["capture"]})["value"]["value"] == expected


@pytest.mark.parametrize("entries", [
    [("../escape.txt", b"bad")], [("/absolute", b"bad")], [("C:/drive", b"bad")],
    [("\\\\host\\share", b"bad")], [("folder\\escape", b"bad")], [("a/./b", b"bad")],
    [("a//b", b"bad")], [("a/../../escape", b"bad")], [("CON.txt", b"bad")],
    [("file:stream", b"bad")], [("trailing. ", b"bad")], [("a.txt", b"a"), ("a.txt", b"b")],
    [("a.txt", b"a"), ("A.TXT", b"b")], [("Dir/a", b"a"), ("dir/b", b"b")],
    [("a", b"a"), ("a/b", b"b")], [("é", b"a"), ("e\u0301", b"b")],
])
def test_unsafe_archives_reject_before_any_publication(workspace, entries):
    runtime, owner = workspace
    before = sorted(str(p) for p in runtime.workspace.path.rglob("*"))
    with pytest.raises(ArchiveError):
        publish_text(runtime, Archive(zipped(entries), ()), [], owner=owner,
                     prefix="import", command_id="unsafe")
    assert sorted(str(p) for p in runtime.workspace.path.rglob("*")) == before
    assert not (runtime.workspace.path.parent / "escape.txt").exists()


def test_links_special_files_nul_and_directory_payload_reject():
    for mode in [stat.S_IFLNK, stat.S_IFIFO, stat.S_IFSOCK]:
        info = zipfile.ZipInfo("link")
        info.create_system = 3
        info.external_attr = (mode | 0o777) << 16
        with pytest.raises(ArchiveError, match="links and special"):
            open_archive(zipped([(info, b"target")]))
    data = zipped([("abc", b"data")]).replace(b"abc", b"a\x00c")
    with pytest.raises(ArchiveError):
        open_archive(data)
    with pytest.raises(ArchiveError, match="directories must be empty"):
        open_archive(zipped([("folder/", b"data")]))


def test_directories_empty_archive_and_binary_library_members():
    archive = open_archive(zipped([("folder/", b""), ("folder/a.bin", b"\xff\x00")]))
    assert list_members(archive)[0] == {"name": "folder/", "directory": True, "bytes": 0, "crc32": 0}
    assert select_members(archive, ["folder/a.bin"])[0].data == b"\xff\x00"
    with pytest.raises(ArchiveError, match="UTF-8"):
        decode_text(archive, "folder/a.bin")
    assert open_archive(zipped([])).members == ()


@pytest.mark.parametrize("limit,entries", [
    (Limits(entries=1), [("a", b"a"), ("b", b"b")]),
    (Limits(member_bytes=3), [("a", b"abcd")]),
    (Limits(total_bytes=3), [("a", b"ab"), ("b", b"cd")]),
    (Limits(depth=1), [("a/b", b"a")]),
    (Limits(path_chars=3), [("abcd", b"a")]),
    (Limits(component_chars=3), [("abcd", b"a")]),
    (Limits(archive_bytes=20), []),
])
def test_each_resource_bound(limit, entries):
    with pytest.raises(ArchiveError):
        open_archive(zipped(entries), limits=limit)


def test_bomb_ratio_and_forged_directory_count_reject():
    data = zipped([("bomb.txt", b"0" * 100_000)], compression=zipfile.ZIP_DEFLATED)
    with pytest.raises(ArchiveError, match="ratio"):
        open_archive(data)
    forged = bytearray(zipped([("a", b"a"), ("b", b"b")]))
    position = forged.rfind(b"PK\x05\x06")
    struct.pack_into("<HH", forged, position + 8, 1, 1)
    with pytest.raises(ArchiveError, match="entry count"):
        open_archive(bytes(forged), limits=Limits(entries=1))


@pytest.mark.parametrize("damage", ["prefix", "missing_end", "trailing", "second_stream", "crc", "size"])
def test_complete_deflate_validation_precedes_all_file_publication(workspace, damage):
    runtime, owner = workspace
    body = b"abcdef"
    raw = b"\x01\x06\x00\xf9\xff" + body
    options = {}
    if damage == "prefix":
        options = {"declared_size": 1, "declared_crc": zlib.crc32(b"a")}
    elif damage == "missing_end":
        raw = b"\x00" + raw[1:]  # all literal bytes, but BFINAL is false
    elif damage == "trailing":
        raw += b"junk"
    elif damage == "second_stream":
        raw += b"\x01\x01\x00\xfe\xffx"
    elif damage == "crc":
        options = {"declared_crc": zlib.crc32(b"abcdeg")}
    else:
        options = {"declared_size": 7}
    data = deflate_fixture(body, raw=raw, good_first=True, **options)
    oracle = zlib.decompressobj(-15)
    assert oracle.decompress(raw_member(data)) == body
    assert oracle.eof is (damage != "missing_end")
    assert bool(oracle.unused_data) is (damage in {"trailing", "second_stream"})
    # An unrelated, unregistered destination must survive validation failure.
    foreign = runtime.workspace.path / ".plaina/files/import/foreign.txt"
    foreign.parent.mkdir(parents=True)
    foreign.write_bytes(b"keep foreign bytes\r\n")

    class CountedRuntime:
        def __init__(self):
            self.calls = []

        def invoke(self, command):
            self.calls.append(command)
            return runtime.invoke(command)

    counted = CountedRuntime()
    with closing(sqlite3.connect(runtime.workspace.path / ".plaina/workspace.sqlite3")) as db:
        before = db.execute("SELECT count(*) FROM source_files WHERE owned=1").fetchone()[0]
    with pytest.raises(ArchiveError):
        open_archive(data)
    # Check both selecting the bad member and leaving it unselected.
    for names in (["good.txt", "bad.txt"], ["good.txt"]):
        with pytest.raises(ArchiveError):
            publish_text(counted, Archive(data, ()), names, owner=owner,
                         prefix="import", command_id="invalid-deflate")
    assert counted.calls == []
    assert list(foreign.parent.iterdir()) == [foreign]
    assert foreign.read_bytes() == b"keep foreign bytes\r\n"
    with closing(sqlite3.connect(runtime.workspace.path / ".plaina/workspace.sqlite3")) as db:
        assert db.execute("SELECT count(*) FROM source_files WHERE owned=1").fetchone()[0] == before


@pytest.mark.parametrize("limits", [Limits(member_bytes=64), Limits(total_bytes=64), Limits(ratio=10)])
def test_forged_deflate_actual_output_budgets(limits):
    body = b"A" * 8192
    compressor = zlib.compressobj(wbits=-15)
    raw = compressor.compress(body) + compressor.flush()
    data = deflate_fixture(body, raw=raw, declared_size=1, declared_crc=zlib.crc32(b"A"))
    assert zlib.decompress(raw_member(data), -15) == body
    with pytest.raises(ArchiveError) as caught:
        open_archive(data, limits=limits)
    assert caught.value.code == "size_limit"


def test_forged_deflate_cumulative_output_budget():
    # The first member consumes four real bytes; the second claims only one.
    data = deflate_fixture(b"x" * 8, declared_size=1, declared_crc=zlib.crc32(b"x"), good_first=True)
    assert zlib.decompress(raw_member(data), -15) == b"x" * 8
    with pytest.raises(ArchiveError) as caught:
        open_archive(data, limits=Limits(total_bytes=10))
    assert caught.value.code == "size_limit"


@pytest.mark.parametrize("damage", ["local_crc", "local_method", "compressed_range", "descriptor"])
def test_inconsistent_local_member_records_reject(damage):
    if damage == "descriptor":
        data = bytearray(deflate_fixture(b"abcdef"))
        central = data.index(b"PK\x01\x02")
        # Declare a descriptor, but provide an incorrect complete-member CRC.
        struct.pack_into("<H", data, 6, 8)
        struct.pack_into("<H", data, central + 8, 8)
        struct.pack_into("<3I", data, 14, 0, 0, 0)
        descriptor = struct.pack("<4s3I", b"PK\x07\x08", 0, 11, 6)
        data[central:central] = descriptor
        struct.pack_into("<I", data, data.rfind(b"PK\x05\x06") + 16, central + len(descriptor))
    else:
        data = bytearray(deflate_fixture(b"abcdef"))
        if damage == "local_crc":
            struct.pack_into("<I", data, 14, 0)
        elif damage == "local_method":
            struct.pack_into("<H", data, 8, zipfile.ZIP_STORED)
        else:
            central = data.index(b"PK\x01\x02")
            struct.pack_into("<I", data, 18, 10)
            struct.pack_into("<I", data, central + 20, 10)
    with pytest.raises(ArchiveError):
        open_archive(bytes(data))


@pytest.mark.parametrize("descriptor", [False, True])
def test_complete_deflate_roundtrip_and_actual_file_readback(workspace, descriptor):
    runtime, owner = workspace
    expected = {"研究/notes.txt": "a😀e\u0301\r\nβeta\n".encode(), "empty.txt": b""}

    class Unseekable(BytesIO):
        def seek(self, *args):
            raise OSError("streaming ZIP output")

    stream = Unseekable() if descriptor else BytesIO()
    with zipfile.ZipFile(stream, "w", compression=zipfile.ZIP_DEFLATED) as writer:
        for name, body in expected.items():
            writer.writestr(name, body)
    data = stream.getvalue()
    for name, body in expected.items():
        assert zlib.decompress(raw_member(data, name), -15) == body
    archive = open_archive(data, limits=Limits(total_bytes=sum(map(len, expected.values()))))
    assert archive.data == data
    assert {member.name: member.data for member in archive.members} == expected
    receipts = publish_text(runtime, archive, list(expected), owner=owner,
                            prefix="import", command_id="complete-deflate")
    root = runtime.workspace.path
    runtime.close()
    with open_workspace(root) as reopened:
        for item in receipts:
            assert (root / ".plaina/files/import" / item["member"]).read_bytes() == expected[item["member"]]
            assert reopened.read({"kind": "capture", "capture": item["receipt"]["refs"]["capture"]})[
                "value"]["value"].encode() == expected[item["member"]]


@pytest.mark.parametrize("damage", ["stored_size", "entry_volume", "empty_prefix"])
def test_inconsistent_archive_metadata_rejects_before_publication(workspace, damage):
    runtime, owner = workspace
    data = bytearray(zipped([("a", b"data")]))
    central = data.index(b"PK\x01\x02")
    if damage == "stored_size":
        # A matching prefix CRC must not hide trailing stored member bytes.
        struct.pack_into("<I", data, central + 24, 1)
        struct.pack_into("<I", data, central + 16, zlib.crc32(b"d"))
    elif damage == "entry_volume":
        struct.pack_into("<H", data, central + 34, 1)
    else:
        data = bytearray(b"prefix" + zipped([]))
        struct.pack_into("<I", data, data.index(b"PK\x05\x06") + 16, 6)
    with pytest.raises(ArchiveError):
        publish_text(runtime, Archive(bytes(data), ()), [], owner=owner,
                     prefix="import", command_id="inconsistent")
    assert not (runtime.workspace.path / ".plaina/files/import").exists()


def test_compression_encryption_zip64_and_split_reject():
    with pytest.raises(ArchiveError, match="compression"):
        open_archive(zipped([("a", b"a")], compression=zipfile.ZIP_BZIP2))
    data = zipped([("a", b"a")])
    for offset, value in [(6, 1), (4, 1), (10, 65_535)]:
        forged = bytearray(data)
        if offset == 6:
            struct.pack_into("<H", forged, 6, value)
            struct.pack_into("<H", forged, forged.index(b"PK\x01\x02") + 8, value)
        else:
            struct.pack_into("<H", forged, forged.rfind(b"PK\x05\x06") + offset, value)
        with pytest.raises(ArchiveError):
            open_archive(bytes(forged))
    stream = BytesIO()
    with zipfile.ZipFile(stream, "w") as archive:
        with archive.open("forced64", "w", force_zip64=True) as member:
            member.write(b"data")
    with pytest.raises(ArchiveError):
        open_archive(stream.getvalue())


@pytest.mark.parametrize("damage", ["crc", "truncated_body", "truncated_directory", "garbage", "offset", "local_name"])
def test_corrupt_archive_rejects_all_members_even_if_bad_member_unselected(workspace, damage):
    runtime, owner = workspace
    data = zipped([("good", b"hello"), ("bad", b"original")])
    if damage == "crc":
        data = data.replace(b"original", b"modified")
    elif damage == "truncated_body":
        position = data.index(b"original")
        data = data[:position] + data[position + 3:]
    elif damage == "truncated_directory":
        data = data[:-5]
    elif damage == "garbage":
        data += b"junk"
    elif damage == "offset":
        forged = bytearray(data)
        struct.pack_into("<I", forged, data.rfind(b"PK\x05\x06") + 16, 0)
        data = bytes(forged)
    else:
        data = data.replace(b"good", b"evil", 1)
    with pytest.raises(ArchiveError):
        publish_text(runtime, Archive(data, ()), ["good"], owner=owner,
                     prefix="import", command_id="corrupt")
    assert not (runtime.workspace.path / ".plaina/files/import/good").exists()


@pytest.mark.parametrize("selection", [{"start": True, "end": 1}, {"start": -1, "end": 1},
                                       {"start": 0, "end": 99}, {"start": 2, "end": 1},
                                       {"start": 0.0, "end": 1}])
def test_codepoint_selection_validation(selection):
    archive = open_archive(zipped([("a", "😀e\u0301".encode())]))
    with pytest.raises(ArchiveError, match="code-point"):
        decode_text(archive, "a", selection=selection)


def test_bounded_iterables_invalid_selections_export_paths_and_bytes(workspace):
    runtime, owner = workspace
    capture = captured(runtime, owner, "alpha")
    archive = open_archive(zipped([("a", b"a")]))
    for names in [["missing"], ["a", "a"], repeat("a")]:
        with pytest.raises(ArchiveError):
            select_members(archive, names)
    with pytest.raises(ArchiveError, match="Too many"):
        export_archive(runtime, repeat(("a", capture)), limits=Limits(entries=2))
    with pytest.raises(ArchiveError, match="relative"):
        export_archive(runtime, [("../escape", capture)])
    with pytest.raises(ArchiveError, match="byte limit"):
        export_archive(runtime, [("a", capture)], limits=Limits(member_bytes=4))


@pytest.mark.parametrize("text", ["not base64", "UEs=\n", "UEt=", "", "😀"])
def test_unsupported_or_malformed_capture_transport(workspace, text):
    runtime, owner = workspace
    capture = captured(runtime, owner, text)
    with pytest.raises(ArchiveError):
        read_archive(runtime, capture)


def test_validation_of_all_selected_text_and_targets_precedes_publication(workspace):
    runtime, owner = workspace
    archive = open_archive(zipped([("a.txt", b"good"), ("b.bin", b"\xff")]))
    with pytest.raises(ArchiveError, match="UTF-8"):
        publish_text(runtime, archive, ["a.txt", "b.bin"], owner=owner, prefix="import", command_id="extract")
    assert not (runtime.workspace.path / ".plaina/files/import/a.txt").exists()
    with pytest.raises(ArchiveError):
        publish_text(runtime, archive, ["a.txt"], owner=owner, prefix="../outside", command_id="extract")


@pytest.mark.parametrize("component", [
    "\U0001f9ed" * 128, "CON .txt", "cOnIn$.txt", "CoNoUt$",
    "com\u00b9.txt", "COM\u00b2.log", "Com\u00b3.txt",
    "LpT\u00b9.txt", "lpt\u00b2.log", "LPT\u00b3.txt",
])
@pytest.mark.parametrize("location", ["member", "prefix"])
def test_invalid_native_destination_preflight_dispatches_nothing(workspace, component, location):
    runtime, owner = workspace
    root = runtime.workspace.path
    retained = captured(runtime, owner, "retained\r\n\U0001f9ed", "keep")
    prefix = "import/" + component + "/nested" if location == "prefix" else "import"
    names = ["first.txt", "folder/" + component + "/later.txt" if location == "member" else "later.txt"]
    # Author the ZIP independently of the product's exporter and validator.
    data = zipped([(names[0], b"first\r\n"), (names[1], b"later")])
    counted = CountedRuntime(runtime)
    before = database_records(root)
    assert {"receipts", "source_files", "source_captures", "source_results", "source_pending"} <= before.keys()
    with pytest.raises(ArchiveError) as caught:
        publish_text(counted, Archive(data, ()), names, owner=owner,
                     prefix=prefix, command_id="preflight")
    assert caught.value.code == "unsafe_path"
    assert not isinstance(caught.value, PublicationError)
    assert counted.calls == []
    assert database_records(root) == before
    assert list((root / ".plaina/files").iterdir()) == [root / ".plaina/files/keep.txt"]
    runtime.close()
    with open_workspace(root) as reopened:
        assert reopened.read({"kind": "capture", "capture": retained})["value"]["value"] == "retained\r\n\U0001f9ed"
        # No command was issued: a corrected explicit import may reuse its ID.
        corrected = open_archive(zipped([("first.txt", b"first\r\n"), ("later.txt", b"later")]))
        receipts = publish_text(CountedRuntime(reopened), corrected, ["first.txt", "later.txt"],
                                owner=owner, prefix="import", command_id="preflight")
    assert [item["member"] for item in receipts] == ["first.txt", "later.txt"]
    assert [item["receipt"]["command_id"] for item in receipts] == ["preflight:0", "preflight:1"]
    with open_workspace(root) as reopened:
        for item, expected in zip(receipts, [b"first\r\n", b"later"]):
            assert item["receipt"]["disposition"] == "accepted"
            assert (root / ".plaina/files/import" / item["member"]).read_bytes() == expected
            assert reopened.read({"kind": "capture", "capture": item["receipt"]["refs"]["capture"]})[
                "value"]["value"].encode("utf-8") == expected


@pytest.mark.parametrize("name", [
    "x" * 255,
    "\u00e9" * (255 if os.name == "nt" else 127) + ("" if os.name == "nt" else "x"),
    "\U0001f9ed" * (127 if os.name == "nt" else 63) + ("x" if os.name == "nt" else "xxx"),
])
@pytest.mark.parametrize("location", ["member", "prefix"])
def test_native_component_boundary_and_one_unit_overflow_publication(workspace, name, location):
    runtime, owner = workspace
    root = runtime.workspace.path
    retained = captured(runtime, owner, "keep", "keep")
    native_units = lambda value: len(value.encode("utf-16-le")) // 2 if os.name == "nt" else len(os.fsencode(value))
    assert native_units(name) == 255
    assert native_units(name + "x") == 256
    names = ["first.txt", name if location == "member" else "later.txt"]
    prefix = name if location == "prefix" else "import"
    invalid_names = [names[0], name + "x"] if location == "member" else names
    invalid_prefix = name + "x" if location == "prefix" else prefix
    counted = CountedRuntime(runtime)
    before = database_records(root)
    with pytest.raises(ArchiveError) as caught:
        publish_text(counted, Archive(zipped([(n, b"text") for n in invalid_names]), ()), invalid_names,
                     owner=owner, prefix=invalid_prefix, command_id="boundary")
    assert caught.value.code == "unsafe_path"
    assert counted.calls == []
    assert database_records(root) == before
    assert not (root / ".plaina/files" / prefix / names[0]).exists()
    runtime.close()
    with open_workspace(root) as reopened:
        assert reopened.read({"kind": "capture", "capture": retained})["value"]["value"] == "keep"
        expected = [b"first\r\n", b"\xce\xb2\xf0\x9f\xa7\xad\n"]
        archive = open_archive(zipped(list(zip(names, expected))))
        counted = CountedRuntime(reopened)
        receipts = publish_text(counted, archive, names, owner=owner, prefix=prefix, command_id="boundary")
        assert [command["id"] for command in counted.calls] == ["boundary:0", "boundary:1"]
        assert [item["member"] for item in receipts] == names
        assert [item["receipt"]["disposition"] for item in receipts] == ["accepted", "accepted"]
    with open_workspace(root) as reopened:
        for item, body in zip(receipts, expected):
            assert (root / ".plaina/files" / prefix / item["member"]).read_bytes() == body
            assert reopened.read({"kind": "capture", "capture": item["receipt"]["refs"]["capture"]})[
                "value"]["value"].encode("utf-8") == body


def test_combined_relative_destination_limit_precedes_dispatch(workspace):
    runtime, owner = workspace
    root = runtime.workspace.path
    names = ["first.txt", "/".join(["x" * 210] * 4)]
    prefix = "p" * 200
    assert len(names[1]) <= 1024 < len(prefix + "/" + names[1])
    counted = CountedRuntime(runtime)
    before = database_records(root)
    archive = open_archive(zipped([(name, b"text") for name in names]))
    with pytest.raises(ArchiveError) as caught:
        publish_text(counted, archive, names, owner=owner, prefix=prefix, command_id="relative-limit")
    assert caught.value.code == "unsafe_path"
    assert counted.calls == []
    assert database_records(root) == before
    assert not (root / ".plaina/files" / prefix).exists()


def test_partial_publication_retains_each_receipt_and_no_rollback(workspace):
    runtime, owner = workspace
    accepted(runtime, "existing", "file.create", {"owner": owner, "relative_path": "import/b.txt",
        "content": "existing", "encoding": "utf-8", "immutable": True})
    archive = open_archive(zipped([("a.txt", b"new"), ("b.txt", b"replace")]))
    with pytest.raises(PublicationError) as caught:
        publish_text(runtime, archive, ["a.txt", "b.txt"], owner=owner, prefix="import", command_id="extract")
    error = caught.value
    assert not error.unknown
    assert error.member == "b.txt"
    assert [r["receipt"]["disposition"] for r in error.receipts] == ["accepted", "rejected"]
    assert (runtime.workspace.path / ".plaina/files/import/a.txt").read_bytes() == b"new"
    assert (runtime.workspace.path / ".plaina/files/import/b.txt").read_bytes() == b"existing"


def test_lost_publication_ack_preserves_prior_receipts_and_unknown(workspace):
    runtime, owner = workspace
    archive = open_archive(zipped([("a", b"first"), ("b", b"second")]))

    class LostAcknowledgement:
        def __init__(self):
            self.count = 0

        def invoke(self, command):
            receipt = runtime.invoke(command)
            self.count += 1
            if self.count == 2:
                raise OSError("simulated lost acknowledgement after real publication")
            return receipt

    with pytest.raises(PublicationError) as caught:
        publish_text(LostAcknowledgement(), archive, ["a", "b"], owner=owner, prefix="import", command_id="extract")
    assert caught.value.unknown
    assert len(caught.value.receipts) == 1
    assert (runtime.workspace.path / ".plaina/files/import/b").read_bytes() == b"second"
    assert len(publish_text(runtime, archive, ["a", "b"], owner=owner,
                            prefix="import", command_id="extract")) == 2


@pytest.mark.parametrize("operation", ["text", "list"])
def test_installed_public_read_leaf_source_artifact_capture_and_reopen(workspace, operation):
    runtime, owner = workspace
    artifact = runtime.describe()["artifact_sha256"]
    assert artifact is not None, "Install the assembled pinned wheel; source-only tests cannot prove artifact binding"
    module_path = Path(archive_module.__file__).resolve()
    source = module_path.read_bytes()
    assert source == (Path(__file__).resolve().parents[1] / "src/plaina/archives.py").read_bytes(), \
        "Installed archive implementation must match this candidate"
    code_file = accepted(runtime, "code-file", "file.reference", {"owner": owner, "path": str(module_path)})["refs"]["file"]
    code_capture = accepted(runtime, "code-capture", "source.capture", {"file": code_file})["refs"]["capture"]
    code = {"source": code_capture, "sha256": sha256(source).hexdigest(),
            "entrypoint": "execute_" + operation, "artifact_sha256": artifact}
    data = zipped([("note.txt", "alpha😀\r\n".encode())])
    capture = captured(runtime, owner, base64.b64encode(data).decode())
    body = archive_definition(code, operation)
    definition = accepted(runtime, "definition", "definition.put", {"body": body})["refs"]["definition"]
    assert runtime.inspect(definition)["body"]["implementation"]["code"] == code
    settings = {"archive": {"kind": "capture", "value": capture}}
    if operation == "text":
        settings["member"] = {"kind": "text", "value": "note.txt"}
    snapshot = runtime.inspect(owner)
    node = accepted(runtime, "add", "graph.edit", {"composition": owner,
        "expected_revision": snapshot["body"]["graph_revision"], "edits": [{"kind": "add", "child": {
            "key": "archive", "definition": {"ref": definition, "revision": runtime.inspect(definition)["revision"]},
            "settings": settings}}]})["refs"]["archive"]
    expected = "alpha😀\r\n" if operation == "text" else [
        {"name": "note.txt", "directory": False, "bytes": 11, "crc32": zlib.crc32("alpha😀\r\n".encode())}]
    before = runtime.changes()["cursor"]
    result = runtime.evaluate({"node": node, "port": "value"})
    assert "error" not in result, result
    assert result["value"]["value"] == expected
    assert any(s["kind"] == "capture" and s["ref"] == capture for s in result["sources"])
    assert runtime.changes(before)["changes"] == []
    root = runtime.workspace.path
    runtime.close()
    with open_workspace(root) as reopened:
        assert reopened.evaluate({"node": node, "port": "value"})["value"]["value"] == expected
        assert reopened.changes(before)["changes"] == []


def test_full_entry_budget_roundtrip_and_overflow(workspace):
    runtime, owner = workspace
    capture = captured(runtime, owner, "retained\r\n")
    archive = export_archive(runtime, [(f"notes/{index}.txt", capture) for index in range(128)])
    with zipfile.ZipFile(BytesIO(archive.data)) as independent:
        assert len(independent.infolist()) == 128
        assert sum(info.file_size for info in independent.infolist()) == 1280
        assert independent.testzip() is None
        assert independent.read("notes/127.txt") == b"retained\r\n"
    with pytest.raises(ArchiveError, match="entry count"):
        open_archive(zipped([(str(index), b"a") for index in range(129)]))


def test_read_leaf_reports_actionable_transport_error(workspace):
    runtime, owner = workspace
    capture = captured(runtime, owner, "not base64")
    from plaina.archives import execute_text
    from plaina.api import ApiError
    from types import SimpleNamespace

    with pytest.raises(ApiError) as caught:
        execute_text(SimpleNamespace(runtime=runtime), {
            "archive": {"value": {"kind": "capture", "value": capture}},
            "member": {"value": {"kind": "text", "value": "a"}}})
    assert caught.value.error["code"] == "unsupported_operation"
    assert "base64" in caught.value.error["message"]


def export_code(runtime, owner):
    """Bind actual candidate module bytes through public File capture commands."""
    artifact = runtime.describe()["artifact_sha256"]
    assert artifact is not None, "Export tests require the installed candidate wheel"
    path = Path(archive_module.__file__).resolve()
    source = path.read_bytes()
    assert source == (Path(__file__).resolve().parents[1] / "src/plaina/archives.py").read_bytes()
    file = accepted(runtime, "export-code-file", "file.reference", {
        "owner": owner, "path": str(path)})["refs"]["file"]
    capture = accepted(runtime, "export-code-capture", "source.capture", {"file": file})["refs"]["capture"]
    return {"source": capture, "sha256": sha256(source).hexdigest(),
            "entrypoint": "execute_export", "artifact_sha256": artifact}


def retained_leaf(runtime, owner, source, ports, command_id, *, entrypoint="execute", explicit=False):
    capture = captured(runtime, owner, source, command_id)
    return put(runtime, {"ports": ports, "defaults": {}, "state": EMPTY_STATE,
        "execution": {"behavior": "explicit" if explicit else "pure",
                      "effects": ["local_commit"] if explicit else []},
        "implementation": {"kind": "python", "code": {"source": capture,
            "sha256": sha256(source.encode("utf-8")).hexdigest(), "entrypoint": entrypoint,
            "artifact_sha256": runtime.describe()["artifact_sha256"]}}})


def request_leaf(runtime, owner, selections, schema, command_id):
    return retained_leaf(runtime, owner,
        'def execute(context, inputs):\n    return {"value": ' +
        repr({"kind": "json", "value": selections}) + '}\n',
        [port("value", schema=schema)], command_id)


def export_pipeline(runtime, owner, selections, sink):
    body = archive_definition(export_code(runtime, owner), "export")
    assert body["state"] == EMPTY_STATE
    assert body["execution"] == {"behavior": "read", "effects": ["local_read"]}
    assert [(p["id"], p["direction"], p["mode"], p["cardinality"]) for p in body["ports"]] == [
        ("run", "in", "action", "one"), ("selections", "in", "value", "one"),
        ("value", "out", "value", "one")]
    assert body["ports"][2]["type"] == TEXT
    schema = body["ports"][1]["type"]
    exporter = put(runtime, body)
    assert runtime.inspect(exporter["ref"])["body"] == body
    request = request_leaf(runtime, owner, selections, schema, "request-code")
    source = '''from pathlib import Path

def consume(context, inputs):
    return {"value": inputs["input"]}

def write(context, inputs):
    settings = context.runtime.inspect(context.instance)["body"]["settings"]
    Path(settings["sink"]).write_bytes(inputs["input"]["value"]["value"].encode("ascii"))
    with Path(settings["sink"] + ".effects").open("ab") as stream:
        stream.write(b"x")
    return {"value": inputs["input"]}
'''
    consumer = retained_leaf(runtime, owner, source,
        [port("input", "in"), port("value")], "consumer-code", entrypoint="consume")
    writer = retained_leaf(runtime, owner, source,
        [port("run", "in", action=True), port("input", "in"), port("value")],
        "sink-code", entrypoint="write", explicit=True)
    refs = edit(runtime, owner, [add("request", request), add("export", exporter),
        add("consumer", consumer), add("sink", writer, {"sink": str(sink)})])["refs"]
    edit(runtime, owner, [binding(("request", "value"), ("export", "selections")),
        binding(("export", "value"), ("consumer", "input")),
        binding(("consumer", "value"), ("sink", "input"))])
    return refs, schema


def change_request(runtime, owner, selections, schema, command_id):
    definition = request_leaf(runtime, owner, selections, schema, command_id)
    edit(runtime, owner, [{"kind": "adopt", "child": "request", "definition": definition}])


def assert_zip_text(text, expected):
    """Independent transport, ordering, metadata, content and checksum oracle."""
    if isinstance(text, bytes):
        text = text.decode("ascii")
    data = base64.b64decode(text, validate=True)
    assert base64.b64encode(data).decode("ascii") == text
    with zipfile.ZipFile(BytesIO(data)) as archive:
        assert archive.namelist() == [name for name, _ in expected]
        assert archive.testzip() is None
        for info, (name, body) in zip(archive.infolist(), expected):
            assert info.filename == name
            assert archive.read(info) == body
            assert info.CRC == zlib.crc32(body)
            assert info.file_size == len(body)
            assert info.date_time == (1980, 1, 1, 0, 0, 0)
            assert info.compress_type == zipfile.ZIP_STORED
    return data


def execution_records(root):
    with closing(sqlite3.connect(root / ".plaina/workspace.sqlite3")) as db:
        return (db.execute("SELECT * FROM objects WHERE kind='execution' ORDER BY id").fetchall(),
                db.execute("SELECT * FROM executions ORDER BY id").fetchall())


def test_export_node_composes_retained_selections_to_text_sink_and_preserves_saved_work(workspace, tmp_path):
    runtime, owner = workspace
    root = runtime.workspace.path
    original = "a\U0001f600e\u0301\r\n\u03b2eta\n".encode("utf-8")
    path = tmp_path / "original.txt"
    path.write_bytes(original)
    file = accepted(runtime, "original", "file.reference", {"owner": owner, "path": str(path)})["refs"]["file"]
    whole = accepted(runtime, "whole", "source.capture", {"file": file})["refs"]["capture"]
    selected = accepted(runtime, "selected", "source.capture", {
        "file": file, "selection": {"start": 1, "end": 4}})["refs"]["capture"]
    empty = captured(runtime, owner, "", "empty")
    path.write_bytes(b"changed external original")
    path.unlink()
    selections = [{"name": "\u7814\u7a76/whole.txt", "capture": whole},
                  {"name": "empty.txt", "capture": empty},
                  {"name": "\u7247\u6bb5.txt", "capture": selected},
                  {"name": "again.txt", "capture": whole}]
    expected = [("\u7814\u7a76/whole.txt", original), ("empty.txt", b""),
                ("\u7247\u6bb5.txt", "\U0001f600e\u0301".encode("utf-8")), ("again.txt", original)]
    sink = tmp_path / "export.zip.b64"
    sink.write_bytes(b"sink sentinel\r\n")
    before = execution_records(root)
    refs, schema = export_pipeline(runtime, owner, selections, sink)
    assert execution_records(root) == before == ([], [])
    records = database_records(root)
    result = runtime.evaluate({"node": refs["consumer"], "port": "value"})
    assert "error" not in result, result
    assert_zip_text(result["value"]["value"], expected)
    # Runtime Observations preserve first-use order and deduplicate repeated sources.
    sources = [source for source in result["sources"] if source["kind"] == "capture"]
    assert [source["ref"] for source in sources] == [whole, empty, selected]
    for source, capture, digest in zip(sources, [whole, empty, selected],
                                     [sha256(original).hexdigest(), sha256(b"").hexdigest(),
                                      sha256(original).hexdigest()]):
        assert source == {"kind": "capture", "ref": capture, "revision": digest,
                          "sha256": digest, "encoding": "utf-8",
                          **({"selection": {"start": 1, "end": 4}} if capture == selected else {})}
    assert database_records(root) == records
    assert sink.read_bytes() == b"sink sentinel\r\n"
    assert not Path(str(sink) + ".effects").exists()
    # A read node also supports an explicit run to retain its output as evidence.
    archive_receipt = submit(runtime, refs["export"], "save-export")
    old = saved(runtime, archive_receipt)
    assert old["value"] == result["value"]
    assert old["sources"] == [s for s in result["sources"]
                              if s != {"kind": "definition", **runtime.inspect(refs["consumer"])["body"]["definition"]}]
    assert sink.read_bytes() == b"sink sentinel\r\n"
    receipt = submit(runtime, refs["sink"], "write-export")
    assert saved(runtime, receipt)["value"] == result["value"]
    assert sink.read_bytes() == result["value"]["value"].encode("ascii")
    assert_zip_text(sink.read_bytes(), expected)
    assert Path(str(sink) + ".effects").read_bytes() == b"x"
    sink_saved = saved(runtime, receipt)
    before = execution_records(root)
    change_request(runtime, owner, [{"name": "only.txt", "capture": selected}], schema, "new-request")
    assert execution_records(root) == before
    assert sink.read_bytes() == result["value"]["value"].encode("ascii")
    runtime.close()
    with open_workspace(root) as reopened:
        assert saved(reopened, archive_receipt) == old
        assert saved(reopened, receipt) == sink_saved
        current = reopened.evaluate({"node": refs["consumer"], "port": "value"})
        assert_zip_text(current["value"]["value"], [("only.txt", "\U0001f600e\u0301".encode("utf-8"))])
        assert [s["ref"] for s in current["sources"] if s["kind"] == "capture"] == [selected]
        fresh = submit(reopened, refs["export"], "save-new-export")
        assert saved(reopened, fresh)["value"] == current["value"]
        assert saved(reopened, archive_receipt) == old
        assert submit(reopened, refs["sink"], "write-export") == receipt
        assert saved(reopened, receipt) == sink_saved
        assert sink.read_bytes() == result["value"]["value"].encode("ascii")
        assert Path(str(sink) + ".effects").read_bytes() == b"x"


@pytest.mark.parametrize("damage,code", [
    ("later_path", "invalid_command"), ("collision", "invalid_command"),
    ("foreign", "missing_reference"), ("missing", "capture_missing"),
])
def test_export_node_rejects_invalid_later_selection_without_sink_or_publication(workspace, tmp_path, damage, code):
    runtime, owner = workspace
    root = runtime.workspace.path
    capture = captured(runtime, owner, "retained\r\n", "retained")
    later = {"name": "later.txt", "capture": capture}
    if damage == "later_path":
        later["name"] = "../escape.txt"
    elif damage == "collision":
        later["name"] = "FIRST.TXT"
    elif damage == "foreign":
        later["capture"] = {**capture, "workspace": "another-workspace"}
    else:
        later["capture"] = {**capture, "object": "missing-capture"}
    sink = tmp_path / "sink.b64"
    sink.write_bytes(b"sentinel")
    refs, schema = export_pipeline(runtime, owner, [{"name": "first.txt", "capture": capture}, later], sink)
    before = database_records(root)
    result = runtime.evaluate({"node": refs["consumer"], "port": "value"})
    assert set(result) == {"error"}
    assert result["error"]["code"] == code
    assert database_records(root) == before
    rejected = runtime.invoke({"id": "write-invalid", "op": "execution.submit", "args": {
        "target": {"node": refs["sink"], "port": "run"},
        "expected_definition": runtime.inspect(refs["sink"])["body"]["definition"]["revision"],
        "inputs": {}, "parent": None}})
    assert rejected["disposition"] == "rejected"
    assert rejected["error"]["code"] == code
    assert execution_records(root) == ([], [])
    assert sink.read_bytes() == b"sentinel"
    assert not Path(str(sink) + ".effects").exists()
    assert database_records(root)["source_files"] == before["source_files"]
    assert database_records(root)["source_pending"] == before["source_pending"]
    change_request(runtime, owner, [], schema, "corrected-request")
    receipt = submit(runtime, refs["sink"], "write-corrected")
    assert_zip_text(saved(runtime, receipt)["value"]["value"], [])
    assert_zip_text(sink.read_bytes(), [])
    assert Path(str(sink) + ".effects").read_bytes() == b"x"


@pytest.mark.parametrize("damage", ["not_array", "extra_field", "missing_name", "missing_capture",
                                    "bad_ref", "extra_ref_field", "wrong_tag", "too_many",
                                    "later_path", "collision"])
def test_export_preflights_complete_request_before_any_retained_read(workspace, damage):
    from types import SimpleNamespace
    from plaina.api import ApiError
    from plaina.archives import execute_export

    runtime, owner = workspace
    capture = captured(runtime, owner, "valid first")
    later = {"name": "later.txt", "capture": capture}
    selections = [{"name": "first.txt", "capture": capture}, later]
    request = {"kind": "json", "value": selections}
    if damage == "not_array":
        request["value"] = {}
    elif damage == "extra_field":
        later["selection"] = {"start": 0, "end": 1}
    elif damage == "missing_name":
        del later["name"]
    elif damage == "missing_capture":
        del later["capture"]
    elif damage == "bad_ref":
        later["capture"] = {"workspace": capture["workspace"], "object": 7}
    elif damage == "extra_ref_field":
        later["capture"] = {**capture, "selection": {"start": 0, "end": 1}}
    elif damage == "wrong_tag":
        request["kind"] = "text"
    elif damage == "later_path":
        later["name"] = "../escape"
    elif damage == "collision":
        later["name"] = "FIRST.TXT"
    else:
        request["value"] = [{"name": f"{i}.txt", "capture": capture} for i in range(129)]

    class ReadCounter:
        def __init__(self):
            self.reads = []

        def read(self, request):
            self.reads.append(request)
            return runtime.read(request)

    counted = ReadCounter()
    before = database_records(runtime.workspace.path)
    with pytest.raises(ApiError) as caught:
        execute_export(SimpleNamespace(runtime=counted), {"selections": {"value": request, "sources": []}})
    assert caught.value.error["code"] == ("invalid_command" if damage in {"later_path", "collision"}
                                          else "invalid_selection")
    assert counted.reads == []
    assert database_records(runtime.workspace.path) == before


@pytest.mark.parametrize("size", [790_000, 400_000, 600_000])
def test_export_raw_base64_and_cumulative_observation_budgets_fail_without_sink_effect(workspace, tmp_path, size):
    runtime, owner = workspace
    root = runtime.workspace.path
    path = tmp_path / "large.txt"
    path.write_bytes(b"x" * size)
    file = accepted(runtime, "large-file", "file.reference", {"owner": owner, "path": str(path)})["refs"]["file"]
    capture = accepted(runtime, "large-capture", "source.capture", {"file": file})["refs"]["capture"]
    path.unlink()
    # Independent raw ZIP size establishes which budget, rather than source size,
    # prevents this graph's result. Stored ZIP payload has no compressibility trick.
    names = ["large.txt", "again.txt"] if size == 600_000 else ["large.txt"]
    raw = zipped([(name, b"x" * size) for name in names])
    if size == 600_000:
        assert len(raw) > Limits().archive_bytes
    else:
        assert len(raw) < Limits().archive_bytes
        if size == 790_000:
            assert len(base64.b64encode(raw)) > 1_048_576
        else:
            assert len(base64.b64encode(raw)) < 1_048_576 < 2 * len(base64.b64encode(raw))
    sink = tmp_path / "large.zip.b64"
    sink.write_bytes(b"sentinel")
    refs, schema = export_pipeline(runtime, owner, [{"name": name, "capture": capture} for name in names], sink)
    before = database_records(root)
    if size == 400_000:
        # One output fits; resolving export plus its ordinary consumer does not.
        single = runtime.evaluate({"node": refs["export"], "port": "value"})
        assert_zip_text(single["value"]["value"], [("large.txt", b"x" * size)])
    result = runtime.evaluate({"node": refs["consumer"], "port": "value"})
    assert set(result) == {"error"}
    assert result["error"]["code"] == "size_limit"
    assert database_records(root) == before
    rejected = runtime.invoke({"id": "write-large", "op": "execution.submit", "args": {
        "target": {"node": refs["sink"], "port": "run"},
        "expected_definition": runtime.inspect(refs["sink"])["body"]["definition"]["revision"],
        "inputs": {}, "parent": None}})
    assert rejected["disposition"] == "rejected"
    assert rejected["error"]["code"] == "size_limit"
    assert execution_records(root) == ([], [])
    assert sink.read_bytes() == b"sentinel"
    assert not Path(str(sink) + ".effects").exists()
    assert database_records(root)["source_files"] == before["source_files"]
    if size == 790_000:
        failed = submit(runtime, refs["export"], "save-oversized-export")
        execution = runtime.inspect(failed["refs"]["execution"])["body"]
        assert execution["status"] == "failed"
        assert execution["outputs"] is None
        assert execution["error"]["code"] == "size_limit"
        assert saved(runtime, failed)["error"]["code"] == "execution_unsuccessful"
        assert sink.read_bytes() == b"sentinel"
        assert not Path(str(sink) + ".effects").exists()
        assert database_records(root)["source_files"] == before["source_files"]
    smaller = captured(runtime, owner, "reduced\r\n", "smaller")
    change_request(runtime, owner, [{"name": "small.txt", "capture": smaller}], schema, "smaller-request")
    receipt = submit(runtime, refs["sink"], "write-small")
    assert_zip_text(saved(runtime, receipt)["value"]["value"], [("small.txt", b"reduced\r\n")])
    assert_zip_text(sink.read_bytes(), [("small.txt", b"reduced\r\n")])
    assert Path(str(sink) + ".effects").read_bytes() == b"x"
