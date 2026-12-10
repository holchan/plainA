"""Literal oracles and installed-source workflows through real SQLite/FileStore."""

from contextlib import closing
from copy import deepcopy
import hashlib
import importlib
import json
import math
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys

import pytest

from plaina.api import ApiError
from plaina.definitions import text_definition
import plaina.json_projection as projection
import plaina.node_library as library
from plaina.runtime import open_workspace
from plaina.serialization import Limits, encode_json
from plaina.sources import FileStore
from test_node_library import (add, command, connect, edit, evaluate, execution_count,
                               file_sink, json_value, output_request, put, submission,
                               text_value)


ROOT = Path(__file__).resolve().parents[1]
LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=16384)
PROFILES = '[{"profile":{"name":"Ada"}},{"profile":{"name":null}},{"profile":{"name":"Ada"}}]'


def test_candidate_wheel_install_and_source_identity(tmp_path):
    candidate = tmp_path / "candidate"
    candidate.mkdir()
    shutil.copytree(ROOT / "src", candidate / "src", ignore=shutil.ignore_patterns("__pycache__"))
    for name in ("pyproject.toml", "README.md"):
        shutil.copy2(ROOT / name, candidate / name)
    wheels, target = tmp_path / "wheels", tmp_path / "target"
    env = {**os.environ, "TEMP": str(tmp_path), "TMP": str(tmp_path),
           "PYTHONDONTWRITEBYTECODE": "1"}

    def pip(*args):
        result = subprocess.run([sys.executable, "-B", "-m", "pip", "--no-cache-dir", *args],
                                cwd=tmp_path, env=env,
                                capture_output=True, text=True)
        assert result.returncode == 0, result.stdout + result.stderr

    pip("wheel", "--no-index", "--no-deps", "--no-build-isolation",
        "--wheel-dir", str(wheels), str(candidate))
    wheel, = wheels.glob("*.whl")
    pip("install", "--no-index", "--no-deps", "--target", str(target), str(wheel))
    env["PYTHONPATH"] = str(target)
    result = subprocess.run([sys.executable, "-B", "-c", '''
import hashlib, sys
from pathlib import Path
import plaina.json_projection as p
from plaina.runtime import open_workspace
assert Path(p.__file__).resolve().is_relative_to(Path(sys.argv[1]))
assert Path(p.__file__).read_bytes() == Path(sys.argv[2]).read_bytes()
assert p.project_values([{'profile': {'name': 'Ada'}}, {'profile': {'name': None}},
                         {'profile': {'name': 'Ada'}}], ['profile', 'name']) == ['Ada', None, 'Ada']
with open_workspace(Path(sys.argv[3])) as runtime:
    assert runtime.describe()['artifact_sha256'] == hashlib.sha256(Path(sys.argv[4]).read_bytes()).hexdigest()
''', str(target), str(ROOT / "src/plaina/json_projection.py"), str(tmp_path / "workspace"), str(wheel)],
        cwd=tmp_path, env=env, capture_output=True, text=True)
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize("values,path,expected", [
    ([{"profile": {"name": "Ada"}}, {"profile": {"name": None}},
      {"profile": {"name": "Ada"}}], ["profile", "name"], ["Ada", None, "Ada"]),
    ([[0, False], ["x", None]], [1], [False, None]),
    ([{"": {"0": {"__proto__": {"a/b": {"a.b": [None, False]}}}}}],
     ["", "0", "__proto__", "a/b", "a.b"], [[None, False]]),
    ([{"x": {"$ref": "opaque/missing"}}, {"x": []}], ["x"], [{"$ref": "opaque/missing"}, []]),
    ([1, None, False, {"a": [2]}], [], [1, None, False, {"a": [2]}]),
    ([], [], []),
    ([], ["absent", 999], []),
    ([{"e\u0301": "first", "\u00e9": "second"}], ["e\u0301"], ["first"]),
    ([{" ": " \t\r\n\x00"}], [" "], [" \t\r\n\x00"]),
])
def test_literal_record_and_column_results(values, path, expected):
    assert projection.project_values(values, path) == expected


