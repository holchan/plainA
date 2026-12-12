"""Independent ZIP readback and installed-code retained workspace evidence."""

from contextlib import closing
from copy import deepcopy
import hashlib
from io import BytesIO
import json
from pathlib import Path
import sqlite3
import stat
import zipfile

import pytest

from plaina import base64_nodes, hex_nodes, node_library, text, zip_pack
from plaina.api import ApiError, MAX_BYTES, MAX_DEPTH
from plaina.definitions import text_definition
from plaina.runtime import open_workspace
from plaina.serialization import Limits
from plaina.sources import FileStore


ROOT = Path(__file__).resolve().parents[1]
ENTRIES = [{"name": "payload.bin", "octets": [0, 255, 128, 13, 10]},
           {"name": "empty.txt", "octets": []}]


def tagged(value):
    return {"kind": "json", "value": value}


def request(entries, sources=None):
    return {"input": {"value": tagged(entries), "sources": sources or []}}


def rejected(function, value, code="invalid_command"):
    with pytest.raises(ApiError) as caught:
        function(value)
    assert caught.value.error == {"code": code, "message": "ZIP packaging rejected",
                                  "refs": [], "evidence": []}


def readback(octets, names, bodies, crcs):
    assert type(octets) is list and all(type(item) is int for item in octets)
    with zipfile.ZipFile(BytesIO(bytes(octets))) as archive:
        assert archive.namelist() == names
        assert archive.comment == b"" and archive.testzip() is None
        assert [archive.read(info) for info in archive.infolist()] == bodies
        assert [info.CRC for info in archive.infolist()] == crcs
        for info in archive.infolist():
            assert not info.is_dir()
            assert info.compress_type == zipfile.ZIP_STORED
            assert info.date_time == (1980, 1, 1, 0, 0, 0)
            assert info.external_attr >> 16 == stat.S_IFREG | 0o600
            assert info.create_system == 3 and info.extra == info.comment == b""


def test_literal_binary_order_empty_members_and_deterministic_detached_result():
    original = deepcopy(ENTRIES)
    result = zip_pack.pack_zip(ENTRIES)
    readback(result, ["payload.bin", "empty.txt"], [b"\x00\xff\x80\r\n", b""],
             [0xAC697D3F, 0])
    assert zip_pack.pack_zip(ENTRIES) == result and ENTRIES == original
    result[0] = 0
    assert zip_pack.pack_zip(ENTRIES)[0:4] == [80, 75, 3, 4]
    assert zip_pack.pack_zip([]) == [80, 75, 5, 6] + [0] * 18
    readback(zip_pack.pack_zip([{"name": "研究/e\u0301😀.bin", "octets": [0]}]),
             ["研究/e\u0301😀.bin"], [b"\x00"], [0xD202EF8D])


def test_complete_builtin_records_reject_later_bad_values_before_writing(monkeypatch):
    class ListSubclass(list):
        pass

    class DictSubclass(dict):
        pass

    class IntSubclass(int):
        pass

    class StringSubclass(str):
        pass

    def unexpected_write(*args, **kwargs):
        pytest.fail("Malformed combined request reached the writer")

    monkeypatch.setattr(zip_pack.zipfile, "ZipFile", unexpected_write)
    for value in [None, {}, (), ListSubclass([]), [DictSubclass(name="x", octets=[])]]:
        rejected(zip_pack.pack_zip, value)
    for member in [None, {}, {"name": "private-payload"},
                   {"name": "x", "octets": [], "extra": float("nan")},
                   {"name": "x", "octets": [], "extra": object()},
                   {"name": StringSubclass("x"), "octets": []},
                   {"name": "", "octets": []}]:
        rejected(zip_pack.pack_zip, ENTRIES + [member])
    for octets in [(), b"abc", ListSubclass([]), [False], [IntSubclass(1)],
                   [0, 256], [0, -1], [0, 1.0], [0, None], [0, "private-payload"]]:
        rejected(zip_pack.pack_zip, ENTRIES + [{"name": "later", "octets": octets}])
    rejected(zip_pack.pack_zip, ENTRIES + [{"name": "private-payload\udfff", "octets": []}],
             "invalid_utf8")


