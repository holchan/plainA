"""Real native metadata, installed source, and retained workspace boundaries."""

import builtins
from contextlib import closing, contextmanager
from copy import deepcopy
from hashlib import sha256
import io
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from types import SimpleNamespace

import pytest

from plaina.api import ApiError, validate_record
import plaina.directories as directories
from plaina.directories import directory_definition, execute_list, list_directory
import plaina.node_library as library
from plaina.runtime import open_workspace
from test_runtime import add, binding, command, edit, page, port, put, saved


@pytest.fixture
def disk(tmp_path):
    root = tmp_path / "selected directory"
    root.mkdir()
    # Creation order deliberately differs from the complete expected order.
    (root / "z.bin").write_bytes(b"\x00\xff\xfe")
    (root / "nested").mkdir()
    (root / "nested" / "private.txt").write_bytes(b"not a descendant observation")
    (root / "a.txt").write_bytes("caf\u00e9\r\n\u6771\u4eac\r\n".encode("utf-8"))
    (root / "\u00e9.txt").write_bytes(b"")
    (root / "e\u0301.txt").write_bytes(b"")
    (root / "B space;[].txt").write_bytes(b"")
    (root / "\U0001f9ed.txt").write_bytes(b"")
    sentinel = tmp_path / "external effect.txt"
    sentinel.write_bytes(b"no downstream effect\r\n")
    expected = {"path": str(root), "entries": [
        {"name": "B space;[].txt", "path": str(root / "B space;[].txt"), "kind": "file"},
        {"name": "a.txt", "path": str(root / "a.txt"), "kind": "file"},
        {"name": "e\u0301.txt", "path": str(root / "e\u0301.txt"), "kind": "file"},
        {"name": "nested", "path": str(root / "nested"), "kind": "directory"},
        {"name": "z.bin", "path": str(root / "z.bin"), "kind": "file"},
        {"name": "\u00e9.txt", "path": str(root / "\u00e9.txt"), "kind": "file"},
        {"name": "\U0001f9ed.txt", "path": str(root / "\U0001f9ed.txt"), "kind": "file"}]}
    return root, expected, sentinel


@contextmanager
def native_observer(monkeypatch, root, *, fault=None, rename=None):
    """Delegate native enumeration/stat, counting children and deterministic faults."""
    scandir = os.scandir
    counts = {"scans": [], "children": 0, "metadata": [], "closed": 0, "body_reads": []}
    original_opens = [builtins.open, io.open, os.open]

    class Entry:
        def __init__(self, native):
            self.native = native
            self.name = rename(native.name) if rename else native.name

        def stat(self, *, follow_symlinks):
            assert follow_symlinks is False
            counts["metadata"].append(self.native.name)
            result = self.native.stat(follow_symlinks=follow_symlinks)
            if fault == "metadata" and len(counts["metadata"]) == 2:
                raise FileNotFoundError("private native payload " + str(root))
            return result

    class Scan:
        def __init__(self, native):
            self.native = native

        def __enter__(self):
            self.native.__enter__()
            return self

        def __exit__(self, *error):
            try:
                return self.native.__exit__(*error)
            finally:
                counts["closed"] += 1

        def __iter__(self):
            return self

        def __next__(self):
            entry = next(self.native)
            counts["children"] += 1
            if fault == "iteration" and counts["children"] == 2:
                raise PermissionError("private native payload " + str(root))
            if fault == "codec" and counts["children"] == 2:
                raise UnicodeError("private native payload " + str(root))
            return Entry(entry)

    def scan(path):
        # Source publication may inspect its own workspace directories. Observe
        # the selected tree, including any accidental descendant enumeration.
        selected = os.fspath(path)
        if selected != str(root) and not selected.startswith(str(root) + os.sep):
            return scandir(path)
        counts["scans"].append(selected)
        return Scan(scandir(path))

    def opened(function):
        def observe(path, *args, **kwargs):
            if isinstance(path, (str, bytes, os.PathLike)):
                selected = os.fsdecode(path)
                if selected == str(root) or selected.startswith(str(root) + os.sep):
                    counts["body_reads"].append(selected)
            return function(path, *args, **kwargs)
        return observe

    with monkeypatch.context() as patch:
        patch.setattr(os, "scandir", scan)
        patch.setattr(builtins, "open", opened(original_opens[0]))
        patch.setattr(io, "open", opened(original_opens[1]))
        patch.setattr(os, "open", opened(original_opens[2]))
        yield counts
    assert counts["body_reads"] == []