def test_number_types_signs_and_independent_mutations():
    shared = [0, 0.0, -0.0, 1, 1.0, False]
    values = [{"x": shared}, {"x": shared}]
    first = projection.project_values(values, ["x"])
    second = projection.project_values(values, ["x"])
    assert first == [[0, 0.0, -0.0, 1, 1.0, False], [0, 0.0, -0.0, 1, 1.0, False]]
    assert [type(v) for v in first[0]] == [int, float, float, int, float, bool]
    assert math.copysign(1, first[0][1]) == 1
    assert math.copysign(1, first[0][2]) == -1
    first[0].append("changed")
    shared.clear()
    assert first[1] == [0, 0.0, -0.0, 1, 1.0, False]
    assert second == [[0, 0.0, -0.0, 1, 1.0, False], [0, 0.0, -0.0, 1, 1.0, False]]
    original = [{"a": [False]}]
    whole = projection.project_values(original, [])
    whole[0]["a"].append(None)
    assert original == [{"a": [False]}]


class ListSubclass(list):
    pass


class DictSubclass(dict):
    pass


class StringSubclass(str):
    pass


class IntSubclass(int):
    pass


class FloatSubclass(float):
    pass


@pytest.mark.parametrize("values,path,error", [
    (None, [], "invalid_command"), ({}, [], "invalid_command"), ((1,), [], "invalid_command"),
    (ListSubclass(), [], "invalid_command"), ([], ListSubclass(), "invalid_command"),
    ([], "a.b", "invalid_command"), ([], (), "invalid_command"),
    ([], [True], "invalid_command"), ([], [-1], "invalid_command"),
    ([], [1.0], "invalid_command"), ([], [None], "invalid_command"),
    ([], [StringSubclass("x")], "invalid_command"), ([], [IntSubclass(0)], "invalid_command"),
    ([], ["\ud800"], "invalid_utf8"),
    ([{"x": 1, "unused": "\udfff"}], ["x"], "invalid_utf8"),
    ([{"x": 1}, {"x": 2, "unused": float("nan")}], ["x"], "invalid_command"),
    ([float("inf")], [], "invalid_command"), ([float("-inf")], [], "invalid_command"),
    ([{"x": 1}, {"x": 2, "unused": (1,)}], ["x"], "invalid_command"),
    ([{"x": 1}, {1: 2}], ["x"], "invalid_command"),
    ([DictSubclass(x=1)], ["x"], "invalid_command"),
    ([ListSubclass([1])], [], "invalid_command"),
    ([StringSubclass("x")], [], "invalid_command"),
    ([IntSubclass(1)], [], "invalid_command"), ([FloatSubclass(1)], [], "invalid_command"),
    ([b"x"], [], "invalid_command"), ([{1}], [], "invalid_command"),
    ([{"x": 1}, {}], ["x"], "invalid_selection"),
    ([{"x": 1}, []], ["x"], "invalid_selection"),
    ([[0], []], [0], "invalid_selection"),
    ([[0], {"0": 1}], [0], "invalid_selection"),
    ([{"x": None}], ["x", "y"], "invalid_selection"),
    ([[0]], [10**100], "invalid_selection"),
    ([], [10**5000], "size_limit"), ([10**5000], [], "size_limit"),
    ([], [1 << 300000], "size_limit"),
])
def test_whole_request_refusal_and_separate_correction(values, path, error):
    with pytest.raises(ApiError) as raised:
        projection.project_values(values, path)
    assert raised.value.error == {"code": error, "message": {
        "invalid_command": "Projection requires JSON records and a literal path",
        "invalid_selection": "Projection path must select a value in every record",
        "invalid_utf8": "Projection requires strict Unicode",
        "size_limit": "Projection exceeds its resource limits",
    }[error], "refs": [], "evidence": []}
    assert projection.project_values([{"x": None}], ["x"]) == [None]


def test_cycles_and_invalid_unselected_later_fields_precede_selection():
    cyclic = []
    cyclic.append(cyclic)
    for invalid, expected in ((cyclic, "invalid_command"),
                              ({"unused": "\ud800"}, "invalid_utf8")):
        with pytest.raises(ApiError) as raised:
            projection.project_values([{}, invalid], ["missing"])
        assert raised.value.error["code"] == expected
    assert cyclic[0] is cyclic
    rows = [{"x": [1]}, {}]
    before = deepcopy(rows)
    previous = projection.project_values([{"x": [2]}], ["x"])
    with pytest.raises(ApiError):
        projection.project_values(rows, ["x"])
    assert rows == before
    assert previous == [[2]]


