"""Literal native paths and retained installed-wheel workspace behavior."""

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

import pytest

from plaina import directories, node_library, path_join, text, value_adapters
from plaina.api import ApiError, validate_record
from plaina.definitions import text_definition
from plaina.path_join import execute_join, join_child_path, path_join_definition
from plaina.runtime import open_workspace
from plaina.serialization import Limits, SerializationError, encode_json
from plaina.sources import FileStore
from test_runtime import add, binding, command, edit, page, port, put, saved, submit


BASE = "C:\\inputs" if os.name == "nt" else "/inputs"
LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=16384)


def refuse(base, components, code):
    with pytest.raises(ApiError) as raised:
        join_child_path(base, components)
    assert raised.value.error == {"code": code, "message": "Child path request rejected",
                                 "refs": [], "evidence": []}


def test_literal_native_oracles_and_base_normalization():
    expected = "C:\\inputs\\reports\\summary.txt" if os.name == "nt" else "/inputs/reports/summary.txt"
    assert join_child_path(BASE, ["reports", "summary.txt"]) == expected
    assert join_child_path(BASE + os.sep + "old" + os.sep + ".." + os.sep, []) == BASE
    assert join_child_path(BASE, ["same", "same"]) == BASE + os.sep + "same" + os.sep + "same"
    names = ["Case spaces ", "\u00e9", "e\u0301", "${name}", "trailing. "]
    assert join_child_path(BASE, names) == BASE + os.sep + os.sep.join(names)
    assert names == ["Case spaces ", "\u00e9", "e\u0301", "${name}", "trailing. "]
    if os.name == "nt":
        assert join_child_path("\\\\server\\share\\old\\..", ["x"]) == "\\\\server\\share\\x"
    else:
        assert join_child_path("//inputs", ["x"]) == "//inputs/x"


def test_invalid_later_components_and_base_are_payload_free():
    for name in ("", ".", "..", "a\x00b", "a/b", "a\\b", "C:later", "D:\\root", "/root", "\\root"):
        refuse(BASE, ["valid-first", name], "invalid_selection")
    for base in ("", "relative", ".", "C:relative", BASE + "\x00private"):
        refuse(base, [], "invalid_selection")
    refuse(BASE, ["valid-first", "\ud800"], "invalid_utf8")
    refuse(BASE + "\udfff", [], "invalid_utf8")


def test_only_builtin_strings_and_lists_are_admitted():
    class String(str):
        pass

    class Array(list):
        pass

    for base in (None, False, Path(BASE), String(BASE)):
        refuse(base, [], "invalid_command")
    for components in (None, "name", ("name",), Array(["name"])):
        refuse(BASE, components, "invalid_command")
    for later in (None, True, 1, {}, [], String("name")):
        refuse(BASE, ["valid-first", later], "invalid_command")


def test_inclusive_component_count_and_complete_path_bounds():
    assert join_child_path(BASE, ["x"] * 256) == BASE + (os.sep + "x") * 256
    refuse(BASE, ["x"] * 257, "size_limit")
    assert join_child_path(BASE, ["\U0001f9ed" * 255]) == BASE + os.sep + "\U0001f9ed" * 255
    refuse(BASE, ["x" * 256], "size_limit")
    exact_base = BASE + "x" * (4096 - len(BASE))
    assert join_child_path(exact_base, []) == exact_base
    refuse(exact_base + "x", [], "size_limit")
    # The normalized base fits, but adding one valid child exceeds the bound.
    refuse(exact_base, ["x"], "size_limit")
    near = BASE + "x" * (4094 - len(BASE))
    assert len(join_child_path(near, ["x"])) == 4096
    refuse(near, ["xx"], "size_limit")
    # UTF-8 is checked even on lexical paths which cannot exist on this host.
    unicode_base = BASE + "\U0001f9ed" * (4096 - len(BASE))
    assert len(join_child_path(unicode_base, []).encode("utf-8")) <= 16384