def test_complete_literal_names_lexical_paths_and_metadata_only(disk, monkeypatch):
    root, expected, sentinel = disk
    selector = str(root) + os.sep + "nested" + os.sep + ".."
    with native_observer(monkeypatch, root) as counts:
        result = list_directory(selector, max_entries=7)
    assert result == expected
    assert counts["scans"] == [str(root)]
    assert counts["children"] == len(counts["metadata"]) == 7
    assert counts["closed"] == 1
    result["entries"][0]["name"] = "caller mutation"
    assert list_directory(str(root)) == expected
    assert sentinel.read_bytes() == b"no downstream effect\r\n"


def test_empty_exact_limit_one_over_and_explicit_correction(tmp_path, monkeypatch):
    root = tmp_path / "bounded"
    root.mkdir()
    for limit in (1, 256, 1024):
        assert list_directory(str(root), max_entries=limit) == {"path": str(root), "entries": []}
    (root / "b").write_bytes(b"")
    (root / "a").write_bytes(b"")
    expected = {"path": str(root), "entries": [
        {"name": "a", "path": str(root / "a"), "kind": "file"},
        {"name": "b", "path": str(root / "b"), "kind": "file"}]}
    assert list_directory(str(root), max_entries=2) == expected
    with native_observer(monkeypatch, root) as counts:
        with pytest.raises(ApiError) as failure:
            list_directory(str(root), max_entries=1)
    assert failure.value.error["code"] == "size_limit"
    assert (counts["children"], len(counts["metadata"]), counts["closed"]) == (2, 1, 1)
    assert list_directory(str(root), max_entries=2) == expected
    for index in range(20):
        (root / f"later-{index}").write_bytes(b"")
    with native_observer(monkeypatch, root) as counts:
        with pytest.raises(ApiError):
            list_directory(str(root), max_entries=2)
    assert counts["children"] == 3  # Stop at max_entries+1, regardless of directory size.
    assert counts["closed"] == 1


class TextSubclass(str):
    pass


class IntSubclass(int):
    pass


@pytest.mark.parametrize("selector,limit,code", [
    (None, 1, "invalid_command"), (b"path", 1, "invalid_command"),
    (Path("path"), 1, "invalid_command"), (TextSubclass("path"), 1, "invalid_command"),
    ("", 1, "invalid_command"), ("relative", 1, "invalid_command"),
    ("C:relative", 1, "invalid_command"), ("bad\x00path", 1, "invalid_command"),
    ("\ud800", 1, "invalid_utf8"), ("x" * 4097, 1, "size_limit"),
    ("VALID", 0, "invalid_command"), ("VALID", 1025, "invalid_command"),
    ("VALID", True, "invalid_command"), ("VALID", 1.0, "invalid_command"),
    ("VALID", IntSubclass(1), "invalid_command"), ("VALID", None, "invalid_command"),
])
def test_combined_selector_validation_precedes_all_native_access(
        tmp_path, monkeypatch, selector, limit, code):
    if selector == "VALID":
        selector = str(tmp_path / "does-not-exist")

    def forbidden(*args, **kwargs):
        pytest.fail("Malformed combined request reached native filesystem access")

    with monkeypatch.context() as patch:
        patch.setattr(os, "scandir", forbidden)
        patch.setattr(os, "stat", forbidden)
        with pytest.raises(ApiError) as failure:
            list_directory(selector, max_entries=limit)
    assert failure.value.error["code"] == code
    assert failure.value.error["refs"] == failure.value.error["evidence"] == []
    assert failure.value.__cause__ is None


@pytest.mark.parametrize("kind,code", [("missing", "missing_reference"), ("file", "invalid_selection")])
def test_native_root_failure_is_payload_free_and_correctable(tmp_path, kind, code):
    root = tmp_path / "private selected root"
    if kind == "file":
        root.write_bytes(b"\xff")
    with pytest.raises(ApiError) as failure:
        list_directory(str(root))
    assert failure.value.error["code"] == code
    assert str(root) not in str(failure.value.error)
    assert failure.value.__cause__ is None
    if kind == "file":
        root.unlink()
    root.mkdir()
    assert list_directory(str(root)) == {"path": str(root), "entries": []}


@pytest.mark.parametrize("fault,code", [
    ("iteration", "conflict"), ("metadata", "conflict"), ("codec", "invalid_utf8")])
def test_later_native_failure_closes_without_partial_result_and_recovers(disk, monkeypatch, fault, code):
    root, expected, _ = disk
    with native_observer(monkeypatch, root, fault=fault) as counts:
        with pytest.raises(ApiError) as failure:
            list_directory(str(root))
    assert failure.value.error["code"] == code
    assert str(root) not in str(failure.value.error)
    assert failure.value.__cause__ is None
    assert counts["children"] == 2
    assert counts["closed"] == 1
    assert list_directory(str(root)) == expected