def test_inclusive_counts_path_depth_value_and_wire_budgets():
    assert projection.project_values([None] * 1024, []) == [None] * 1024
    assert projection.project_values([], ["x"] * 32) == []
    # Combined object has 5 occurrences before rows: object, two keys, two lists.
    rows = [[0] * 1022 for _ in range(15)] + [[0] * 1033]
    assert len(encode_json({"values": rows, "path": []}, limits=LIMITS)) < 65536
    result = projection.project_values(rows, [])
    assert len(result) == 16 and result[0] == [0] * 1022 and result[-1] == [0] * 1033
    rows[-1].append(0)
    # 5 + 15 * 1023 + 1034 == 16384; the appended value is one over.
    with pytest.raises(ApiError) as raised:
        projection.project_values(rows, [])
    assert raised.value.error["code"] == "size_limit"
    nested = None
    for _ in range(14):
        nested = [nested]
    assert projection.project_values([nested], []) == [nested]
    # request object + values array + 14 nested arrays is exactly depth 16.
    for values, path in (([None] * 1025, []), ([], ["x"] * 33), ([[nested]], [])):
        with pytest.raises(ApiError) as raised:
            projection.project_values(values, path)
        assert raised.value.error["code"] == "size_limit"
    # Exact compact UTF-8 size, including the complete combined envelope.
    text = "x" * 65511
    assert len(encode_json({"values": [text], "path": []}, limits=LIMITS)) == 65536
    assert projection.project_values([text], []) == [text]
    for values, path in (([text + "x"], []), ([{"x": None, "unused": text}], ["x"])):
        with pytest.raises(ApiError) as raised:
            projection.project_values(values, path)
        assert raised.value.error["code"] == "size_limit"
    assert projection.project_values(["\u00e9" * 32755 + "x"], []) == ["\u00e9" * 32755 + "x"]
    with pytest.raises(ApiError) as raised:
        projection.project_values(["\u00e9" * 32756], [])
    assert raised.value.error["code"] == "size_limit"


def database_rows(runtime):
    with closing(sqlite3.connect(runtime.workspace.database)) as db:
        tables = db.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name").fetchall()
        return {name: sorted(db.execute('SELECT * FROM "' + name.replace('"', '""') + '"').fetchall(), key=repr)
                for (name,) in tables}


def captured_code(runtime, root, module):
    assert isinstance(runtime.sources, FileStore)
    artifact = runtime.describe()["artifact_sha256"]
    assert artifact is not None, "Use the isolated installed candidate on PYTHONPATH"
    source = Path(module.__file__).resolve()
    assert source.read_bytes() == (ROOT / "src/plaina" / source.name).read_bytes()
    file = command(runtime, "file.reference", {"owner": root, "path": str(source)})["refs"]["file"]
    capture = command(runtime, "source.capture", {"file": file})["refs"]["capture"]
    assert runtime.read({"kind": "capture", "capture": capture})["value"] == text_value(source.read_bytes().decode("utf-8"))
    return {"source": capture, "sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
            "artifact_sha256": artifact, "entrypoint": "unused"}


def setup_graph(runtime, sink, document=PROFILES, path=None):
    root = command(runtime, "composition.create", {"name": "Project records"})["refs"]["composition"]
    codes = {"project": captured_code(runtime, root, projection),
             "library": captured_code(runtime, root, library),
             "text": captured_code(runtime, root, importlib.import_module("plaina.text"))}
    codes["text"]["entrypoint"] = "plaina.text:text"
    definitions = {"project": put(runtime, projection.projection_definition(codes["project"])),
                   "text": put(runtime, text_definition(codes["text"]))}
    definitions.update({name: put(runtime, library.node_definition(codes["library"], name))
                        for name in ("decode_json", "encode_json")})
    definitions["sink"] = file_sink(runtime, codes["library"])
    for name, source, entrypoint in (("project", "project", "execute_project"),
                                    ("text", "text", "plaina.text:text"),
                                    ("decode_json", "library", "execute_decode_json"),
                                    ("encode_json", "library", "execute_encode_json")):
        stored = runtime.inspect(definitions[name]["ref"])
        assert stored["revision"] == definitions[name]["revision"]
        assert stored["body"]["implementation"]["code"] == {**codes[source], "entrypoint": entrypoint}
        capture = runtime.inspect(codes[source]["source"])
        assert capture["revision"] == codes[source]["sha256"]
    assert execution_count(runtime) == 0
    refs = edit(runtime, root, [add("text", definitions["text"], state={"text": document}),
        add("decode", definitions["decode_json"]),
        add("project", definitions["project"], {"path": json_value(["profile", "name"] if path is None else path)}),
        add("encode", definitions["encode_json"]), add("sink", definitions["sink"], {"sink": str(sink)})])
    assert execution_count(runtime) == 0
    edit(runtime, root, [connect("text", "decode"), connect("decode", "project"),
                         connect("project", "encode"), connect("encode", "sink")])
    assert runtime.inspect(root)["body"]["graph"]["actions"] == []
    assert execution_count(runtime) == 0
    return root, refs, definitions, codes