def test_combined_tagged_request_budget_includes_both_operands():
    # Each operand separately fits the codec, but their tagged request does not.
    base = BASE + "\x01" * (4096 - len(BASE))
    names = ["\x01" * 255] * 27
    encode_json({"kind": "text", "value": base}, limits=LIMITS)
    encode_json({"kind": "json", "value": names}, limits=LIMITS)
    with pytest.raises(SerializationError, match="byte_limit"):
        encode_json({"base": {"kind": "text", "value": base},
                     "components": {"kind": "json", "value": names}}, limits=LIMITS)
    refuse(base, names, "size_limit")
    result = join_child_path(BASE, ["\x01" * 255])
    encode_json({"kind": "text", "value": result}, limits=LIMITS)


def test_retained_abi_and_detached_ordinary_definition():
    inputs = {"base": {"value": {"kind": "text", "value": BASE}, "sources": []},
              "components": {"value": {"kind": "json", "value": ["child"]}, "sources": []}}
    before = deepcopy(inputs)
    assert execute_join(None, inputs) == {"value": {"kind": "text", "value": BASE + os.sep + "child"}}
    assert inputs == before
    malformed = [{}, {**inputs, "extra": None}, {**inputs, "base": inputs["base"]["value"]}]
    for key in inputs:
        wrong = deepcopy(inputs)
        wrong[key]["value"]["kind"] = "json" if key == "base" else "text"
        malformed.append(wrong)
        wrong = deepcopy(inputs)
        wrong[key]["value"]["extra"] = None
        malformed.append(wrong)
        wrong = deepcopy(inputs)
        wrong[key]["sources"] = None
        malformed.append(wrong)
    for request in malformed:
        with pytest.raises(ApiError) as error:
            execute_join(None, request)
        assert error.value.error["code"] == "invalid_command"
    code = {"source": {"workspace": "w", "object": "capture"}, "sha256": "a" * 64,
            "artifact_sha256": "b" * 64, "entrypoint": "unused"}
    original = deepcopy(code)
    definition = path_join_definition(code)
    validate_record("Definition", definition)
    assert code == original
    assert definition["execution"] == {"behavior": "pure", "effects": []}
    assert definition["defaults"] == {}
    assert definition["state"] == {"schema": {"type": "object", "additionalProperties": False}, "initial": {}}
    assert [(p["id"], p["direction"], p["mode"], p["cardinality"]) for p in definition["ports"]] == [
        ("base", "in", "value", "one"), ("components", "in", "value", "one"),
        ("run", "in", "action", "one"), ("value", "out", "value", "one")]
    assert definition["ports"][1]["type"]["properties"]["value"] == {}
    assert definition["ports"][2]["type"] == {"type": "null"}
    definition["implementation"]["code"]["source"]["object"] = "changed"
    assert path_join_definition(code)["implementation"]["code"] == {**original, "entrypoint": "execute_join"}