def test_native_open_refusal_is_conflict_without_payload(tmp_path, monkeypatch):
    def refused(path):
        raise PermissionError("private payload " + path)
    with monkeypatch.context() as patch:
        patch.setattr(os, "scandir", refused)
        with pytest.raises(ApiError) as failure:
            list_directory(str(tmp_path))
    assert failure.value.error["code"] == "conflict"
    assert str(tmp_path) not in str(failure.value.error)
    assert list_directory(str(tmp_path)) == {"path": str(tmp_path), "entries": []}


def test_aggregate_codec_overflow_closes_iterator_and_never_returns_prefix(tmp_path, monkeypatch):
    root = tmp_path / "large-observation"
    root.mkdir()
    for index in range(170):
        (root / (f"{index:03d}-" + "x" * 180)).write_bytes(b"")
    with native_observer(monkeypatch, root) as counts:
        with pytest.raises(ApiError) as failure:
            list_directory(str(root))
    assert failure.value.error["code"] == "size_limit"
    assert counts["children"] == len(counts["metadata"]) == 170
    assert counts["closed"] == 1
    # Correct the selected root rather than treating a truncated list as complete.
    empty = tmp_path / "empty"
    empty.mkdir()
    assert list_directory(str(empty)) == {"path": str(empty), "entries": []}


def test_native_name_unicode_failure_closes_and_recovers(disk, monkeypatch):
    root, expected, _ = disk
    with native_observer(monkeypatch, root, rename=lambda name: name + "\ud800") as counts:
        with pytest.raises(ApiError) as failure:
            list_directory(str(root))
    assert failure.value.error["code"] == "invalid_utf8"
    assert counts["closed"] == 1
    assert list_directory(str(root)) == expected


def test_native_symlink_capability_and_nonfollowing_classification(tmp_path, record_property):
    root, outside = tmp_path / "links", tmp_path / "outside"
    root.mkdir()
    outside.mkdir()
    (outside / "data").write_bytes(b"outside body")
    before = effects(tmp_path)
    try:
        (root / "file-link").symlink_to(outside / "data")
    except OSError as error:
        # Windows may deny this specific native capability. This branch proves
        # refusal and unchanged disk, never successful symlink classification.
        assert os.name == "nt" and error.winerror == 1314
        record_property("symlink_coverage", "unavailable: Windows privilege refusal 1314")
        assert effects(tmp_path) == before
        assert not os.path.lexists(root / "file-link")
        assert list_directory(str(root)) == {"path": str(root), "entries": []}
    else:
        # Once the prerequisite succeeds, every remaining fixture is required.
        (root / "directory-link").symlink_to(outside, target_is_directory=True)
        (root / "dangling-link").symlink_to(outside / "missing")
        alias = tmp_path / "root-link"
        alias.symlink_to(root, target_is_directory=True)
        record_property("symlink_coverage", "real file, directory, dangling and selected-root symlinks")
        assert list_directory(str(alias)) == {"path": str(alias), "entries": [
            {"name": "dangling-link", "path": str(alias / "dangling-link"), "kind": "symlink"},
            {"name": "directory-link", "path": str(alias / "directory-link"), "kind": "symlink"},
            {"name": "file-link", "path": str(alias / "file-link"), "kind": "symlink"}]}
    assert (outside / "data").read_bytes() == b"outside body"


def windows_junction(link, target):
    """Create a scratch mount-point reparse entry without a shell or privilege change."""
    import ctypes
    from ctypes import wintypes
    import struct

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
        ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p]
    kernel.CreateFileW.restype = wintypes.HANDLE
    kernel.DeviceIoControl.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.c_void_p,
        wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p]
    kernel.DeviceIoControl.restype = wintypes.BOOL
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.CloseHandle.restype = wintypes.BOOL
    substitute = ("\\??\\" + str(target)).encode("utf-16-le")
    printable = str(target).encode("utf-16-le")
    names = substitute + b"\0\0" + printable + b"\0\0"
    data = struct.pack("<IHHHHHH", 0xA0000003, 8 + len(names), 0,
                       0, len(substitute), len(substitute) + 2, len(printable)) + names
    link.mkdir()
    handle = kernel.CreateFileW(str(link), 0x40000000, 7, None, 3, 0x02200000, None)
    assert handle != wintypes.HANDLE(-1).value, ctypes.get_last_error()
    try:
        returned = wintypes.DWORD()
        assert kernel.DeviceIoControl(handle, 0x900A4, data, len(data), None, 0,
                                      ctypes.byref(returned), None), ctypes.get_last_error()
    finally:
        assert kernel.CloseHandle(handle), ctypes.get_last_error()