def set_text(runtime, node, text):
    command(runtime, "state.compare_set", {"instance": node,
        "expected_revision": runtime.inspect(node)["body"]["state_revision"], "value": {"text": text}})


def request(runtime, node, identity, inputs=None):
    return {"id": identity, "op": "execution.submit", "args": submission(runtime, node, inputs)}


def test_declaration_is_detached_and_schemas_match_existing_ports():
    # A syntactically shaped but nonexistent source proves construction does no I/O.
    code = {"source": {"workspace": "unopened", "object": "missing"}, "sha256": "a" * 64,
            "artifact_sha256": "b" * 64, "entrypoint": "original"}
    before = deepcopy(code)
    body = projection.projection_definition(code)
    assert code == before
    assert body["implementation"] == {"kind": "python", "code": {**before, "entrypoint": "execute_project"}}
    assert body["execution"] == {"behavior": "pure", "effects": []}
    assert body["state"] == {"schema": {"type": "object", "additionalProperties": False}, "initial": {}}
    assert body["defaults"] == {}
    ports = {p["id"]: p for p in body["ports"]}
    assert set(ports) == {"input", "path", "run", "value"}
    for key in ("input", "path", "value"):
        assert ports[key]["mode"] == "value" and ports[key]["cardinality"] == "one"
        assert ports[key]["direction"] == ("out" if key == "value" else "in")
    assert ports["run"] == {"id": "run", "direction": "in", "mode": "action",
                            "cardinality": "one", "type": {"type": "null"}}
    select = {p["id"]: p for p in library.node_definition(code, "select")["ports"]}
    decode = {p["id"]: p for p in library.node_definition(code, "decode_json")["ports"]}
    encode = {p["id"]: p for p in library.node_definition(code, "encode_json")["ports"]}
    assert ports["input"]["type"] == ports["value"]["type"] == select["input"]["type"] == decode["value"]["type"] == encode["input"]["type"]
    assert ports["path"]["type"] == select["path"]["type"]
    body["implementation"]["code"]["source"]["object"] = "changed"
    ports["input"]["type"]["properties"]["value"]["type"] = "array"
    assert code == before
    assert ports["value"]["type"]["properties"]["value"] == {}