def test_portable_paths_and_case_nfc_implicit_parent_collisions(capsys):
    for name in ["../private-payload", "/absolute", "C:/drive", "a\\b", "a//b", "a/./b",
                 "a/../b", "a\x00suffix", "directory/", "a\x1fb", "CON.txt", "a/NUL",
                 "LPT¹.txt", "trailing.", "trailing ", "a:b", "x" * 256]:
        rejected(zip_pack.pack_zip, ENTRIES + [{"name": name, "octets": []}])
    for names in [("a", "a"), ("A", "a"), ("é", "e\u0301"), ("a", "a/b"),
                  ("a/b", "a"), ("A/one", "a/two"), ("é/a", "e\u0301/b")]:
        rejected(zip_pack.pack_zip, [{"name": name, "octets": []} for name in names])
    assert capsys.readouterr() == ("", "")
    # Implicit directories are allowed, but never emitted as directory records.
    readback(zip_pack.pack_zip([{"name": "a/b", "octets": []}, {"name": "a/c", "octets": []}]),
             ["a/b", "a/c"], [b"", b""], [0, 0])


def test_entry_raw_container_and_complete_serialization_budgets():
    assert len(zip_pack.pack_zip([{"name": str(i), "octets": []} for i in range(32)])) > 22
    rejected(zip_pack.pack_zip, [{"name": str(i), "octets": []} for i in range(33)], "size_limit")
    assert len(zip_pack.pack_zip([{"name": "raw", "octets": [255] * 8192}])) == 8296
    rejected(zip_pack.pack_zip, [{"name": "a", "octets": [0] * 4096},
                               {"name": "b", "octets": [0] * 4097}], "size_limit")
    # 22 EOCD + 2 * (76 headers + 2 * 255 name bytes) + 8192 raw = 9386.
    # Add empty members to exercise the full ZIP size, not merely raw bytes.
    entries = [{"name": str(i).zfill(3) + "x" * 252, "octets": []} for i in range(14)]
    entries[0]["octets"] = [0] * 8158
    assert len(zip_pack.pack_zip(entries)) == 16384
    entries[0]["octets"].append(0)
    rejected(zip_pack.pack_zip, entries, "size_limit")
    rejected(zip_pack.pack_zip, [{"name": "/".join(["a"] * 17), "octets": []}], "size_limit")

    source = {"kind": "state", "ref": {"workspace": "w", "object": "o"}, "revision": "r"}
    combined = request([], [source])
    size = lambda value: len(json.dumps(value, separators=(",", ":")).encode())
    source["revision"] += "r" * (65536 - size(combined))
    assert size(combined) == 65536
    assert zip_pack.execute_pack(None, combined) == {"value": tagged([80, 75, 5, 6] + [0] * 18)}
    source["revision"] += "r"
    rejected(lambda value: zip_pack.execute_pack(None, value), combined, "size_limit")
    nested = []
    for _ in range(17):
        nested = [nested]
    for extra in [nested, [None] * 32768, "x" * 65536]:
        rejected(zip_pack.pack_zip, [{"name": "x", "octets": [], "extra": extra}], "size_limit")
    assert MAX_BYTES == 1048576 and MAX_DEPTH == 64


def test_declaration_and_complete_leaf_envelopes_are_detached():
    code = {"source": {"workspace": "unopened", "object": "capture"}, "sha256": "0" * 64,
            "artifact_sha256": "1" * 64, "entrypoint": "unused"}
    original = deepcopy(code)
    body = zip_pack.pack_definition(code)
    assert code == original
    assert body["implementation"]["code"] == {**code, "entrypoint": "execute_pack"}
    assert body["execution"] == {"behavior": "pure", "effects": []}
    assert body["state"] == {"schema": {"type": "object", "additionalProperties": False}, "initial": {}}
    assert body["defaults"] == {}
    assert body["ports"][0] == node_library.node_definition(code, "decode_json")["ports"][-1] | {
        "id": "input", "direction": "in"}
    assert body["ports"][1] == {"id": "run", "direction": "in", "type": {"type": "null"},
                                "cardinality": "one", "mode": "action"}
    for consumer in [hex_nodes.hex_definition(code, "encode"), base64_nodes.base64_definition(code, "encode")]:
        assert body["ports"][-1]["type"] == consumer["ports"][0]["type"]
    body["ports"][-1]["type"]["properties"]["value"]["items"]["maximum"] = 0
    assert zip_pack.pack_definition(code)["ports"][-1]["type"] != body["ports"][-1]["type"]
    for inputs in [None, {}, {"input": {}}, request([], [{}]),
                   {"input": {"value": {"kind": "text", "value": "[]"}, "sources": []}},
                   {**request([]), "extra": None}]:
        rejected(lambda value: zip_pack.execute_pack(None, value), inputs)
    with pytest.raises(ApiError):
        zip_pack.pack_definition({**code, "operation": "unsupported"})
    supplied = request(deepcopy(ENTRIES))
    result = zip_pack.execute_pack(None, supplied)
    supplied["input"]["value"]["value"][0]["octets"][0] = 99
    readback(result["value"]["value"], ["payload.bin", "empty.txt"], [b"\x00\xff\x80\r\n", b""],
             [0xAC697D3F, 0])