def test_native_special_entries_use_nonfollowing_metadata(tmp_path, monkeypatch, record_property):
    if os.name == "nt":
        outside = tmp_path / "outside"
        outside.mkdir()
        (outside / "private.txt").write_bytes(b"outside body")
        root = tmp_path / "selected"
        root.mkdir()
        junction = root / "junction"
        windows_junction(junction, outside)
        assert junction.lstat().st_reparse_tag == 0xA0000003
        with native_observer(monkeypatch, root) as counts:
            assert list_directory(str(root)) == {"path": str(root), "entries": [
                {"name": "junction", "path": str(junction), "kind": "directory"}]}
        assert counts["scans"] == [str(root)]
        assert counts["metadata"] == ["junction"]
        # Selecting the root follows the junction, preserving its lexical path.
        with native_observer(monkeypatch, junction) as counts:
            assert list_directory(str(junction)) == {"path": str(junction), "entries": [
                {"name": "private.txt", "path": str(junction / "private.txt"), "kind": "file"}]}
        assert counts["scans"] == [str(junction)]
        assert (outside / "private.txt").read_bytes() == b"outside body"
        record_property("special_entry_coverage", "real Windows junction; native FIFO unavailable")
    else:
        os.mkfifo(tmp_path / "pipe")
        with native_observer(monkeypatch, tmp_path):
            assert list_directory(str(tmp_path)) == {"path": str(tmp_path), "entries": [
                {"name": "pipe", "path": str(tmp_path / "pipe"), "kind": "other"}]}
        record_property("special_entry_coverage", "real native FIFO classified as other")


@pytest.mark.parametrize("tagged", [None, {"kind": "text", "value": "x"},
    {"kind": "json", "value": []}, {"kind": "json", "value": {}},
    {"kind": "json", "value": {"path": "x", "unknown": 1}},
    {"kind": "json", "value": {"path": "x"}, "unknown": 1}])
def test_retained_entrypoint_validates_complete_tagged_request_before_native_access(monkeypatch, tagged):
    def forbidden(*args, **kwargs):
        pytest.fail("Malformed request accessed the filesystem")
    with monkeypatch.context() as patch:
        patch.setattr(os, "scandir", forbidden)
        with pytest.raises(ApiError) as failure:
            execute_list(None, {"request": {"value": tagged}})
    assert failure.value.error["code"] == "invalid_command"


def test_caller_request_result_and_declaration_are_detached(disk, monkeypatch):
    root, expected, _ = disk
    code = {"source": {"workspace": "w", "object": "c"}, "sha256": "a" * 64,
            "artifact_sha256": "b" * 64, "entrypoint": "unused"}
    original = deepcopy(code)
    with native_observer(monkeypatch, root) as counts:
        first, second = directory_definition(code), directory_definition(code)
    assert counts["scans"] == []
    assert code == original
    assert first["execution"] == {"behavior": "read", "effects": ["local_read"]}
    assert first["state"] == {"schema": {"type": "object", "additionalProperties": False}, "initial": {}}
    assert first["defaults"] == {}
    assert first["implementation"]["code"] == {**original, "entrypoint": "execute_list"}
    validate_record("Definition", first)
    first["implementation"]["code"]["source"]["object"] = "mutated"
    first["ports"][0]["type"]["properties"]["value"]["required"].clear()
    code["source"]["object"] = "mutated by caller"
    assert second == directory_definition(original)
    request = {"request": {"value": {"kind": "json", "value": {"path": str(root)}}}}
    before = deepcopy(request)
    assert execute_list(None, request) == {"value": {"kind": "json", "value": expected}}
    assert request == before


def test_unsupported_retained_error_uses_sanitized_invalid_result(tmp_path, monkeypatch):
    def unsupported(*args, **kwargs):
        raise ApiError("private-code-payload", "private-message-payload")
    with monkeypatch.context() as patch:
        patch.setattr(directories, "list_directory", unsupported)
        with pytest.raises(ApiError) as failure:
            execute_list(SimpleNamespace(execution={"object": "run"}), {
                "request": {"value": {"kind": "json", "value": {"path": str(tmp_path)}}}})
    assert failure.value.error == ApiError("invalid_result", "Directory observation was rejected").error


def rows(runtime):
    """Independently read complete canonical SQLite tables, including all owners."""
    with closing(sqlite3.connect(runtime.workspace.database)) as db:
        tables = db.execute("SELECT name,sql FROM sqlite_master WHERE type='table' ORDER BY name").fetchall()
        return [(name, schema, db.execute('SELECT * FROM "' + name + '" ORDER BY rowid').fetchall())
                for name, schema in tables]


def source_rows(runtime):
    return [row for row in rows(runtime) if row[0].startswith("source_")]


def effects(root):
    return {path.relative_to(root).as_posix(): path.read_bytes() for path in root.rglob("*")
            if path.is_file() and path.name != "host.lock"
            and path.suffix not in (".sqlite3", ".sqlite3-wal", ".sqlite3-shm")}