@pytest.mark.parametrize("document,records,path,expected,wire,replacement,later", [
    (PROFILES, [{"profile": {"name": "Ada"}}, {"profile": {"name": None}}, {"profile": {"name": "Ada"}}],
     ["profile", "name"], ["Ada", None, "Ada"], '["Ada",null,"Ada"]',
     '[{"profile":{"name":"Grace"}}]', ["Grace"]),
    ('[[0,false],["x",null]]', [[0, False], ["x", None]], [1], [False, None], '[false,null]',
     '[["new",[1,null]]]', [[1, None]]),
], ids=["profiles", "table-column"])
def test_runtime_capture_preview_edit_reopen_replay_and_explicit_sink(
        tmp_path, monkeypatch, document, records, path, expected, wire, replacement, later):
    workspace, sink = tmp_path / "workspace", tmp_path / "sink.json"
    sink.write_bytes(b"sentinel:")
    calls = []
    encoder = json.JSONEncoder.iterencode

    def counted_encoder(self, value, _one_shot=False):
        if type(value) is dict and set(value) == {"values", "path"}:
            calls.append(True)
        return encoder(self, value, _one_shot)

    # Observe the real serialization boundary even when Runtime reuses retained
    # modules. Delegate every validation, byte and persistence operation.
    monkeypatch.setattr(json.JSONEncoder, "iterencode", counted_encoder)
    sentinels = {Path(m.__file__): Path(m.__file__).read_bytes()
                 for m in (projection, library, importlib.import_module("plaina.text"))}
    with open_workspace(workspace) as runtime:
        root, refs, definitions, codes = setup_graph(runtime, sink, document, path)
        assert not calls
        assert all(p.read_bytes() == data for p, data in sentinels.items())
        baseline = database_rows(runtime)
        for _ in range(3):
            assert evaluate(runtime, refs["project"])["value"] == json_value(expected)
            assert evaluate(runtime, refs["encode"])["value"] == text_value(wire)
        assert len(calls) == 6
        assert database_rows(runtime) == baseline
        assert execution_count(runtime) == 0 and sink.read_bytes() == b"sentinel:"
        evaluated = len(calls)
        if path == ["profile", "name"]:
            guide = (ROOT / "docs/json-projection.md").read_text("utf-8")
            example = guide.split("```python\n")[2].split("```", 1)[0]
            namespace = {"runtime": runtime, "node": refs["project"]}
            exec(compile(example, "docs/json-projection.md", "exec"), namespace)
            original_request, receipt = namespace["command"], namespace["receipt"]
            assert len(calls) == evaluated + 2  # documented preview and deliberate run
        else:
            original_request = request(runtime, refs["project"], "original")
            receipt = runtime.invoke(original_request)
            assert len(calls) == evaluated + 1
        assert receipt["disposition"] == "accepted" and receipt["error"] is None
        evidence = runtime.inspect(receipt["refs"]["execution"])["body"]
        assert evidence["status"] == "succeeded"
        assert evidence["target"] == {"node": refs["project"], "port": "run"}
        assert execution_count(runtime) == 1
        assert list(evidence["inputs"]) == ["input", "path"]
        state_revision = runtime.inspect(refs["text"])["body"]["state_revision"]
        sources = [{"kind": "state", "ref": refs["text"], "revision": state_revision},
                   {"kind": "definition", **definitions["text"]},
                   {"kind": "definition", **definitions["decode_json"]}]
        assert evidence["inputs"] == {
            "input": {"value": json_value(records), "sources": sources},
            "path": {"value": json_value(path), "sources": []}}
        saved = runtime.read(output_request(receipt))
        assert saved == {"value": json_value(expected), "sources": sources + [
            {"kind": "definition", **definitions["project"]}]}
        assert evidence["outputs"] == {"value": saved}
        assert sink.read_bytes() == b"sentinel:"
        set_text(runtime, refs["text"], replacement)
        assert execution_count(runtime) == 1
        before_preview = database_rows(runtime)
        assert evaluate(runtime, refs["project"])["value"] == json_value(later)
        assert database_rows(runtime) == before_preview
        later_receipt = command(runtime, "execution.submit", submission(runtime, refs["project"]), "later")
        assert runtime.read(output_request(later_receipt))["value"] == json_value(later)
        assert runtime.read(output_request(receipt)) == saved
        assert runtime.inspect(receipt["refs"]["execution"])["body"] == evidence
        assert sink.read_bytes() == b"sentinel:" and execution_count(runtime) == 2
        assert all(p.read_bytes() == data for p, data in sentinels.items())
        closed_rows = database_rows(runtime)
    with open_workspace(workspace) as runtime:
        before = database_rows(runtime)
        assert before == closed_rows
        evaluated = len(calls)
        assert runtime.read(output_request(receipt)) == saved
        assert runtime.inspect(receipt["refs"]["execution"])["body"] == evidence
        assert runtime.invoke(original_request) == receipt
        conflict = deepcopy(original_request)
        conflict["args"]["inputs"] = {"path": json_value([])}
        assert runtime.invoke(conflict)["error"]["code"] == "command_conflict"
        assert len(calls) == evaluated
        assert database_rows(runtime) == before
        assert sink.read_bytes() == b"sentinel:"
        sink_request = request(runtime, refs["sink"], "write-once")
        sink_receipt = runtime.invoke(sink_request)
        assert sink_receipt["error"] is None
        assert runtime.inspect(sink_receipt["refs"]["execution"])["body"]["status"] == "succeeded"
        expected_bytes = b'sentinel:["Grace"]' if path == ["profile", "name"] else b'sentinel:[[1,null]]'
        assert sink.read_bytes() == expected_bytes and execution_count(runtime) == 3
        after_sink = database_rows(runtime)
        evaluated = len(calls)
        assert runtime.invoke(sink_request) == sink_receipt
        assert runtime.invoke(original_request) == receipt
        assert runtime.read(output_request(receipt)) == saved
        assert len(calls) == evaluated and database_rows(runtime) == after_sink
        assert sink.read_bytes() == expected_bytes