def test_real_serialization_completed_archive_validation_and_prewrite_bounds(monkeypatch):
    boundaries, validated, writes = [], [], []
    real_encode, real_decode = zip_pack.encode_json, zip_pack.decode_json
    real_open, real_write = zip_pack.open_archive, zip_pack.zipfile.ZipFile
    caller = deepcopy(ENTRIES)

    def encode(value, *, limits):
        boundaries.append(limits)
        return real_encode(value, limits=limits)

    def decode(value, *, limits):
        boundaries.append(limits)
        return real_decode(value, limits=limits)

    def open_archive(data, *, limits):
        validated.append(data)
        return real_open(data, limits=limits)

    def writer(*args, **kwargs):
        writes.append(True)
        caller[0]["octets"][0] = 99  # Detachment must precede actual ZIP writing.
        return real_write(*args, **kwargs)

    monkeypatch.setattr(zip_pack, "encode_json", encode)
    monkeypatch.setattr(zip_pack, "decode_json", decode)
    monkeypatch.setattr(zip_pack, "open_archive", open_archive)
    monkeypatch.setattr(zip_pack.zipfile, "ZipFile", writer)
    result = zip_pack.execute_pack(None, request(caller))
    readback(result["value"]["value"], ["payload.bin", "empty.txt"], [b"\x00\xff\x80\r\n", b""],
             [0xAC697D3F, 0])
    assert boundaries == [Limits(65536, 16, 32768)] * 4
    assert validated == [bytes(result["value"]["value"])]
    writes.clear()
    rejected(zip_pack.pack_zip, [{"name": "a", "octets": [0] * 8193}], "size_limit")
    rejected(zip_pack.pack_zip, [{"name": "a" * 9000, "octets": []}], "size_limit")
    assert writes == []


def test_documented_literal_example():
    guide = ROOT / "docs/zip-pack.md"
    example = guide.read_text(encoding="utf-8").split("```python\n", 1)[1].split("```", 1)[0]
    exec(compile(example, str(guide), "exec"), {})


def command(runtime, op, args, identity):
    receipt = runtime.invoke({"id": identity, "op": op, "args": args})
    assert receipt["error"] is None, receipt
    assert receipt["disposition"] == "accepted"
    return receipt


def rows(runtime):
    with closing(sqlite3.connect(runtime.workspace.database)) as database:
        tables = database.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name").fetchall()
        return {name: database.execute('SELECT * FROM "' + name + '" ORDER BY rowid').fetchall()
                for name, in tables}


def saved(runtime, receipt):
    return runtime.read({"kind": "execution_output", "execution": receipt["refs"]["execution"], "port": "value"})


def submission(runtime, node):
    return {"target": {"node": node, "port": "run"},
            "expected_definition": runtime.inspect(node)["body"]["definition"]["revision"],
            "inputs": {}, "parent": None}