def occurrences(runtime):
    with closing(sqlite3.connect(runtime.workspace.database)) as db:
        return db.execute("SELECT * FROM executions ORDER BY rowid").fetchall()


def publish(runtime, owner, name, data):
    """Publish exact authored bytes through real public File and capture commands."""
    artifact = runtime.describe()["artifact_sha256"]
    assert artifact is not None, "Installed wheel identity is a required prerequisite"
    created = command(runtime, "file.create", {"owner": owner, "relative_path": name,
        "content": data.decode("utf-8"), "encoding": "utf-8", "immutable": True})
    capture = command(runtime, "source.capture", {"file": created["refs"]["file"]})["refs"]["capture"]
    assert runtime.read({"kind": "capture", "capture": capture})["value"] == {
        "kind": "text", "value": data.decode("utf-8")}
    return {"source": capture, "sha256": sha256(data).hexdigest(),
            "artifact_sha256": artifact, "entrypoint": "unused"}


def json_value(value):
    return {"kind": "json", "value": value}


def installed_graph(runtime, root, selected, sentinel):
    candidate = Path(__file__).resolve().parents[1] / "src/plaina/directories.py"
    installed = Path(directories.__file__).resolve()
    assert installed != candidate
    assert installed.read_bytes() == candidate.read_bytes()
    directory_code = publish(runtime, root, "Code/directories.py", candidate.read_bytes())
    library_code = publish(runtime, root, "Code/node_library.py", Path(library.__file__).read_bytes())
    producer_source = b'''def execute(context, inputs):
    observation = context.runtime.read({"kind": "state_current", "instance": context.instance})
    return {"value": {"value": {"kind": "json", "value": observation["value"]["value"]["request"]},
                      "sources": observation["sources"]}}
'''
    producer_code = publish(runtime, root, "Code/request.py", producer_source)
    directory_body = directory_definition(directory_code)
    # Runtime requires conservative schema compatibility at graph wiring. The
    # producer declares the same request contract as its connected input.
    request_schema = deepcopy(directory_body["ports"][0]["type"])
    producer = {"ports": [port("value", schema=request_schema)], "defaults": {},
        "state": {"schema": {"type": "object", "required": ["request"], "additionalProperties": False,
            "properties": {"request": {"type": "object"}}}, "initial": {"request": {"path": str(selected)}}},
        "execution": {"behavior": "pure", "effects": []},
        "implementation": {"kind": "python", "code": {**producer_code, "entrypoint": "execute"}}}
    sink_source = b'''from pathlib import Path
def execute(context, inputs):
    path = context.runtime.inspect(context.instance)["body"]["settings"]["path"]
    with Path(path).open("ab") as stream:
        stream.write(inputs["input"]["value"]["value"].encode("utf-8"))
    return {"value": inputs["input"]}
'''
    sink_code = publish(runtime, root, "Code/sink.py", sink_source)
    sink = library.node_definition(sink_code, "encode_json")
    sink["ports"][0]["type"] = deepcopy(sink["ports"][-1]["type"])
    sink["execution"] = {"behavior": "explicit", "effects": ["local_commit"]}
    sink["implementation"]["code"]["entrypoint"] = "execute"
    definitions = {"request": put(runtime, producer),
        "directory": put(runtime, directory_body),
        "select": put(runtime, library.node_definition(library_code, "select")),
        "encode": put(runtime, library.node_definition(library_code, "encode_json")),
        "sink": put(runtime, sink)}
    refs = edit(runtime, root, [add("request", definitions["request"]),
        add("directory", definitions["directory"]),
        add("select", definitions["select"], {"path": json_value(["entries", 0, "path"])}),
        add("encode", definitions["encode"]), add("sink", definitions["sink"], {"path": str(sentinel)}),
        binding(("request", "value"), ("directory", "request")),
        binding(("directory", "value"), ("select", "input")),
        binding(("select", "value"), ("encode", "input")),
        binding(("encode", "value"), ("sink", "input"))])["refs"]
    return refs, definitions, {**directory_code, "entrypoint": "execute_list"}


def revise_request(runtime, node, request):
    return command(runtime, "state.compare_set", {"instance": node,
        "expected_revision": runtime.inspect(node)["body"]["state_revision"], "value": {"request": request}})


def run_command(runtime, node, identity, inputs=None):
    return {"id": identity, "op": "execution.submit", "args": {
        "target": {"node": node, "port": "run"},
        "expected_definition": runtime.inspect(node)["body"]["definition"]["revision"],
        "inputs": inputs or {}, "parent": None}}


def current(runtime, node):
    return runtime.evaluate({"node": node, "port": "value"})