@pytest.mark.parametrize("settings,overrides,error", [
    ({}, {}, "missing_port"),
    ({"input": json_value([])}, {}, "missing_port"),
    ({"input": text_value("private-payload"), "path": json_value([])}, {}, "invalid_result"),
    ({"input": json_value([]), "path": text_value("private-payload")}, {}, "invalid_result"),
    ({"input": json_value([]), "path": json_value([True])}, {}, "invalid_result"),
    ({"input": json_value([]), "path": json_value([-1])}, {}, "invalid_result"),
    ({"input": json_value([]), "path": json_value("private-payload")}, {}, "invalid_result"),
    ({}, {"input": text_value("private-payload"), "path": json_value([])}, "invalid_command"),
])
def test_runtime_pre_admission_refusals(tmp_path, settings, overrides, error):
    with open_workspace(tmp_path / "workspace") as runtime:
        root = command(runtime, "composition.create", {"name": "Admission"})["refs"]["composition"]
        code = captured_code(runtime, root, projection)
        definition = put(runtime, projection.projection_definition(code))
        node = edit(runtime, root, [add("project", definition, settings)])["project"]
        before = database_rows(runtime)
        result = runtime.invoke(request(runtime, node, "refused", overrides))
        assert result["disposition"] == "rejected" and result["error"]["code"] == error
        assert result["refs"] == {} and execution_count(runtime) == 0
        assert "private-payload" not in str(result)
        after = database_rows(runtime)
        # A refusal registers only the command and its rejection receipt.
        changed = {table for table in before if before[table] != after[table]}
        assert changed == {"commands", "receipts"}
        assert runtime.invoke(request(runtime, node, "refused", overrides)) == result
        assert database_rows(runtime) == after


@pytest.mark.parametrize("document,path,error,correction,new_path", [
    ('42', [], "invalid_command", '[false,null]', []),
    ('[{"x":1},{}]', ["x"], "invalid_selection", '[{"x":1},{"x":null}]', ["x"]),
    ('[{"x":1},[]]', ["x"], "invalid_selection", '[{"x":1},{"x":null}]', ["x"]),
    ('[{"x":1},{"x":null}]', ["wrong"], "invalid_selection", '[{"x":1},{"x":null}]', ["x"]),
    ('[null]', ["x"] * 33, "size_limit", '[false,null]', []),
    ('["' + 'x' * 65512 + '"]', [], "size_limit", '[false,null]', []),
    ('[' + ','.join(['null'] * 1025) + ']', [], "size_limit", '[false,null]', []),
    ('[' * 16 + 'null' + ']' * 16, [], "size_limit", '[false,null]', []),
    (json.dumps([[0] * 1022 for _ in range(15)] + [[0] * 1034]), [], "size_limit", '[false,null]', []),
    ('[{"x":null,"unused":"' + 'x' * 65500 + '"}]', ["x"], "size_limit", '[{"x":1},{"x":null}]', ["x"]),
], ids=["scalar", "later-missing", "later-container", "correct-path", "path-limit", "byte-limit",
        "row-limit", "depth-limit", "value-limit", "unselected-byte-limit"])