@pytest.fixture
def workflow(tmp_path):
    with open_workspace(tmp_path / "workspace") as runtime:
        assert isinstance(runtime.sources, FileStore)
        root = command(runtime, "composition.create", {"name": "Binary packages"}, "root")["refs"]["composition"]
        definitions, codes = {}, {}
        modules = {"text": text, "decode": node_library, "pack": zip_pack, "hex": hex_nodes}
        for key, module in modules.items():
            path = Path(module.__file__).resolve()
            assert not path.is_relative_to(ROOT / "src"), "Use the isolated installed wheel"
            assert path.read_bytes() == (ROOT / "src/plaina" / path.name).read_bytes()
            artifact = runtime.describe()["artifact_sha256"]
            assert artifact is not None
            file = command(runtime, "file.reference", {"owner": root, "path": str(path)}, "file-" + key)["refs"]["file"]
            capture = command(runtime, "source.capture", {"file": file}, "capture-" + key)["refs"]["capture"]
            code = codes[key] = {"source": capture, "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
                                 "artifact_sha256": artifact, "entrypoint": "unused"}
            assert runtime.read({"kind": "capture", "capture": capture})["value"]["value"].encode() == path.read_bytes()
            body = {"text": lambda: text_definition(code),
                    "decode": lambda: node_library.node_definition(code, "decode_json"),
                    "pack": lambda: zip_pack.pack_definition(code),
                    "hex": lambda: hex_nodes.hex_definition(code, "encode")}[key]()
            ref = command(runtime, "definition.put", {"body": body}, "definition-" + key)["refs"]["definition"]
            definitions[key] = {"ref": ref, "revision": runtime.inspect(ref)["revision"]}
        edits = []
        for key, definition in definitions.items():
            child = {"key": key, "definition": definition, "settings": {}}
            if key == "text":
                child["initial_state"] = {"text": json.dumps(ENTRIES)}
            edits.append({"kind": "add", "child": child})
        for source, target in [("text", "decode"), ("decode", "pack"), ("pack", "hex")]:
            edits.append({"kind": "connect", "binding": {
                "source": {"child": source, "port": "value"}, "target": {"child": target, "port": "input"},
                "order": 0, "read": "current"}})
        refs = command(runtime, "graph.edit", {"composition": root,
            "expected_revision": runtime.inspect(root)["body"]["graph_revision"], "edits": edits}, "wire")["refs"]
        assert rows(runtime)["executions"] == []
        yield runtime, refs, definitions, codes


def change(runtime, node, entries, identity):
    command(runtime, "state.compare_set", {"instance": node,
        "expected_revision": runtime.inspect(node)["body"]["state_revision"],
        "value": {"text": json.dumps(entries)}}, identity)


def test_wrong_tag_refuses_before_occurrence_and_preserves_sources(workflow):
    runtime, refs, _, _ = workflow
    args = submission(runtime, refs["pack"])
    args["inputs"] = {"input": {"kind": "text", "value": "private-payload"}}
    before = rows(runtime)
    receipt = runtime.invoke({"id": "wrong-tag", "op": "execution.submit", "args": args})
    assert receipt["disposition"] == "rejected" and receipt["refs"] == {}
    assert receipt["error"]["code"] == "invalid_command"
    assert "private-payload" not in str(receipt)
    assert rows(runtime)["executions"] == []
    assert {key: value for key, value in rows(runtime).items() if key.startswith("source_")} == {
        key: value for key, value in before.items() if key.startswith("source_")}