def test_installed_composition_retains_exact_observation_and_consumed_revisions_after_reopen(
        tmp_path, monkeypatch):
    selected = tmp_path / "selected"
    selected.mkdir()
    (selected / "z.bin").write_bytes(b"\x00\xff")
    (selected / "nested").mkdir()
    (selected / "nested" / "hidden").write_bytes(b"not traversed")
    original_text = "caf\u00e9\r\n\u6771\u4eac\r\n"
    (selected / "a.txt").write_bytes(original_text.encode("utf-8"))
    sentinel = tmp_path / "effect"
    sentinel.write_bytes(b"external effect sentinel")
    expected = {"path": str(selected), "entries": [
        {"name": "a.txt", "path": str(selected / "a.txt"), "kind": "file"},
        {"name": "nested", "path": str(selected / "nested"), "kind": "directory"},
        {"name": "z.bin", "path": str(selected / "z.bin"), "kind": "file"}]}
    workspace = tmp_path / "workspace"
    with open_workspace(workspace) as runtime:
        root = page(runtime)
        with native_observer(monkeypatch, selected) as counts:
            refs, definitions, code = installed_graph(runtime, root, selected, sentinel)
        assert counts["scans"] == []  # Publication, definition, placement and wiring are inert.
        assert occurrences(runtime) == []
        # Four explicit source-file publications and captures, not directory effects.
        assert len(runtime.sources.query()["entries"]) == 4
        state_revision = runtime.inspect(refs["request"])["body"]["state_revision"]
        consumed_sources = [{"kind": "state", "ref": refs["request"], "revision": state_revision},
                            {"kind": "definition", **definitions["request"]}]
        expected_sources = [*consumed_sources, {"kind": "definition", **definitions["directory"]}]
        before = rows(runtime), effects(tmp_path)
        with native_observer(monkeypatch, selected) as counts:
            for _ in range(2):
                assert current(runtime, refs["directory"]) == {
                    "value": json_value(expected), "sources": expected_sources}
            assert current(runtime, refs["select"]) == {
                "value": json_value(str(selected / "a.txt")), "sources": [
                    *expected_sources, {"kind": "definition", **definitions["select"]}]}
            assert current(runtime, refs["encode"]) == {"value": {
                "kind": "text", "value": json.dumps(str(selected / "a.txt"), ensure_ascii=False)},
                "sources": [*expected_sources, {"kind": "definition", **definitions["select"]},
                            {"kind": "definition", **definitions["encode"]}]}
        assert counts["scans"] == [str(selected)] * 4
        assert (rows(runtime), effects(tmp_path)) == before
        assert occurrences(runtime) == []
        # Host deliberately chooses the discovered path and invokes separate File commands.
        chosen = current(runtime, refs["select"])["value"]["value"]
        file_ref = command(runtime, "file.reference", {"owner": root, "path": chosen})["refs"]["file"]
        capture = command(runtime, "source.capture", {"file": file_ref})["refs"]["capture"]
        assert runtime.read({"kind": "capture", "capture": capture})["value"] == {
            "kind": "text", "value": original_text}
        assert (selected / "a.txt").read_bytes() == original_text.encode("utf-8")
        assert len(runtime.sources.query()["entries"]) == 5
        request = run_command(runtime, refs["directory"], "first-observation")
        publications, bytes_before = source_rows(runtime), effects(tmp_path)
        with native_observer(monkeypatch, selected) as counts:
            receipt = runtime.invoke(request)
        assert receipt["disposition"] == "accepted" and receipt["error"] is None
        assert counts["scans"] == [str(selected)]
        assert len(occurrences(runtime)) == 1
        observation = {"value": json_value(expected), "sources": expected_sources}
        assert saved(runtime, receipt) == observation
        first = runtime.inspect(receipt["refs"]["execution"])["body"]
        assert first["status"] == "succeeded"
        assert first["inputs"] == {"request": {
            "value": json_value({"path": str(selected)}), "sources": consumed_sources}}
        assert first["outputs"] == {"value": observation}
        closure = runtime.inspect(first["closure"])["body"]
        assert closure["nodes"][refs["directory"]["object"]]["definition"]["implementation"]["code"] == code
        assert source_rows(runtime) == publications
        assert effects(tmp_path) == bytes_before
        # An actual external edit changes fresh observations, never the saved output.
        (selected / "z.bin").unlink()
        (selected / "b.txt").write_bytes(b"later child")
        revise_request(runtime, refs["request"], {"path": str(selected), "max_entries": 4})
        revised_state = runtime.inspect(refs["request"])["body"]["state_revision"]
        later = {"path": str(selected), "entries": [expected["entries"][0],
            {"name": "b.txt", "path": str(selected / "b.txt"), "kind": "file"}, expected["entries"][1]]}
        before = rows(runtime), effects(tmp_path)
        assert current(runtime, refs["directory"])["value"] == json_value(later)
        assert (rows(runtime), effects(tmp_path)) == before
        second_receipt = runtime.invoke(run_command(runtime, refs["directory"], "second-observation"))
        assert saved(runtime, second_receipt)["value"] == json_value(later)
        assert runtime.inspect(second_receipt["refs"]["execution"])["body"]["inputs"] == {"request": {
            "value": json_value({"path": str(selected), "max_entries": 4}), "sources": [
                {"kind": "state", "ref": refs["request"], "revision": revised_state},
                {"kind": "definition", **definitions["request"]}]}}
        assert saved(runtime, receipt) == observation
        assert runtime.inspect(receipt["refs"]["execution"])["body"] == first
        assert len(occurrences(runtime)) == 2
        assert source_rows(runtime) == publications
        assert sentinel.read_bytes() == b"external effect sentinel"
    with open_workspace(workspace) as runtime:
        before = rows(runtime), effects(tmp_path)
        with native_observer(monkeypatch, selected) as counts:
            assert saved(runtime, receipt) == observation
            assert runtime.inspect(receipt["refs"]["execution"])["body"] == first
            assert runtime.invoke(request) == receipt
        assert counts["scans"] == []
        assert (rows(runtime), effects(tmp_path)) == before
        assert len(occurrences(runtime)) == 2
        assert saved(runtime, second_receipt)["value"] == json_value(later)
        conflict = deepcopy(request)
        conflict["args"]["inputs"] = {"request": json_value({"path": str(selected), "max_entries": 3})}
        with native_observer(monkeypatch, selected) as counts:
            refusal = runtime.invoke(conflict)
        assert refusal["error"]["code"] == "command_conflict"
        assert counts["scans"] == []
        assert (rows(runtime), effects(tmp_path)) == before
        assert current(runtime, refs["directory"])["value"] == json_value(later)
        assert sentinel.read_bytes() == b"external effect sentinel"