def test_pure_leaf_never_accesses_native_files_or_launches_work(tmp_path):
    script = r'''
import os, subprocess, sys, threading
from plaina.path_join import join_child_path
def forbidden(*args, **kwargs):
    raise AssertionError("Unexpected I/O or background work")
threading.Thread.start = subprocess.Popen = forbidden
def audit(event, args):
    assert event not in {"open", "os.listdir", "os.scandir", "os.mkdir", "os.remove",
                         "os.rename", "os.rmdir", "subprocess.Popen", "socket.connect"}, event
sys.addaudithook(audit)
os.stat = os.lstat = os.readlink = forbidden
assert join_child_path(sys.argv[1], ["missing", "\u00e9.txt"]) == sys.argv[1] + os.sep + "missing" + os.sep + "\u00e9.txt"
assert "plaina.runtime" not in sys.modules
'''
    result = subprocess.run([sys.executable, "-B", "-c", script, str(tmp_path)],
        cwd=tmp_path, capture_output=True, text=True, timeout=30,
        creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
    assert result.returncode == 0, result.stdout + result.stderr
    assert list(tmp_path.iterdir()) == []


def database_image(runtime):
    with closing(sqlite3.connect(runtime.workspace.database)) as connection:
        return tuple(connection.iterdump())


def execution_count(runtime):
    with closing(sqlite3.connect(runtime.workspace.database)) as connection:
        return connection.execute("SELECT count(*) FROM executions").fetchone()[0]


def publish(runtime, root, module=None, *, content=None, name=None):
    data = Path(module.__file__).read_bytes() if module else content
    if module:
        candidate = Path(__file__).resolve().parents[1] / "src/plaina" / Path(module.__file__).name
        assert not Path(module.__file__).resolve().is_relative_to(candidate.parent)
        assert data == candidate.read_bytes()
    file = command(runtime, "file.create", {"owner": root,
        "relative_path": name or Path(module.__file__).name,
        "content": data.decode("utf-8"), "encoding": "utf-8", "immutable": True})["refs"]["file"]
    capture = command(runtime, "source.capture", {"file": file})["refs"]["capture"]
    assert runtime.read({"kind": "capture", "capture": capture})["value"]["value"].encode("utf-8") == data
    artifact = runtime.describe()["artifact_sha256"]
    assert artifact is not None, "Use the isolated installed-wheel candidate on PYTHONPATH"
    return {"source": capture, "sha256": sha256(data).hexdigest(),
            "artifact_sha256": artifact, "entrypoint": "unused"}


@contextmanager
def no_native_reads(monkeypatch, selected):
    """Keep real Runtime/SQLite/FileStore reads; refuse access to the selected tree."""
    def guarded(original):
        def call(path, *args, **kwargs):
            if isinstance(path, (str, bytes, os.PathLike)):
                native = os.fsdecode(path)
                assert native != str(selected) and not native.startswith(str(selected) + os.sep), native
            return original(path, *args, **kwargs)
        return call

    with monkeypatch.context() as patch:
        for owner, key in ((builtins, "open"), (io, "open"), (os, "open"),
                           (os, "scandir"), (os, "stat"), (os, "lstat"), (os, "readlink")):
            patch.setattr(owner, key, guarded(getattr(owner, key)))
        yield


def install_graph(runtime, root, selected, sentinel):
    codes = {name: publish(runtime, root, module) for name, module in (
        ("join", path_join), ("directory", directories), ("library", node_library),
        ("text", text), ("adapter", value_adapters))}
    sink_code = publish(runtime, root, name="sink.py", content=b'''def execute(context, inputs):
    with open(context.runtime.inspect(context.instance)["body"]["settings"]["path"], "ab") as stream:
        stream.write(b"DOWNSTREAM EFFECT")
    return {"value": inputs["input"]}
''')
    sink = {"ports": [port("input", "in"), port("run", "in", action=True), port("value")],
        "defaults": {}, "execution": {"behavior": "explicit", "effects": ["local_commit"]},
        "state": {"schema": {"type": "object", "additionalProperties": False}, "initial": {}},
        "implementation": {"kind": "python", "code": {**sink_code, "entrypoint": "execute"}}}
    definitions = {"directory": put(runtime, directories.directory_definition(codes["directory"])),
        "select": put(runtime, node_library.node_definition(codes["library"], "select")),
        "base": put(runtime, value_adapters.adapter_definition(codes["adapter"], "json_to_text")),
        "names": put(runtime, text_definition(codes["text"])),
        "decode": put(runtime, node_library.node_definition(codes["library"], "decode_json")),
        "join": put(runtime, path_join_definition(codes["join"])), "sink": put(runtime, sink)}
    refs = edit(runtime, root, [
        add("directory", definitions["directory"], {"request": {"kind": "json", "value": {"path": str(selected)}}}),
        add("select", definitions["select"], {"path": {"kind": "json", "value": ["path"]}}),
        add("base", definitions["base"]),
        add("names", definitions["names"], initial={"text": '["\u00e9.txt"]'}),
        add("decode", definitions["decode"]), add("join", definitions["join"]),
        add("sink", definitions["sink"], {"path": str(sentinel)}),
        binding(("directory", "value"), ("select", "input")),
        binding(("select", "value"), ("base", "input")),
        binding(("names", "value"), ("decode", "input")),
        binding(("base", "value"), ("join", "base")),
        binding(("decode", "value"), ("join", "components")),
        binding(("join", "value"), ("sink", "input"))])["refs"]
    return refs, definitions, codes


def test_installed_composition_capture_correction_and_reopen(tmp_path, monkeypatch):
    selected = tmp_path / "selected"
    selected.mkdir()
    native = selected / "\u00e9.txt"
    original_bytes = "first\r\n\u6771\u4eac\r\n".encode("utf-8")
    native.write_bytes(original_bytes)
    sentinel = tmp_path / "sink.txt"
    sentinel.write_bytes(b"unchanged")
    workspace = tmp_path / "workspace"
    with open_workspace(workspace) as runtime:
        assert isinstance(runtime.sources, FileStore)
        root = page(runtime)
        refs, definitions, codes = install_graph(runtime, root, selected, sentinel)
        assert execution_count(runtime) == 0
        # Wire edits are ordinary authored changes, never a downstream Play.
        edit(runtime, root, [{"kind": "settings", "child": "sink", "settings": {"path": str(sentinel)}}])
        authored_graph = runtime.inspect(root)["body"]["graph"]
        before = database_image(runtime)
        files_before = runtime.sources.query()
        for _ in range(2):
            preview = runtime.evaluate({"node": refs["join"], "port": "value"})
            assert preview["value"] == {"kind": "text", "value": str(native)}
        assert database_image(runtime) == before
        assert runtime.sources.query() == files_before
        assert execution_count(runtime) == 0
        assert sentinel.read_bytes() == b"unchanged"

        request = {"id": "first-child-path", "op": "execution.submit", "args": {
            "target": {"node": refs["join"], "port": "run"},
            "expected_definition": definitions["join"]["revision"], "inputs": {}, "parent": None}}
        first = runtime.invoke(request)
        assert first["disposition"] == "accepted" and first["error"] is None
        first_body = runtime.inspect(first["refs"]["execution"])["body"]
        assert first_body["status"] == "succeeded"
        assert execution_count(runtime) == 1
        assert first_body["inputs"]["base"]["value"] == {"kind": "text", "value": str(selected)}
        assert first_body["inputs"]["components"] == {"value": {"kind": "json", "value": ["\u00e9.txt"]},
            "sources": [{"kind": "state", "ref": refs["names"],
                         "revision": runtime.inspect(refs["names"])["body"]["state_revision"]},
                        {"kind": "definition", **definitions["names"]},
                        {"kind": "definition", **definitions["decode"]}]}
        base_sources = first_body["inputs"]["base"]["sources"]
        assert base_sources[:3] == [{"kind": "definition", **definitions["directory"]},
                                   {"kind": "definition", **definitions["select"]},
                                   {"kind": "definition", **definitions["base"]}]
        assert len(base_sources) == 4 and base_sources[3]["kind"] == "capture"
        assert runtime.read({"kind": "capture", "capture": base_sources[3]["ref"]})["value"] == {
            "kind": "text", "value": str(selected)}
        output = saved(runtime, first)
        assert output == {"value": {"kind": "text", "value": str(native)}, "sources": [
            *base_sources, *first_body["inputs"]["components"]["sources"],
            {"kind": "definition", **definitions["join"]}]}
        closure = runtime.inspect(first_body["closure"])["body"]
        for key in ("directory", "select", "base", "names", "decode", "join", "sink"):
            assert closure["nodes"][refs[key]["object"]]["instance"]["definition"] == definitions[key]
        assert closure["nodes"][refs["join"]["object"]]["definition"]["implementation"]["code"] == {
            **codes["join"], "entrypoint": "execute_join"}
        assert closure["nodes"][root["object"]]["definition"]["implementation"] == authored_graph

        # A path is available data until a separate deliberate File command.
        assert runtime.sources.query() == files_before
        referenced = command(runtime, "file.reference", {"owner": root, "path": output["value"]["value"]})["refs"]["file"]
        capture = command(runtime, "source.capture", {"file": referenced})["refs"]["capture"]
        assert runtime.read({"kind": "capture", "capture": capture})["value"]["value"].encode("utf-8") == original_bytes
        assert native.read_bytes() == original_bytes

        retained = [(first, first_body)]
        for identity, names, status in (("invalid-child", ["ok", ".."], "failed"),
                                        ("corrected-child", ["not-created.txt"], "succeeded")):
            command(runtime, "state.compare_set", {"instance": refs["names"],
                "expected_revision": runtime.inspect(refs["names"])["body"]["state_revision"],
                "value": {"text": json.dumps(names)}})
            revision = runtime.inspect(refs["names"])["body"]["state_revision"]
            count, before = execution_count(runtime), database_image(runtime)
            preview = runtime.evaluate({"node": refs["join"], "port": "value"})
            if status == "failed":
                assert preview["error"]["code"] == "invalid_selection"
            else:
                assert preview["value"] == {"kind": "text", "value": str(selected / "not-created.txt")}
            assert database_image(runtime) == before
            assert execution_count(runtime) == count
            receipt = submit(runtime, refs["join"], identity)
            body = runtime.inspect(receipt["refs"]["execution"])["body"]
            assert body["status"] == status
            assert body["inputs"]["components"]["value"] == {"kind": "json", "value": names}
            assert body["inputs"]["components"]["sources"][0] == {
                "kind": "state", "ref": refs["names"], "revision": revision}
            if status == "failed":
                assert body["outputs"] is None and body["error"]["code"] == "invalid_selection"
            else:
                assert saved(runtime, receipt)["value"] == {"kind": "text", "value": str(selected / "not-created.txt")}
            retained.append((receipt, body))
        assert execution_count(runtime) == 3
        assert saved(runtime, first) == output
        assert sentinel.read_bytes() == b"unchanged"
    # The observed directory disappears. Saved reads and command replay must
    # still work without visiting it or evaluating any producer.
    native.unlink()
    selected.rmdir()
    with open_workspace(workspace) as runtime:
        before = database_image(runtime)
        with no_native_reads(monkeypatch, selected), monkeypatch.context() as patch:
            def forbidden(*args, **kwargs):
                pytest.fail("Saved output or command replay reevaluated a producer")
            patch.setattr(runtime, "evaluate", forbidden)
            from plaina.runtime import Evaluation
            patch.setattr(Evaluation, "output", forbidden)
            assert saved(runtime, first) == output
            assert runtime.invoke(request) == first
            for receipt, body in retained:
                assert runtime.inspect(receipt["refs"]["execution"])["body"] == body
                if body["status"] == "failed":
                    assert saved(runtime, receipt)["error"]["code"] == "execution_unsuccessful"
                else:
                    assert saved(runtime, receipt) == body["outputs"]["value"]
            assert runtime.read({"kind": "capture", "capture": capture})["value"]["value"].encode("utf-8") == original_bytes
        assert database_image(runtime) == before
        assert execution_count(runtime) == 3
        assert sentinel.read_bytes() == b"unchanged"


def test_installed_source_digest_and_artifact_pins_are_enforced(tmp_path):
    with open_workspace(tmp_path / "workspace") as runtime:
        code = publish(runtime, page(runtime), path_join)
        for field, value, expected in (("sha256", "0" * 64, "integrity_error"),
            ("artifact_sha256", "0" * 64, "invalid_version"),
            ("source", {"workspace": "foreign", "object": "missing"}, "missing_reference")):
            receipt = runtime.invoke({"id": "refuse-" + field, "op": "definition.put", "args": {
                "body": path_join_definition({**code, field: value})}})
            assert receipt["disposition"] == "rejected" and receipt["error"]["code"] == expected
        assert execution_count(runtime) == 0