def test_runtime_failed_boundary_correction_and_durable_evidence(
        tmp_path, document, path, error, correction, new_path):
    workspace, sink = tmp_path / "workspace", tmp_path / "sink.json"
    sink.write_bytes(b"unchanged")
    with open_workspace(workspace) as runtime:
        root, refs, _, _ = setup_graph(runtime, sink, document, path)
        before = database_rows(runtime)
        assert evaluate(runtime, refs["project"])["error"]["code"] == error
        assert database_rows(runtime) == before
        original_request = request(runtime, refs["project"], "failed")
        receipt = runtime.invoke(original_request)
        assert receipt["disposition"] == "accepted" and receipt["error"] is None
        failed = runtime.inspect(receipt["refs"]["execution"])["body"]
        assert failed["status"] == "failed" and failed["outputs"] is None
        assert failed["error"] == {"code": error, "message": {
            "invalid_command": "Projection requires JSON records and a literal path",
            "invalid_selection": "Projection path must select a value in every record",
            "size_limit": "Projection exceeds its resource limits",
        }[error], "refs": [], "evidence": []}
        assert failed["inputs"]["input"]["value"] == json_value(json.loads(document))
        assert failed["inputs"]["path"] == {"value": json_value(path), "sources": []}
        assert runtime.read(output_request(receipt))["error"]["code"] == "execution_unsuccessful"
        assert execution_count(runtime) == 1 and sink.read_bytes() == b"unchanged"
        set_text(runtime, refs["text"], correction)
        edit(runtime, root, [{"kind": "settings", "child": "project", "settings": {"path": json_value(new_path)}}])
        expected = [1, None] if new_path else [False, None]
        assert evaluate(runtime, refs["project"])["value"] == json_value(expected)
        corrected = command(runtime, "execution.submit", submission(runtime, refs["project"]), "corrected")
        assert runtime.inspect(corrected["refs"]["execution"])["body"]["status"] == "succeeded"
        assert runtime.read(output_request(corrected))["value"] == json_value(expected)
        assert execution_count(runtime) == 2 and sink.read_bytes() == b"unchanged"
        rows = database_rows(runtime)
    with open_workspace(workspace) as runtime:
        assert runtime.inspect(receipt["refs"]["execution"])["body"] == failed
        assert runtime.read(output_request(receipt))["error"]["code"] == "execution_unsuccessful"
        assert runtime.read(output_request(corrected))["value"] == json_value(expected)
        assert runtime.invoke(original_request) == receipt
        assert database_rows(runtime) == rows
        assert execution_count(runtime) == 2 and sink.read_bytes() == b"unchanged"


@pytest.mark.parametrize("field,error", [("sha256", "integrity_error"), ("artifact_sha256", "invalid_version")])
def test_runtime_real_source_and_artifact_refusals(tmp_path, field, error):
    with open_workspace(tmp_path / "workspace") as runtime:
        root = command(runtime, "composition.create", {"name": "Integrity"})["refs"]["composition"]
        code = captured_code(runtime, root, projection)
        code[field] = "0" * 64
        result = runtime.invoke({"id": "bad-code", "op": "definition.put",
                                 "args": {"body": projection.projection_definition(code)}})
        assert result["error"]["code"] == error
        assert execution_count(runtime) == 0


def test_runtime_cumulative_observation_budget_remains_enforced(tmp_path):
    workspace, sink = tmp_path / "workspace", tmp_path / "sink.json"
    sink.write_bytes(b"untouched")
    payload = "x" * 60000
    with open_workspace(workspace) as runtime:
        root, refs, definitions, _ = setup_graph(runtime, sink, '["' + payload + '"]', [])
        edits = []
        previous = "project"
        for index in range(17):
            key = "copy" + str(index)
            edits += [add(key, definitions["project"], {"path": json_value([])}), connect(previous, key)]
            previous = key
        chain = edit(runtime, root, edits)
        before = database_rows(runtime)
        assert evaluate(runtime, chain["copy10"])["value"] == json_value([payload])
        assert evaluate(runtime, chain["copy16"])["error"] == {
            "code": "size_limit", "message": "Evaluation exceeds its cumulative value budget",
            "refs": [], "evidence": []}
        assert database_rows(runtime) == before
        refused_request = request(runtime, chain["copy16"], "over-observation-budget")
        refusal = runtime.invoke(refused_request)
        assert refusal["disposition"] == "rejected" and refusal["error"]["code"] == "size_limit"
        assert execution_count(runtime) == 0 and sink.read_bytes() == b"untouched"
        # A fresh direct capture of the valid base output remains available.
        accepted = command(runtime, "execution.submit", submission(runtime, refs["project"]), "within-budget")
        assert runtime.read(output_request(accepted))["value"] == json_value([payload])
        assert runtime.inspect(accepted["refs"]["execution"])["body"]["status"] == "succeeded"
        rows = database_rows(runtime)
    with open_workspace(workspace) as runtime:
        assert runtime.invoke(refused_request) == refusal
        assert runtime.read(output_request(accepted))["value"] == json_value([payload])
        assert database_rows(runtime) == rows
        assert execution_count(runtime) == 1 and sink.read_bytes() == b"untouched"


def test_documented_helper_literals():
    guide = (ROOT / "docs/json-projection.md").read_text("utf-8")
    example = guide.split("```python\n", 1)[1].split("```", 1)[0]
    exec(compile(example, "docs/json-projection.md", "exec"), {})