def test_empty_and_refused_current_reads_are_inert_and_failed_runs_preserve_evidence(tmp_path, monkeypatch):
    selected = tmp_path / "selected"
    selected.mkdir()
    (selected / "b").write_bytes(b"b")
    (selected / "a").write_bytes(b"a")
    empty = tmp_path / "empty"
    empty.mkdir()
    missing = tmp_path / "missing"
    sentinel = tmp_path / "sink"
    sentinel.write_bytes(b"unchanged")
    with open_workspace(tmp_path / "workspace") as runtime:
        root = page(runtime)
        refs, definitions, code = installed_graph(runtime, root, selected, sentinel)
        publications = source_rows(runtime)
        failures = []
        for index, (request, error) in enumerate([
                ({"path": str(missing)}, "missing_reference"),
                ({"path": str(selected / "a")}, "invalid_selection"),
                ({"path": str(selected), "max_entries": 1}, "size_limit")]):
            revise_request(runtime, refs["request"], request)
            assert source_rows(runtime) == publications
            before = rows(runtime), effects(tmp_path), occurrences(runtime)
            with native_observer(monkeypatch, selected):
                result = current(runtime, refs["directory"])
            assert result["error"]["code"] == error
            assert (rows(runtime), effects(tmp_path), occurrences(runtime)) == before
            receipt = runtime.invoke(run_command(runtime, refs["directory"], f"failed-{index}"))
            assert receipt["disposition"] == "accepted" and receipt["error"] is None
            body = runtime.inspect(receipt["refs"]["execution"])["body"]
            assert (body["status"], body["outputs"], body["error"]["code"]) == ("failed", None, error)
            assert body["inputs"]["request"]["value"] == json_value(request)
            assert saved(runtime, receipt)["error"]["code"] == "execution_unsuccessful"
            assert source_rows(runtime) == publications
            assert effects(tmp_path) == before[1]
            failures.append((receipt, body))
        # A well-typed new selection corrects the failures without deleting them.
        revise_request(runtime, refs["request"], {"path": str(empty)})
        before = rows(runtime), effects(tmp_path), occurrences(runtime)
        with native_observer(monkeypatch, empty) as counts:
            assert current(runtime, refs["directory"])["value"] == json_value({"path": str(empty), "entries": []})
            assert current(runtime, refs["directory"])["value"] == json_value({"path": str(empty), "entries": []})
        assert counts["scans"] == [str(empty), str(empty)]
        assert (rows(runtime), effects(tmp_path), occurrences(runtime)) == before
        corrected = runtime.invoke(run_command(runtime, refs["directory"], "corrected-empty"))
        assert saved(runtime, corrected)["value"] == json_value({"path": str(empty), "entries": []})
        assert len(occurrences(runtime)) == 4
        for receipt, body in failures:
            assert runtime.inspect(receipt["refs"]["execution"])["body"] == body
        assert source_rows(runtime) == publications
        assert sentinel.read_bytes() == b"unchanged"
    with open_workspace(tmp_path / "workspace") as runtime:
        before = rows(runtime), effects(tmp_path)
        with native_observer(monkeypatch, selected) as counts:
            for receipt, body in failures:
                assert runtime.inspect(receipt["refs"]["execution"])["body"] == body
                assert saved(runtime, receipt)["error"]["code"] == "execution_unsuccessful"
            assert saved(runtime, corrected)["value"] == json_value({"path": str(empty), "entries": []})
        assert counts["scans"] == []
        assert (rows(runtime), effects(tmp_path)) == before
        assert len(occurrences(runtime)) == 4