def test_installed_text_decode_pack_hex_retains_revisions_topology_and_reopens(workflow, monkeypatch):
    runtime, refs, definitions, codes = workflow
    workspace = runtime.workspace.path
    before = rows(runtime)
    preview = runtime.evaluate({"node": refs["pack"], "port": "value"})
    readback(preview["value"]["value"], ["payload.bin", "empty.txt"], [b"\x00\xff\x80\r\n", b""],
             [0xAC697D3F, 0])
    hex_preview = runtime.evaluate({"node": refs["hex"], "port": "value"})
    assert bytes.fromhex(hex_preview["value"]["value"]) == bytes(preview["value"]["value"])
    assert rows(runtime) == before
    args = submission(runtime, refs["pack"])
    receipt = command(runtime, "execution.submit", args, "original")
    execution = runtime.inspect(receipt["refs"]["execution"])["body"]
    assert execution["status"] == "succeeded" and len(rows(runtime)["executions"]) == 1
    assert execution["inputs"] == {"input": {"value": tagged(ENTRIES), "sources": preview["sources"][:-1]}}
    assert execution["outputs"] == {"value": preview}
    assert execution["definition"] == definitions["pack"]
    closure = runtime.inspect(execution["closure"])["body"]["nodes"]
    for key, entrypoint in [("text", "plaina.text:text"), ("decode", "execute_decode_json"), ("pack", "execute_pack")]:
        assert closure[refs[key]["object"]]["definition"]["implementation"]["code"] == {
            **codes[key], "entrypoint": entrypoint}
    parent = closure[refs["pack"]["object"]]["instance"]["owner"]
    assert closure[parent["object"]]["definition"]["implementation"]["bindings"] == [
        {"source": {"child": source, "port": "value"},
         "target": {"child": target, "port": "input"}, "order": 0, "read": "current"}
        for source, target in [("text", "decode"), ("decode", "pack"), ("pack", "hex")]]
    original = saved(runtime, receipt)
    assert original == preview
    hex_run = command(runtime, "execution.submit", submission(runtime, refs["hex"]), "hex")
    assert saved(runtime, hex_run) == hex_preview
    assert len(rows(runtime)["executions"]) == 2
    state = original["sources"][0]
    assert state == {"kind": "state", "ref": refs["text"],
                     "revision": runtime.inspect(refs["text"])["body"]["state_revision"]}
    change(runtime, refs["text"], [{"name": "new.bin", "octets": [0]}], "edit")
    before = rows(runtime)
    fresh_preview = runtime.evaluate({"node": refs["pack"], "port": "value"})
    readback(fresh_preview["value"]["value"], ["new.bin"], [b"\x00"], [0xD202EF8D])
    assert rows(runtime) == before and fresh_preview["sources"][0] != state
    fresh = command(runtime, "execution.submit", args, "fresh")
    assert saved(runtime, fresh) == fresh_preview
    assert saved(runtime, receipt) == original
    assert runtime.inspect(receipt["refs"]["execution"])["body"] == execution
    runtime.close()
    with open_workspace(workspace) as reopened:
        def unexpected(*args, **kwargs):
            pytest.fail("Saved output or command replay reevaluated code/read a source")

        monkeypatch.setattr(reopened, "_leaf", unexpected)
        monkeypatch.setattr(reopened.sources, "read", unexpected)
        before = rows(reopened)
        assert saved(reopened, receipt) == original
        assert saved(reopened, hex_run) == hex_preview
        assert saved(reopened, fresh) == fresh_preview
        assert reopened.inspect(receipt["refs"]["execution"])["body"] == execution
        assert command(reopened, "execution.submit", args, "original") == receipt
        assert rows(reopened) == before and len(before["executions"]) == 3


@pytest.mark.parametrize("later", [{"name": "../private-payload", "octets": []},
                                   {"name": "later.bin", "octets": [0, True]}], ids=["name", "octet"])
def test_well_typed_failure_correction_retains_both_occurrences_after_reopen(workflow, later, monkeypatch):
    runtime, refs, _, _ = workflow
    workspace = runtime.workspace.path
    bad = ENTRIES + [later]
    change(runtime, refs["text"], bad, "bad-input")
    before = rows(runtime)
    assert runtime.evaluate({"node": refs["pack"], "port": "value"})["error"]["code"] == "invalid_command"
    assert rows(runtime) == before
    args = submission(runtime, refs["pack"])
    receipt = command(runtime, "execution.submit", args, "failed")
    failed = runtime.inspect(receipt["refs"]["execution"])["body"]
    assert failed["status"] == "failed" and failed["outputs"] is None
    assert failed["error"] == {"code": "invalid_command", "message": "ZIP packaging rejected", "refs": [], "evidence": []}
    assert failed["inputs"]["input"]["value"] == tagged(bad)
    assert saved(runtime, receipt)["error"]["code"] == "execution_unsuccessful"
    change(runtime, refs["text"], ENTRIES, "correct")
    success = command(runtime, "execution.submit", args, "corrected")
    result = saved(runtime, success)
    readback(result["value"]["value"], ["payload.bin", "empty.txt"], [b"\x00\xff\x80\r\n", b""], [0xAC697D3F, 0])
    assert result["sources"][0] != failed["inputs"]["input"]["sources"][0]
    runtime.close()
    with open_workspace(workspace) as reopened:
        def unexpected(*args, **kwargs):
            pytest.fail("Replay reevaluated ZIP writer")

        monkeypatch.setattr(reopened, "_leaf", unexpected)
        before = rows(reopened)
        assert reopened.inspect(receipt["refs"]["execution"])["body"] == failed
        assert saved(reopened, receipt)["error"]["code"] == "execution_unsuccessful"
        assert saved(reopened, success) == result
        assert command(reopened, "execution.submit", args, "failed") == receipt
        assert rows(reopened) == before and len(before["executions"]) == 2