@pytest.mark.parametrize("tagged", [
    {"kind": "text", "value": "payload"}, json_value([]), json_value({}),
    json_value({"path": 1}), json_value({"path": "absolute", "max_entries": True}),
    json_value({"path": "absolute", "max_entries": 1025}),
    json_value({"path": "absolute", "unknown": None})])
def test_real_preadmission_refuses_malformed_tagged_requests_without_occurrence(tmp_path, monkeypatch, tagged):
    sentinel = tmp_path / "sink"
    sentinel.write_bytes(b"unchanged")
    with open_workspace(tmp_path / "workspace") as runtime:
        refs, _, _ = installed_graph(runtime, page(runtime), tmp_path, sentinel)
        publications, before_bytes = source_rows(runtime), effects(tmp_path)
        with native_observer(monkeypatch, tmp_path) as counts:
            refused = runtime.invoke(run_command(runtime, refs["directory"], "malformed", {"request": tagged}))
        assert refused["disposition"] == "rejected" and refused["refs"] == {}
        assert refused["error"]["code"] == "invalid_command"
        assert occurrences(runtime) == []
        assert counts["scans"] == []
        assert source_rows(runtime) == publications
        assert effects(tmp_path) == before_bytes
        corrected = runtime.invoke(run_command(runtime, refs["directory"], "fresh-corrected", {
            "request": json_value({"path": str(tmp_path)})}))
        assert corrected["disposition"] == "accepted" and corrected["error"] is None
        assert runtime.inspect(corrected["refs"]["execution"])["body"]["status"] == "succeeded"
        assert len(occurrences(runtime)) == 1
        assert source_rows(runtime) == publications
        assert effects(tmp_path) == before_bytes


@pytest.mark.parametrize("field,value,code", [
    ("sha256", "0" * 64, "integrity_error"),
    ("artifact_sha256", "0" * 64, "invalid_version"),
    ("source", {"workspace": "foreign", "object": "missing"}, "missing_reference")])
def test_real_source_digest_and_artifact_refusals_remain_enforced(tmp_path, field, value, code):
    with open_workspace(tmp_path / "workspace") as runtime:
        root = page(runtime)
        captured = publish(runtime, root, "directories.py", Path(directories.__file__).read_bytes())
        captured[field] = value
        refused = runtime.invoke({"id": "invalid-code", "op": "definition.put", "args": {
            "body": directory_definition(captured)}})
        assert refused["disposition"] == "rejected"
        assert refused["error"]["code"] == code
        assert occurrences(runtime) == []


def test_import_and_observation_create_no_process_thread_or_files(disk, tmp_path):
    root, expected, sentinel = disk
    script = r'''
import os, subprocess, sys, threading
def forbidden(*args, **kwargs):
    raise AssertionError("Implicit execution/background work")
threading.Thread.start = forbidden
subprocess.Popen = forbidden
def audit(event, args):
    if event == "open":
        mode, flags = args[1:]
        assert not (isinstance(mode, str) and any(c in mode for c in "wax+"))
        assert not (isinstance(flags, int) and flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC))
    assert event not in {"os.remove", "os.rename", "os.mkdir", "os.rmdir", "os.system", "socket.connect",
                         "subprocess.Popen", "os.posix_spawn", "os.fork"}
sys.addaudithook(audit)
from plaina.directories import list_directory
result = list_directory(sys.argv[1])
assert [e["name"] for e in result["entries"]] == [
    "B space;[].txt", "a.txt", "e\u0301.txt", "nested", "z.bin", "\u00e9.txt", "\U0001f9ed.txt"]
assert "plaina.runtime" not in sys.modules
'''
    before = effects(tmp_path)
    result = subprocess.run([sys.executable, "-B", "-c", script, str(root)], cwd=tmp_path,
        capture_output=True, text=True, timeout=30,
        creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
    assert result.returncode == 0, result.stdout + result.stderr
    assert effects(tmp_path) == before
