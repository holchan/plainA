"""Literal projection oracles and installed-source workflows on real persistence.

Run this file as a script to build an isolated wheel and execute the required
suites with only that target on PYTHONPATH. No shared installation is changed.
"""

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
import tempfile

import pytest

from plaina.api import ApiError
from plaina.definitions import text_definition
from plaina.json_projection import (project_values, projection_definition,
                                    project_values_or, projection_or_definition)
import plaina.json_projection as projection
import plaina.node_library as library
from plaina.runtime import open_workspace
from plaina.serialization import Limits, encode_json
from plaina.sources import FileStore


ROOT = Path(__file__).resolve().parents[1]
BUDGET = Limits(max_bytes=65536, max_depth=16, max_values=16384)
MESSAGES = {
    "invalid_command": "Projection requires JSON records and a literal path",
    "invalid_selection": "Projection path does not select every record",
    "invalid_utf8": "Projection requires strict Unicode",
    "size_limit": "Projection exceeds a resource limit",
}
PROFILES = '[{"profile":{"name":"Ada"}},{"profile":{"name":null}},{"profile":{"name":"Ada"}}]'


def install_candidate(scratch):
    """Build from task-owned copied bytes; install solely into a temporary target."""
    source, wheels, target = scratch / "source", scratch / "wheels", scratch / "target"
    shutil.copytree(ROOT / "src", source / "src", ignore=shutil.ignore_patterns("__pycache__", "*.egg-info"))
    for name in ("pyproject.toml", "README.md"):
        shutil.copyfile(ROOT / name, source / name)
    wheels.mkdir()
    run_process([sys.executable, "-B", "-c",
                 "from setuptools.build_meta import build_wheel; build_wheel('../wheels')"], source)
    wheel, = wheels.glob("*.whl")
    run_process([sys.executable, "-B", "-m", "pip", "install", "--no-deps", "--no-compile",
                 "--target", str(target), str(wheel)], scratch)
    assert (target / "plaina/json_projection.py").read_bytes() == (ROOT / "src/plaina/json_projection.py").read_bytes()
    return target, wheel


def run_process(args, cwd, env=None, timeout=180):
    result = subprocess.run(args, cwd=cwd, env=env, capture_output=True, text=True,
                            encoding="utf-8", timeout=timeout,
                            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
    if result.returncode:
        evidence_directory = Path("C:/tmp/plaina-projection-85184cb")
        evidence_directory.mkdir(parents=True, exist_ok=True)
        import uuid
        (evidence_directory / (uuid.uuid4().hex + ".log")).write_text(result.stdout + result.stderr, encoding="utf-8")
    assert result.returncode == 0, result.stdout + result.stderr
    return result.stdout


def j(value):
    return {"kind": "json", "value": value}


def t(value):
    return {"kind": "text", "value": value}


def command(runtime, op, args):
    import uuid
    receipt = runtime.invoke({"id": uuid.uuid4().hex, "op": op, "args": args})
    assert receipt["error"] is None, receipt
    return receipt


def sql_rows(runtime):
    """Independent full canonical row snapshot, including source/receipt tables."""
    with closing(sqlite3.connect(runtime.workspace.database)) as db:
        names = db.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name").fetchall()
        return {name: sorted(db.execute('SELECT * FROM "' + name + '"').fetchall(), key=repr)
                for (name,) in names}


def assert_only_receipt_added(before, after, request, receipt):
    """Independently encode the two legitimate admission bookkeeping rows."""
    wire = lambda value: json.dumps(value, ensure_ascii=False, allow_nan=False,
                                    sort_keys=True, separators=(",", ":")).encode("utf-8")
    fingerprint = hashlib.sha256(wire(request)).hexdigest()
    expected = deepcopy(before)
    expected["commands"] = sorted(before["commands"] + [(request["id"], fingerprint)], key=repr)
    expected["receipts"] = sorted(before["receipts"] + [(request["id"], fingerprint, wire(receipt))], key=repr)
    assert after == expected


def occurrences(runtime):
    with closing(sqlite3.connect(runtime.workspace.database)) as db:
        return db.execute("SELECT * FROM objects WHERE kind='execution' ORDER BY id").fetchall()


def tree_bytes(root):
    return {str(p.relative_to(root)): p.read_bytes() for p in root.rglob("*") if p.is_file()}


def publish_code(runtime, root, module):
    assert isinstance(runtime.sources, FileStore)
    artifact = runtime.describe()["artifact_sha256"]
    assert artifact is not None, "Use the isolated wheel runner in this file"
    path = Path(module.__file__).resolve()
    data = path.read_bytes()
    file = command(runtime, "file.reference", {"owner": root, "path": str(path)})["refs"]["file"]
    capture = command(runtime, "source.capture", {"file": file})["refs"]["capture"]
    assert runtime.read({"kind": "capture", "capture": capture})["value"] == t(data.decode("utf-8"))
    return {"source": capture, "sha256": hashlib.sha256(data).hexdigest(),
            "artifact_sha256": artifact, "entrypoint": "unused"}


def put(runtime, body):
    ref = command(runtime, "definition.put", {"body": body})["refs"]["definition"]
    assert runtime.inspect(ref)["body"] == body
    return {"ref": ref, "revision": runtime.inspect(ref)["revision"]}


def edit(runtime, root, edits):
    return command(runtime, "graph.edit", {"composition": root,
        "expected_revision": runtime.inspect(root)["body"]["graph_revision"], "edits": edits})["refs"]


def add(key, definition, settings=None, text=None):
    child = {"key": key, "definition": definition, "settings": settings or {}}
    if text is not None:
        child["initial_state"] = {"text": text}
    return {"kind": "add", "child": child}


def wire(source, target, port="input"):
    return {"kind": "connect", "binding": {"source": {"child": source, "port": "value"},
        "target": {"child": target, "port": port}, "order": 0, "read": "current"}}


def request(runtime, node, identity, inputs=None):
    return {"id": identity, "op": "execution.submit", "args": {
        "target": {"node": node, "port": "run"}, "inputs": inputs or {}, "parent": None,
        "expected_definition": runtime.inspect(node)["body"]["definition"]["revision"]}}


def saved(runtime, receipt):
    return runtime.read({"kind": "execution_output", "execution": receipt["refs"]["execution"], "port": "value"})


def evidence(runtime, receipt):
    return runtime.inspect(receipt["refs"]["execution"])["body"]


def preview(runtime, node):
    return runtime.evaluate({"node": node, "port": "value"})


def state(runtime, node, text):
    command(runtime, "state.compare_set", {"instance": node,
        "expected_revision": runtime.inspect(node)["body"]["state_revision"], "value": {"text": text}})
    return runtime.inspect(node)["body"]["state_revision"]


def setup_graph(runtime, sink, document=PROFILES, path='["profile","name"]',
                optional=False, fallback='"(missing)"'):
    root = command(runtime, "composition.create", {"name": "Record projection"})["refs"]["composition"]
    captured = {"projection": publish_code(runtime, root, projection),
                "library": publish_code(runtime, root, library),
                "text": publish_code(runtime, root, importlib.import_module("plaina.text"))}
    project = projection_or_definition if optional else projection_definition
    definitions = {"project": put(runtime, project(captured["projection"])),
                   "text": put(runtime, text_definition(captured["text"]))}
    for operation in ("decode_json", "encode_json"):
        definitions[operation] = put(runtime, library.node_definition(captured["library"], operation))
    path_decoder = library.node_definition(captured["library"], "decode_json")
    path_decoder["ports"][-1]["type"] = project(captured["projection"])["ports"][1]["type"]
    definitions["decode_path"] = put(runtime, path_decoder)
    # An ordinary explicit, value-connected sink. An append reveals duplicate effects.
    sink_source = '''from pathlib import Path

def execute(context, inputs):
    sink = context.runtime.inspect(context.instance)["body"]["settings"]["sink"]
    with Path(sink).open("ab") as stream:
        stream.write(inputs["input"]["value"]["value"].encode("utf-8"))
    return {"value": inputs["input"]}
'''
    file = command(runtime, "file.create", {"owner": root, "relative_path": "sink.py",
        "content": sink_source, "encoding": "utf-8", "immutable": True})["refs"]["file"]
    capture = command(runtime, "source.capture", {"file": file})["refs"]["capture"]
    body = library.node_definition(captured["library"], "encode_json")
    body["ports"][0]["type"] = deepcopy(body["ports"][-1]["type"])
    body["execution"] = {"behavior": "explicit", "effects": ["local_commit"]}
    body["implementation"]["code"] = {"source": capture, "sha256": hashlib.sha256(sink_source.encode()).hexdigest(),
        "artifact_sha256": runtime.describe()["artifact_sha256"], "entrypoint": "execute"}
    definitions["sink"] = put(runtime, body)
    assert occurrences(runtime) == [] and sink.read_bytes() == b"sentinel\n"
    nodes = edit(runtime, root, [add("source", definitions["text"], text=document),
        add("path", definitions["text"], text=path),
        add("decode", definitions["decode_json"]), add("decode_path", definitions["decode_path"]),
        add("project", definitions["project"]), add("encode", definitions["encode_json"]),
        add("sink", definitions["sink"], {"sink": str(sink)})])
    assert occurrences(runtime) == [] and sink.read_bytes() == b"sentinel\n"
    edit(runtime, root, [wire("source", "decode"), wire("path", "decode_path"),
        wire("decode", "project"), wire("decode_path", "project", "path"),
        wire("project", "encode"), wire("encode", "sink")])
    if optional:
        nodes.update(edit(runtime, root, [add("fallback", definitions["text"], text=fallback),
            add("decode_fallback", definitions["decode_json"]),
            wire("fallback", "decode_fallback"), wire("decode_fallback", "project", "fallback")]))
    assert occurrences(runtime) == [] and sink.read_bytes() == b"sentinel\n"
    return nodes, definitions, captured


def test_installed_candidate_source_bytes_and_artifact(tmp_path):
    for module in (projection, library, importlib.import_module("plaina.text")):
        candidate = ROOT / "src/plaina" / Path(module.__file__).name
        assert Path(module.__file__).read_bytes() == candidate.read_bytes()
        assert Path(module.__file__).resolve() != candidate.resolve()
    with open_workspace(tmp_path / "identity") as runtime:
        artifact = runtime.describe()["artifact_sha256"]
        assert artifact is not None
        if os.environ.get("PLAINA_PROJECTION_WHEEL"):
            assert artifact == hashlib.sha256(Path(os.environ["PLAINA_PROJECTION_WHEEL"]).read_bytes()).hexdigest()


@pytest.mark.parametrize("values,path,expected", [
    ([{"profile": {"name": "Ada"}}, {"profile": {"name": None}}, {"profile": {"name": "Ada"}}],
     ["profile", "name"], ["Ada", None, "Ada"]),
    ([[0, False], ["x", None]], [1], [False, None]),
    ([{"": {"0": {"__proto__": {"a/b": {"a.b": [None, False, [], {"$ref": "opaque"}]}}}}}],
     ["", "0", "__proto__", "a/b", "a.b"], [[None, False, [], {"$ref": "opaque"}]]),
    ([], [], []), ([], ["missing", 999], []),
    ([1, None, {"x": [False]}], [], [1, None, {"x": [False]}]),
    ([{"e\u0301": "decomposed", "\u00e9": "composed"}], ["e\u0301"], ["decomposed"]),
    ([{"e\u0301": "decomposed", "\u00e9": "composed"}], ["\u00e9"], ["composed"]),
])
def test_literal_ordered_projection(values, path, expected):
    assert project_values(values, path) == expected


def test_preserves_numeric_types_signs_and_detached_observations():
    values = [{"v": [0, 0.0, -0.0, 1, 1.0, {"$ref": "opaque"}]}] * 2
    original = project_values(values, ["v"])
    assert original == [[0, 0.0, -0.0, 1, 1.0, {"$ref": "opaque"}],
                        [0, 0.0, -0.0, 1, 1.0, {"$ref": "opaque"}]]
    assert [type(x) for x in original[0][:5]] == [int, float, float, int, float]
    assert math.copysign(1, original[0][1]) == 1
    assert math.copysign(1, original[0][2]) == -1
    empty_path = project_values(values, [])
    original[0][-1]["$ref"] = "changed result"
    assert original[1][-1] == {"$ref": "opaque"}
    values[0]["v"][0] = "changed caller"
    assert empty_path == [{"v": [0, 0.0, -0.0, 1, 1.0, {"$ref": "opaque"}]},
                          {"v": [0, 0.0, -0.0, 1, 1.0, {"$ref": "opaque"}]}]
    assert original[1] == [0, 0.0, -0.0, 1, 1.0, {"$ref": "opaque"}]


class StringSubclass(str):
    pass


class IntSubclass(int):
    pass


class FloatSubclass(float):
    pass


class ListSubclass(list):
    pass


class DictSubclass(dict):
    pass


@pytest.mark.parametrize("values,path,code", [
    (None, [], "invalid_command"), ({}, [], "invalid_command"),
    (ListSubclass(), [], "invalid_command"), ([], ListSubclass(), "invalid_command"),
    ([], "profile.name", "invalid_command"), ([], [True], "invalid_command"),
    ([], [-1], "invalid_command"), ([], [1.0], "invalid_command"),
    ([], [None], "invalid_command"), ([], [[]], "invalid_command"),
    ([], [StringSubclass("x")], "invalid_command"), ([], [IntSubclass(1)], "invalid_command"),
    ([{"v": 1}, {"unused": float("inf")}], ["v"], "invalid_command"),
    ([{"v": 1, "unused": float("nan")}], ["v"], "invalid_command"),
    ([{"v": 1}, {"unused": object()}], ["v"], "invalid_command"),
    ([{"v": 1, "unused": (1,)}], ["v"], "invalid_command"),
    ([{"v": 1, "unused": {1: "bad"}}], ["v"], "invalid_command"),
    ([FloatSubclass(1.0)], [], "invalid_command"),
    ([{"v": ListSubclass([1])}], ["v"], "invalid_command"),
    ([DictSubclass(v=1)], ["v"], "invalid_command"),
    ([{"v": StringSubclass("bad")}], ["v"], "invalid_command"),
    ([{"v": IntSubclass(1)}], ["v"], "invalid_command"),
    ([{"v": 1, "unused": "private\ud800"}], ["v"], "invalid_utf8"),
    ([{"v": 1}, {"\udfff": None}], ["v"], "invalid_utf8"),
    ([], ["\ud800"], "invalid_utf8"),
    ([{"v": 1}, {}], ["v"], "invalid_selection"),
    ([{"v": 1}, []], ["v"], "invalid_selection"),
    ([{"v": [1]}, {"v": None}], ["v", 0], "invalid_selection"),
    ([[1], []], [0], "invalid_selection"),
    ([{"0": 1}], [0], "invalid_selection"), ([[1]], ["0"], "invalid_selection"),
    ([[1]], [10 ** 100], "invalid_selection"), ([], [10 ** 5000], "size_limit"),
    ([10 ** 5000], [], "size_limit"),
])
def test_refusals_are_payload_free_and_correction_is_separate(values, path, code):
    prior = project_values([{"ok": [None, False]}], ["ok"])
    with pytest.raises(ApiError) as caught:
        project_values(values, path)
    assert caught.value.error == {"code": code, "message": MESSAGES[code], "refs": [], "evidence": []}
    assert "private" not in str(caught.value)
    assert prior == [[None, False]]
    assert project_values([{"ok": 7}], ["ok"]) == [7]


def test_cyclic_unselected_input_is_rejected_without_changes():
    cycle = []
    cycle.append(cycle)
    values = [{"v": "first"}, {"v": "second", "unused": cycle}]
    with pytest.raises(ApiError) as caught:
        project_values(values, ["v"])
    assert caught.value.error["code"] == "invalid_command"
    assert cycle[0] is cycle and values[0] == {"v": "first"}


def test_inclusive_row_path_byte_depth_and_value_budgets():
    assert project_values([None] * 1024, []) == [None] * 1024
    assert project_values([], ["literal"] * 32) == []
    # Compact combined request overhead: {"values":[""],"path":[]} = 25 bytes.
    payload = "x" * (65536 - 25)
    assert len(encode_json({"values": [payload], "path": []}, limits=BUDGET)) == 65536
    assert project_values([payload], []) == [payload]
    # The request object and values list consume two container levels.
    nested = 0
    for _ in range(14):
        nested = [nested]
    assert project_values([nested], []) == [nested]
    # Root + keys + values/path containers = 5; row array + 16378 zeroes = 16379.
    many = [0] * 16378
    encode_json({"values": [many], "path": []}, limits=BUDGET)
    assert project_values([many], []) == [many]
    for values, path in (([None] * 1025, []), ([], ["x"] * 33),
                         ([payload + "x"], []), ([[nested]], []),
                         ([[0] * 16379], [])):
        with pytest.raises(ApiError) as caught:
            project_values(values, path)
        assert caught.value.error["code"] == "size_limit"
    # Even unselected, later contents count against the complete request.
    with pytest.raises(ApiError) as caught:
        project_values([{"v": 1}, {"v": 2, "unused": "x" * 65536}], ["v"])
    assert caught.value.error["code"] == "size_limit"
    assert project_values([{"v": 1}, {"v": 2}], ["v"]) == [1, 2]


def test_declaration_uses_compatible_ports_without_accessing_source():
    code = {"source": {"workspace": "absent", "object": "not-readable"},
            "sha256": "1" * 64, "artifact_sha256": "2" * 64, "entrypoint": "unused"}
    before = deepcopy(code)
    body = projection_definition(code)
    select = library.node_definition(code, "select")
    assert body["ports"] == select["ports"]
    assert body["ports"][0]["type"] == library.node_definition(code, "decode_json")["ports"][-1]["type"]
    assert body["ports"][-1]["type"] == library.node_definition(code, "encode_json")["ports"][0]["type"]
    assert body["execution"] == {"behavior": "pure", "effects": []}
    assert body["defaults"] == {}
    assert body["state"] == {"schema": {"type": "object", "additionalProperties": False}, "initial": {}}
    assert body["implementation"] == {"kind": "python", "code": {**code, "entrypoint": "execute_project"}}
    body["implementation"]["code"]["source"].clear()
    body["ports"][0]["type"].clear()
    assert code == before
    assert projection_definition(code)["ports"] == select["ports"]


def test_profiles_capture_reopen_replay_and_separate_sink(tmp_path, monkeypatch):
    workspace, sink = tmp_path / "workspace", tmp_path / "sink.json"
    sink.write_bytes(b"sentinel\n")
    with open_workspace(workspace) as runtime:
        nodes, definitions, codes = setup_graph(runtime, sink)
        # Observe evaluation by delegating the actual retained-source function.
        leaf = runtime._leaf
        calls = []
        def counted(code):
            function = leaf(code)
            if code["sha256"] != codes["projection"]["sha256"]:
                return function
            def evaluate(context, inputs):
                calls.append(context.execution)
                return function(context, inputs)
            return evaluate
        monkeypatch.setattr(runtime, "_leaf", counted)
        revision = state(runtime, nodes["source"], PROFILES)
        before, sources = sql_rows(runtime), tree_bytes(workspace / ".plaina" / "files")
        installed_sources = {Path(m.__file__): Path(m.__file__).read_bytes()
                             for m in (projection, library, importlib.import_module("plaina.text"))}
        for _ in range(3):
            assert preview(runtime, nodes["project"])["value"] == j(["Ada", None, "Ada"])
            assert preview(runtime, nodes["encode"])["value"] == t('["Ada",null,"Ada"]')
        assert sql_rows(runtime) == before
        assert tree_bytes(workspace / ".plaina" / "files") == sources
        assert {p: p.read_bytes() for p in installed_sources} == installed_sources
        assert occurrences(runtime) == [] and sink.read_bytes() == b"sentinel\n"
        original_request = request(runtime, nodes["project"], "retain-profiles")
        count = len(calls)
        receipt = runtime.invoke(original_request)
        assert receipt["error"] is None and receipt["disposition"] == "accepted"
        assert len(calls) == count + 1 and calls[-1] == receipt["refs"]["execution"]
        original, execution = saved(runtime, receipt), evidence(runtime, receipt)
        assert original["value"] == j(["Ada", None, "Ada"])
        assert execution["status"] == "succeeded" and execution["error"] is None
        input_sources = [{"kind": "state", "ref": nodes["source"], "revision": revision},
                         {"kind": "definition", **definitions["text"]},
                         {"kind": "definition", **definitions["decode_json"]}]
        path_sources = [{"kind": "state", "ref": nodes["path"], "revision": "s0"},
                        {"kind": "definition", **definitions["text"]},
                        {"kind": "definition", **definitions["decode_path"]}]
        assert execution["inputs"] == {
            "input": {"value": j([{"profile": {"name": "Ada"}}, {"profile": {"name": None}},
                                   {"profile": {"name": "Ada"}}]), "sources": input_sources},
            "path": {"value": j(["profile", "name"]), "sources": path_sources}}
        assert original["sources"] == input_sources + [path_sources[0], path_sources[2], {"kind": "definition", **definitions["project"]}]
        assert execution["definition"] == definitions["project"]
        with closing(sqlite3.connect(runtime.workspace.database)) as db:
            for code in codes.values():
                data, = db.execute("SELECT source FROM code WHERE sha256=? AND artifact=?",
                                   (code["sha256"], code["artifact_sha256"])).fetchone()
                assert hashlib.sha256(data).hexdigest() == code["sha256"]
        assert len(occurrences(runtime)) == 1 and sink.read_bytes() == b"sentinel\n"
        replacement = state(runtime, nodes["source"], '[{"profile":{"name":"Grace"}}]')
        assert replacement != revision
        snapshot, source_bytes = sql_rows(runtime), tree_bytes(workspace / ".plaina" / "files")
        assert preview(runtime, nodes["project"])["value"] == j(["Grace"])
        assert sql_rows(runtime) == snapshot and tree_bytes(workspace / ".plaina" / "files") == source_bytes
        later_request = request(runtime, nodes["project"], "retain-replacement")
        later = runtime.invoke(later_request)
        assert saved(runtime, later)["value"] == j(["Grace"])
        assert {"kind": "state", "ref": nodes["source"], "revision": replacement} in saved(runtime, later)["sources"]
        assert saved(runtime, receipt) == original and evidence(runtime, receipt) == execution
        assert len(occurrences(runtime)) == 2 and sink.read_bytes() == b"sentinel\n"
        sink_request = request(runtime, nodes["sink"], "write-once")
        written = runtime.invoke(sink_request)
        assert written["error"] is None and evidence(runtime, written)["status"] == "succeeded"
        assert sink.read_bytes() == b'sentinel\n["Grace"]'
        snapshot, source_bytes, count = sql_rows(runtime), tree_bytes(workspace / ".plaina" / "files"), len(calls)
        assert saved(runtime, receipt) == original
        assert runtime.invoke(original_request) == receipt
        assert runtime.invoke(sink_request) == written
        assert sql_rows(runtime) == snapshot and tree_bytes(workspace / ".plaina" / "files") == source_bytes
        assert len(calls) == count
    with open_workspace(workspace) as runtime:
        leaf = runtime._leaf
        reopened_calls = []
        def observe(code):
            reopened_calls.append(code)
            return leaf(code)
        monkeypatch.setattr(runtime, "_leaf", observe)
        snapshot, source_bytes = sql_rows(runtime), tree_bytes(workspace / ".plaina" / "files")
        assert saved(runtime, receipt) == original and evidence(runtime, receipt) == execution
        assert saved(runtime, later)["value"] == j(["Grace"])
        assert runtime.invoke(original_request) == receipt
        assert runtime.invoke(sink_request) == written
        conflict = deepcopy(original_request)
        conflict["args"]["inputs"] = {"path": j([])}
        assert runtime.invoke(conflict)["error"]["code"] == "command_conflict"
        assert reopened_calls == []
        assert sql_rows(runtime) == snapshot and tree_bytes(workspace / ".plaina" / "files") == source_bytes
        assert len(occurrences(runtime)) == 3 and sink.read_bytes() == b'sentinel\n["Grace"]'


def test_table_column_is_an_ordinary_second_composition(tmp_path):
    sink = tmp_path / "column.json"
    sink.write_bytes(b"sentinel\n")
    with open_workspace(tmp_path / "workspace") as runtime:
        nodes, _, _ = setup_graph(runtime, sink, '[[0,false],["x",null]]', '[1]')
        snapshot = sql_rows(runtime)
        assert preview(runtime, nodes["project"])["value"] == j([False, None])
        assert preview(runtime, nodes["encode"])["value"] == t('[false,null]')
        assert sql_rows(runtime) == snapshot
        receipt = runtime.invoke(request(runtime, nodes["project"], "retain-column"))
        assert evidence(runtime, receipt)["status"] == "succeeded"
        assert saved(runtime, receipt)["value"] == j([False, None])
        assert len(occurrences(runtime)) == 1 and sink.read_bytes() == b"sentinel\n"


@pytest.mark.parametrize("settings,overrides,error", [
    ({}, {}, "missing_port"), ({"input": j([])}, {}, "missing_port"),
    ({"path": j([])}, {}, "missing_port"),
    ({"input": t("private"), "path": j([])}, {}, "invalid_result"),
    ({"input": j([]), "path": t("private")}, {}, "invalid_result"),
    ({"input": j([]), "path": j([True])}, {}, "invalid_result"),
    ({"input": j([]), "path": j([-1])}, {}, "invalid_result"),
    ({}, {"input": j([]), "path": j([False])}, "invalid_command"),
    ({}, {"input": t("private"), "path": j([])}, "invalid_command"),
])
def test_real_pre_admission_refusal(settings, overrides, error, tmp_path):
    with open_workspace(tmp_path / "workspace") as runtime:
        root = command(runtime, "composition.create", {"name": "Admission"})["refs"]["composition"]
        definition = put(runtime, projection_definition(publish_code(runtime, root, projection)))
        node = edit(runtime, root, [add("project", definition, settings)])["project"]
        snapshot = sql_rows(runtime)
        refused_request = request(runtime, node, "refused", overrides)
        result = runtime.invoke(refused_request)
        assert result["disposition"] == "rejected" and result["error"]["code"] == error
        assert result["refs"] == {} and "private" not in str(result)
        assert occurrences(runtime) == []
        assert_only_receipt_added(snapshot, sql_rows(runtime), refused_request, result)


@pytest.mark.parametrize("document,path,error", [
    ('"private"', '[]', "invalid_command"),
    ('[{"v":1},{}]', '["v"]', "invalid_selection"),
    ('[{"v":1},[]]', '["v"]', "invalid_selection"),
    ('[{"v":[1]},{"v":null}]', '["v",0]', "invalid_selection"),
    ('[{"v":1,"unused":"' + 'x' * 65536 + '"}]', '["v"]', "size_limit"),
    ('[[]]', '[0]', "invalid_selection"),
    ('[]', '["x"]'[:-1] + ',"x"' * 32 + ']', "size_limit"),
], ids=["scalar", "later-missing", "later-container", "later-null", "bytes", "index", "path-length"])
def test_failed_occurrence_and_public_producer_path_correction_survive_reopen(tmp_path, document, path, error):
    workspace, sink = tmp_path / "workspace", tmp_path / "sink.json"
    sink.write_bytes(b"sentinel\n")
    with open_workspace(workspace) as runtime:
        nodes, _, _ = setup_graph(runtime, sink, document, path)
        snapshot = sql_rows(runtime)
        failed_request = request(runtime, nodes["project"], "accepted-failure")
        receipt = runtime.invoke(failed_request)
        assert receipt["disposition"] == "accepted" and receipt["error"] is None
        failed = evidence(runtime, receipt)
        assert failed["status"] == "failed" and failed["outputs"] is None
        assert failed["error"] == {"code": error, "message": MESSAGES[error], "refs": [], "evidence": []}
        assert list(failed["inputs"]) == ["input", "path"]
        assert saved(runtime, receipt)["error"]["code"] == "execution_unsuccessful"
        after = sql_rows(runtime)
        assert len(occurrences(runtime)) == 1 and after != snapshot
        # Canonical input state, definitions, source records and source bytes stay put.
        for table in snapshot:
            if table == "sqlite_sequence":
                continue  # The event sequence advances with the new occurrence.
            assert set(snapshot[table]) <= set(after[table]), table
            if table not in {"objects", "receipts", "commands", "executions", "revisions", "events"}:
                assert after[table] == snapshot[table], table
        assert len(after["objects"]) == len(snapshot["objects"]) + 2  # closure + execution
        assert len(after["executions"]) == len(snapshot["executions"]) + 1
        assert len(after["commands"]) == len(snapshot["commands"]) + 1
        assert len(after["receipts"]) == len(snapshot["receipts"]) + 1
        stored = [json.loads(row[-1]) for row in after["objects"] if row[1] == "execution"]
        assert stored == [failed]
        state(runtime, nodes["source"], '[{"profile":{"name":"fixed"}}]')
        state(runtime, nodes["path"], '["profile","name"]')
        success = runtime.invoke(request(runtime, nodes["project"], "corrected"))
        assert evidence(runtime, success)["status"] == "succeeded"
        assert saved(runtime, success)["value"] == j(["fixed"])
        assert evidence(runtime, receipt) == failed
        assert len(occurrences(runtime)) == 2 and sink.read_bytes() == b"sentinel\n"
    with open_workspace(workspace) as runtime:
        snapshot = sql_rows(runtime)
        assert evidence(runtime, receipt) == failed
        assert saved(runtime, receipt)["error"]["code"] == "execution_unsuccessful"
        assert saved(runtime, success)["value"] == j(["fixed"])
        assert runtime.invoke(failed_request) == receipt
        assert sql_rows(runtime) == snapshot
        assert len(occurrences(runtime)) == 2 and sink.read_bytes() == b"sentinel\n"


@pytest.mark.parametrize("field,error", [("sha256", "integrity_error"), ("artifact_sha256", "invalid_version")])
@pytest.mark.parametrize("declare", [projection_definition, projection_or_definition])
def test_real_source_digest_and_artifact_refusal(tmp_path, field, error, declare):
    with open_workspace(tmp_path / "workspace") as runtime:
        root = command(runtime, "composition.create", {"name": "Source validation"})["refs"]["composition"]
        code = publish_code(runtime, root, projection)
        code[field] = "0" * 64
        snapshot = sql_rows(runtime)
        invalid_request = {"id": "invalid-source", "op": "definition.put", "args": {"body": declare(code)}}
        receipt = runtime.invoke(invalid_request)
        assert receipt["disposition"] == "rejected" and receipt["error"]["code"] == error
        assert_only_receipt_added(snapshot, sql_rows(runtime), invalid_request, receipt)
        assert occurrences(runtime) == []


@pytest.mark.parametrize("optional", [False, True])
def test_inherited_runtime_output_budget_refuses_without_partial_projection(tmp_path, optional):
    """A real configured parent budget admits input but refuses retained output."""
    workspace = tmp_path / "workspace"
    sentinel = tmp_path / "effect.bin"
    sentinel.write_bytes(b"unchanged")
    with open_workspace(workspace) as runtime:
        root = command(runtime, "composition.create", {"name": "Bounded capture"})["refs"]["composition"]
        code = publish_code(runtime, root, projection)
        projected = put(runtime, (projection_or_definition if optional else projection_definition)(code))
        settings = {"input": j([{"v": "x" * 400}]), "path": j(["v"])}
        if optional:
            settings["fallback"] = j(None)
        json_schema = projection_definition(code)["ports"][0]["type"]
        def value_port(key, direction):
            return {"id": key, "direction": direction, "mode": "value",
                    "cardinality": "one", "type": json_schema}
        run = {"id": "run", "direction": "in", "mode": "action",
               "cardinality": "one", "type": {"type": "null"}}
        empty = {"schema": {"type": "object", "additionalProperties": False}, "initial": {}}
        finish_source = 'def execute(context, inputs):\n    return {"step": {"kind": "json", "value": {"kind": "done", "value": inputs["input"]["value"]}}}\n'
        file = command(runtime, "file.create", {"owner": root, "relative_path": "finish.py",
            "content": finish_source, "encoding": "utf-8", "immutable": True})["refs"]["file"]
        capture = command(runtime, "source.capture", {"file": file})["refs"]["capture"]
        finish = put(runtime, {"ports": [value_port("input", "in"), value_port("step", "out")],
            "defaults": {}, "state": empty, "execution": {"behavior": "pure", "effects": []},
            "implementation": {"kind": "python", "code": {"source": capture,
                "sha256": hashlib.sha256(finish_source.encode()).hexdigest(),
                "artifact_sha256": code["artifact_sha256"], "entrypoint": "execute"}}})
        body = put(runtime, {"ports": [run, value_port("carry", "in"), value_port("index", "in"), value_port("step", "out")],
            "defaults": {}, "state": empty, "execution": {"behavior": "explicit", "effects": []},
            "implementation": {"kind": "composition", "children": [
                {"key": "project", "definition": projected,
                 "settings": settings},
                {"key": "finish", "definition": finish, "settings": {}}],
                "bindings": [{"source": {"child": "project", "port": "value"},
                    "target": {"child": "finish", "port": "input"}, "order": 0, "read": "result"}],
                "actions": [{"edge": "project", "source": {"child": "$entry", "port": "run"},
                    "target": {"child": "project", "port": "run"}, "gate": None}],
                "exposed": {"step": [{"source": {"child": "finish", "port": "step"}, "read": "current", "gate": None}]}}})
        runtime_code = publish_code(runtime, root, importlib.import_module("plaina.runtime"))
        runtime_code["entrypoint"] = "repeat"
        declaration = {"ports": [run, value_port("seed", "in"), value_port("result", "out")],
            "defaults": {}, "state": empty, "execution": {"behavior": "explicit", "effects": []},
            "implementation": {"kind": "repeat", "code": runtime_code,
                "body": {"key": "body", "definition": body, "settings": {}},
                "limits": {"iterations": 1, "descendants": 8, "depth": 4,
                           "retained_bytes": 1000, "deadline_ms": 30000}}}
        repeat = put(runtime, declaration)
        node = edit(runtime, root, [add("bounded", repeat, {"seed": j(None)})])["bounded"]
        receipt = runtime.invoke(request(runtime, node, "output-too-large"))
        assert receipt["error"] is None and receipt["disposition"] == "accepted"
        assert evidence(runtime, receipt)["status"] == "failed"
        body_node = runtime.inspect(node)["body"]["children"]["body"]
        project_node = runtime.inspect(body_node)["body"]["children"]["project"]
        with closing(sqlite3.connect(runtime.workspace.database)) as db:
            raw = db.execute("SELECT body FROM objects WHERE kind='execution'").fetchall()
            executions = [json.loads(row[0]) for row in raw]
            projected_execution, = [row for row in executions if row["target"]["node"] == project_node]
            retained_bytes, = db.execute("SELECT retained_bytes FROM executions WHERE id=?",
                (next(row for row in occurrences(runtime) if json.loads(row[-1])["target"]["node"] == project_node)[0],)).fetchone()
        assert len(executions) == 3
        assert projected_execution["inputs"] == {key: {"value": value, "sources": []}
                                                 for key, value in settings.items()}
        assert projected_execution["status"] == "failed" and projected_execution["outputs"] is None
        assert projected_execution["error"] == {"code": "size_limit",
            "message": "Retained output exceeds cumulative byte budget", "refs": [], "evidence": []}
        expected_output = {"value": {"value": j(["x" * 400]),
                                    "sources": [{"kind": "definition", **projected}]}}
        output_bytes = json.dumps(expected_output, sort_keys=True, separators=(",", ":")).encode()
        assert retained_bytes < 1000 < retained_bytes + len(output_bytes)
        assert sentinel.read_bytes() == b"unchanged"
        snapshot = sql_rows(runtime)
        failed = evidence(runtime, receipt)
    with open_workspace(workspace) as runtime:
        assert evidence(runtime, receipt) == failed
        assert saved(runtime, receipt)["error"]["code"] == "execution_unsuccessful"
        assert sql_rows(runtime) == snapshot and sentinel.read_bytes() == b"unchanged"


def test_optional_column_preserves_presence_order_and_literal_paths():
    rows = [{"profile": {"name": "Ada"}}, {"profile": {"name": None}}, {},
            {"profile": {"name": False}}, {"profile": {"name": "Ada"}}]
    assert project_values_or(rows, ["profile", "name"], "(missing)") == [
        "Ada", None, "(missing)", False, "Ada"]
    present = [None, False, 0, 0.0, -0.0, "", [], {}, {"$ref": "opaque"}]
    result = project_values_or([{"v": v} for v in present], ["v"], "absent")
    assert result == present
    assert [type(v) for v in result] == [type(v) for v in present]
    assert math.copysign(1, result[3]) == 1 and math.copysign(1, result[4]) == -1
    assert project_values_or([{"v": ["first", None]}, {"v": []}, {}, {"v": {}},
                              {"v": None}], ["v", 1], "absent") == [
        None, "absent", "absent", "absent", "absent"]
    assert project_values_or([{"": {"0": {"__proto__": {"a/b": {"a.b": "literal"}}}}}],
                             ["", "0", "__proto__", "a/b", "a.b"], None) == ["literal"]
    assert project_values_or([{"0": "object"}, ["array"]], ["0"], "absent") == ["object", "absent"]
    assert project_values_or([{"0": "object"}, ["array"]], [0], "absent") == ["absent", "array"]
    assert project_values_or([{"$ref": "opaque"}], ["profile"], "absent") == ["absent"]
    assert project_values_or([], ["missing", 999], {}) == []


def test_optional_selections_and_repeated_fallbacks_share_no_containers():
    member, fallback = {"v": [{"x": 0}]}, {"nested": [False]}
    rows = [member, member, {}, {}]
    original = deepcopy(rows)
    result = project_values_or(rows, ["v"], fallback)
    whole = project_values_or(rows, [], fallback)
    assert result == [[{"x": 0}], [{"x": 0}], {"nested": [False]}, {"nested": [False]}]
    result[0][0]["x"] = 1
    result[2]["nested"].append(1)
    whole[0]["v"].clear()
    assert rows == original and fallback == {"nested": [False]}
    assert result[1] == [{"x": 0}] and result[3] == {"nested": [False]}
    assert whole[1] == member
    member["v"].clear()
    fallback["nested"].clear()
    assert result[1] == [{"x": 0}] and result[3] == {"nested": [False]}


@pytest.mark.parametrize("values,path,fallback,code", [
    ((), [], None, "invalid_command"), (ListSubclass(), [], None, "invalid_command"),
    ([], ListSubclass(), None, "invalid_command"), ([], [True], None, "invalid_command"),
    ([], [-1], None, "invalid_command"), ([], [1.0], None, "invalid_command"),
    ([], [StringSubclass("private")], None, "invalid_command"),
    ([], [IntSubclass(0)], None, "invalid_command"),
    ([{"v": 1}, {"unused": object()}], ["v"], None, "invalid_command"),
    ([{"v": 1}, {"unused": float("nan")}], ["v"], None, "invalid_command"),
    ([{"v": 1}, DictSubclass(v=2)], ["v"], None, "invalid_command"),
    ([{"v": 1}], ["v"], {"unused": ("private",)}, "invalid_command"),
    ([{"v": 1}], ["v"], FloatSubclass(1.0), "invalid_command"),
    ([], [], float("inf"), "invalid_command"),
    ([{"v": 1}, {"unused": "private\ud800"}], ["v"], None, "invalid_utf8"),
    ([], ["private\udfff"], None, "invalid_utf8"),
    ([{"v": 1}], ["v"], {"private\ud800": 0}, "invalid_utf8"),
    ([10 ** 5000], [], None, "size_limit"),
    ([], [10 ** 5000], None, "size_limit"),
    pytest.param([], [], 10 ** 5000, "size_limit", id="unused-fallback-numeric-conversion-limit"),
])
def test_optional_full_request_refusals_are_sanitized(values, path, fallback, code):
    with pytest.raises(ApiError) as caught:
        project_values_or(values, path, fallback)
    assert caught.value.error == {"code": code, "message": MESSAGES[code], "refs": [], "evidence": []}
    assert "private" not in str(caught.value)


def test_optional_cycles_in_later_rows_and_unused_fallback_are_refused():
    cycle = {"private": []}
    cycle["private"].append(cycle)
    for rows, fallback in (([{"v": 1}, {"unused": cycle}], None), ([{"v": 1}], cycle)):
        with pytest.raises(ApiError) as caught:
            project_values_or(rows, ["v"], fallback)
        assert caught.value.error == {"code": "invalid_command", "message": MESSAGES["invalid_command"],
                                      "refs": [], "evidence": []}
        assert cycle["private"][0] is cycle and rows[0] == {"v": 1}


def test_optional_inclusive_request_limits_and_one_over():
    assert project_values_or([None] * 1024, [], None) == [None] * 1024
    assert project_values_or([], ["x"] * 32, None) == []
    # Independent compact JSON overhead includes the unused fallback.
    overhead = len(json.dumps({"values": [""], "path": [], "fallback": None},
                              separators=(",", ":")).encode())
    payload = "x" * (65536 - overhead)
    assert project_values_or([payload], [], None) == [payload]
    nested = 0
    for _ in range(14):
        nested = [nested]
    assert project_values_or([nested], [], None) == [nested]
    # Seven wrapper/key/operand occurrences, plus the row list and its members.
    many = [0] * 16376
    assert project_values_or([many], [], None) == [many]
    for rows, path, fallback in (([None] * 1025, [], None), ([], ["x"] * 33, None),
        ([payload + "x"], [], None), ([[nested]], [], None),
        ([[0] * 16377], [], None), ([{"v": 1}, {"unused": "x" * 65536}], ["v"], None),
        ([], [], "x" * 65536)):
        with pytest.raises(ApiError) as caught:
            project_values_or(rows, path, fallback)
        assert caught.value.error == {"code": "size_limit", "message": MESSAGES["size_limit"],
                                      "refs": [], "evidence": []}


def test_optional_complete_tagged_output_byte_and_value_expansion_limits():
    # Two absent rows repeat the fallback; the third row selects an empty string.
    rows = [{}, {}, {"v": ""}]
    overhead = len(json.dumps(j(["", "", ""]), separators=(",", ":")).encode())
    assert (65536 - overhead) % 2 == 0
    fallback = "x" * ((65536 - overhead) // 2)
    assert len(encode_json({"values": rows, "path": ["v"], "fallback": fallback}, limits=BUDGET)) < 65536
    assert project_values_or(rows, ["v"], fallback) == [fallback, fallback, ""]
    # Five tagged-wrapper occurrences + two fallback arrays + their members + 0.
    counted_rows = [{}, {}, {"v": 0}]
    counted_fallback = [0] * 8188
    result = project_values_or(counted_rows, ["v"], counted_fallback)
    assert result == [[0] * 8188, [0] * 8188, 0] and len(result) == 3
    # One additional byte or one additional value occurrence is refused.
    for values, replacement in (([{}, {}, {"v": "y"}], fallback),
                                ([*counted_rows, {"v": 0}], counted_fallback)):
        before = deepcopy(values)
        with pytest.raises(ApiError) as caught:
            project_values_or(values, ["v"], replacement)
        assert caught.value.error == {"code": "size_limit", "message": MESSAGES["size_limit"],
                                      "refs": [], "evidence": []}
        assert values == before
    assert result == [[0] * 8188, [0] * 8188, 0]
    nested = 0
    for _ in range(14):
        nested = [nested]
    assert project_values_or([{}], ["v"], nested) == [nested]
    # This fallback fits the request but the output adds another container level.
    with pytest.raises(ApiError) as caught:
        project_values_or([{}], ["v"], [nested])
    assert caught.value.error["code"] == "size_limit"


def test_optional_definition_has_required_generic_ports_and_detached_code():
    code = {"source": {"workspace": "absent", "object": "not-readable"},
            "sha256": "1" * 64, "artifact_sha256": "2" * 64, "entrypoint": "unused"}
    before = deepcopy(code)
    body = projection_or_definition(code)
    schema = library.node_definition(code, "encode_json")["ports"][0]["type"]
    assert body["ports"] == [
        *[{"id": name, "direction": "in", "type": schema, "cardinality": "one", "mode": "value"}
          for name in ("input", "path", "fallback")],
        {"id": "run", "direction": "in", "type": {"type": "null"}, "cardinality": "one", "mode": "action"},
        {"id": "value", "direction": "out", "type": schema, "cardinality": "one", "mode": "value"}]
    assert body["state"] == {"schema": {"type": "object", "additionalProperties": False}, "initial": {}}
    assert body["defaults"] == {} and body["execution"] == {"behavior": "pure", "effects": []}
    assert body["implementation"] == {"kind": "python", "code": {**code, "entrypoint": "execute_project_or"}}
    body["implementation"]["code"]["source"].clear()
    body["ports"][1]["type"].clear()
    assert code == before and projection_or_definition(code)["ports"][1]["type"] == schema


def test_optional_report_retains_complete_inputs_revisions_and_reopens(tmp_path, monkeypatch):
    workspace, sink = tmp_path / "workspace", tmp_path / "report.json"
    sink.write_bytes(b"sentinel\n")
    document = '[{"profile":{"name":"Ada"}},{"profile":{"name":null}},{},{"profile":{"name":false}},{"profile":{"name":"Ada"}}]'
    expected = ["Ada", None, "(missing)", False, "Ada"]
    with open_workspace(workspace) as runtime:
        nodes, definitions, codes = setup_graph(runtime, sink, document, optional=True)
        calls, leaf = [], runtime._leaf
        def observe(code):
            function = leaf(code)
            def execute(context, inputs):
                calls.append((code["entrypoint"], context.execution))
                return function(context, inputs)
            return execute
        monkeypatch.setattr(runtime, "_leaf", observe)
        before, files = sql_rows(runtime), tree_bytes(workspace / ".plaina" / "files")
        assert preview(runtime, nodes["project"])["value"] == j(expected)
        assert preview(runtime, nodes["encode"])["value"] == t('["Ada",null,"(missing)",false,"Ada"]')
        assert sql_rows(runtime) == before and tree_bytes(workspace / ".plaina" / "files") == files
        assert occurrences(runtime) == [] and sink.read_bytes() == b"sentinel\n"
        calls.clear()
        original_request = request(runtime, nodes["project"], "optional-report")
        first = runtime.invoke(original_request)
        assert first["error"] is None and first["disposition"] == "accepted"
        assert [entry for entry in calls if entry[0] == "execute_project_or"] == [
            ("execute_project_or", first["refs"]["execution"])]
        first_output, first_evidence = saved(runtime, first), evidence(runtime, first)
        assert first_output["value"] == j(expected) and len(first_output["value"]["value"]) == 5
        assert first_evidence["status"] == "succeeded" and first_evidence["error"] is None
        assert first_evidence["definition"] == definitions["project"]
        input_sources = [{"kind": "state", "ref": nodes["source"], "revision": "s0"},
                         {"kind": "definition", **definitions["text"]},
                         {"kind": "definition", **definitions["decode_json"]}]
        path_sources = [{"kind": "state", "ref": nodes["path"], "revision": "s0"},
                        {"kind": "definition", **definitions["text"]},
                        {"kind": "definition", **definitions["decode_path"]}]
        fallback_sources = [{"kind": "state", "ref": nodes["fallback"], "revision": "s0"},
                            {"kind": "definition", **definitions["text"]},
                            {"kind": "definition", **definitions["decode_json"]}]
        assert first_evidence["inputs"] == {
            "input": {"value": j(json.loads(document)), "sources": input_sources},
            "path": {"value": j(["profile", "name"]), "sources": path_sources},
            "fallback": {"value": j("(missing)"), "sources": fallback_sources}}
        # Retained input keys use canonical order: fallback, input, path.
        # Equal definitions are deduplicated in derived provenance, not observations.
        expected_sources = []
        for source in fallback_sources + input_sources + path_sources + [{"kind": "definition", **definitions["project"]}]:
            if source not in expected_sources:
                expected_sources.append(source)
        assert first_output["sources"] == expected_sources
        installed_sources = {hashlib.sha256(Path(module.__file__).read_bytes()).hexdigest():
                             Path(module.__file__).read_bytes()
                             for module in (projection, library, importlib.import_module("plaina.text"))}
        with closing(sqlite3.connect(runtime.workspace.database)) as db:
            for code in codes.values():
                retained, = db.execute("SELECT source FROM code WHERE sha256=? AND artifact=?",
                                      (code["sha256"], code["artifact_sha256"])).fetchone()
                assert retained == installed_sources[code["sha256"]]
        source_revision = state(runtime, nodes["source"], '[{}, {"profile":{"name":"Grace"}}, {}]')
        fallback_revision = state(runtime, nodes["fallback"], '{"label":["unavailable"]}')
        second_expected = [{"label": ["unavailable"]}, "Grace", {"label": ["unavailable"]}]
        snapshot = sql_rows(runtime)
        assert preview(runtime, nodes["encode"])["value"] == t('[{"label":["unavailable"]},"Grace",{"label":["unavailable"]}]')
        assert sql_rows(runtime) == snapshot and len(occurrences(runtime)) == 1
        second = runtime.invoke(request(runtime, nodes["project"], "revised-optional-report"))
        second_output, second_evidence = saved(runtime, second), evidence(runtime, second)
        assert second_output["value"] == j(second_expected) and len(second_output["value"]["value"]) == 3
        assert second_evidence["status"] == "succeeded"
        assert second_evidence["inputs"]["input"]["value"] == j([{}, {"profile": {"name": "Grace"}}, {}])
        assert second_evidence["inputs"]["fallback"]["value"] == j({"label": ["unavailable"]})
        assert second_evidence["inputs"]["input"]["sources"] == [
            {**input_sources[0], "revision": source_revision}, *input_sources[1:]]
        assert second_evidence["inputs"]["fallback"]["sources"] == [
            {**fallback_sources[0], "revision": fallback_revision}, *fallback_sources[1:]]
        assert second_evidence["inputs"]["path"] == first_evidence["inputs"]["path"]
        # Mutating a returned read cannot alter another row or persisted evidence.
        changed = saved(runtime, second)
        changed["value"]["value"][0]["label"].clear()
        assert changed["value"]["value"][2] == {"label": ["unavailable"]}
        assert saved(runtime, first) == first_output and saved(runtime, second) == second_output
        assert len(occurrences(runtime)) == 2 and sink.read_bytes() == b"sentinel\n"
    with open_workspace(workspace) as runtime:
        def forbidden(code):
            pytest.fail("Historical reads and replay must not evaluate a producer")
        monkeypatch.setattr(runtime, "_leaf", forbidden)
        snapshot, files = sql_rows(runtime), tree_bytes(workspace / ".plaina" / "files")
        assert saved(runtime, first) == first_output and evidence(runtime, first) == first_evidence
        assert saved(runtime, second) == second_output and evidence(runtime, second) == second_evidence
        assert runtime.invoke(original_request) == first
        assert sql_rows(runtime) == snapshot and tree_bytes(workspace / ".plaina" / "files") == files
        assert len(occurrences(runtime)) == 2 and sink.read_bytes() == b"sentinel\n"


@pytest.mark.parametrize("expansion", [False, True])
def test_optional_failed_occurrence_correction_and_reopen(tmp_path, expansion):
    workspace, sink = tmp_path / "workspace", tmp_path / "untouched.json"
    sink.write_bytes(b"sentinel\n")
    document = '[{},{}]' if expansion else json.dumps([{"v": 1}, {"unused": "x" * 65536}])
    fallback = json.dumps("private" * 6000) if expansion else 'null'
    with open_workspace(workspace) as runtime:
        nodes, _, _ = setup_graph(runtime, sink, document, '["v"]', optional=True, fallback=fallback)
        failed_request = request(runtime, nodes["project"], "failed-optional")
        receipt = runtime.invoke(failed_request)
        assert receipt["error"] is None and receipt["disposition"] == "accepted"
        failed = evidence(runtime, receipt)
        assert failed["status"] == "failed" and failed["outputs"] is None
        assert failed["error"] == {"code": "size_limit", "message": MESSAGES["size_limit"],
                                   "refs": [], "evidence": []}
        assert failed["inputs"]["input"]["value"] == j(json.loads(document))
        assert failed["inputs"]["fallback"]["value"] == j(json.loads(fallback))
        assert saved(runtime, receipt)["error"]["code"] == "execution_unsuccessful"
        assert len(occurrences(runtime)) == 1 and sink.read_bytes() == b"sentinel\n"
        state(runtime, nodes["source"], '[{"v":1},{}]')
        state(runtime, nodes["fallback"], '"corrected"')
        success = runtime.invoke(request(runtime, nodes["project"], "corrected-optional"))
        corrected = evidence(runtime, success)
        assert corrected["status"] == "succeeded" and corrected["error"] is None
        assert saved(runtime, success)["value"] == j([1, "corrected"])
        assert evidence(runtime, receipt) == failed and len(occurrences(runtime)) == 2
    with open_workspace(workspace) as runtime:
        snapshot = sql_rows(runtime)
        assert evidence(runtime, receipt) == failed and evidence(runtime, success) == corrected
        assert saved(runtime, receipt)["error"]["code"] == "execution_unsuccessful"
        assert saved(runtime, success)["value"] == j([1, "corrected"])
        assert runtime.invoke(failed_request) == receipt
        assert sql_rows(runtime) == snapshot and len(occurrences(runtime)) == 2
        assert sink.read_bytes() == b"sentinel\n"


@pytest.mark.parametrize("port,payload", [("input", 1), ("path", "v"), ("path", [True])])
def test_optional_generic_payload_families_are_validated_at_consumption(tmp_path, port, payload):
    with open_workspace(tmp_path / "workspace") as runtime:
        root = command(runtime, "composition.create", {"name": "Optional admission"})["refs"]["composition"]
        definition = put(runtime, projection_or_definition(publish_code(runtime, root, projection)))
        settings = {"input": j([]), "path": j([]), "fallback": j(None), port: j(payload)}
        node = edit(runtime, root, [add("project", definition, settings)])["project"]
        result = runtime.invoke(request(runtime, node, "invalid-family"))
        assert result["error"] is None and result["disposition"] == "accepted"
        execution = evidence(runtime, result)
        assert execution["status"] == "failed" and execution["outputs"] is None
        assert execution["error"] == {"code": "invalid_command", "message": MESSAGES["invalid_command"],
                                      "refs": [], "evidence": []}
        assert len(occurrences(runtime)) == 1


@pytest.mark.parametrize("fallback,error", [(None, "missing_port"), (t("private"), "invalid_result")])
def test_optional_fallback_is_required_and_must_be_tagged_json(tmp_path, fallback, error):
    with open_workspace(tmp_path / "workspace") as runtime:
        root = command(runtime, "composition.create", {"name": "Required fallback"})["refs"]["composition"]
        definition = put(runtime, projection_or_definition(publish_code(runtime, root, projection)))
        settings = {"input": j([]), "path": j([])}
        if fallback is not None:
            settings["fallback"] = fallback
        node = edit(runtime, root, [add("project", definition, settings)])["project"]
        refused_request = request(runtime, node, "missing-or-wrong-fallback")
        snapshot = sql_rows(runtime)
        receipt = runtime.invoke(refused_request)
        assert receipt["disposition"] == "rejected" and receipt["error"]["code"] == error
        assert "private" not in str(receipt) and occurrences(runtime) == []
        assert_only_receipt_added(snapshot, sql_rows(runtime), refused_request, receipt)


def test_documented_literal_examples():
    document = ROOT / "docs/json-projection.md"
    example = document.read_text(encoding="utf-8-sig").split("```python\n", 1)[1].split("```", 1)[0]
    exec(compile(example, str(document), "exec"), {})


if __name__ == "__main__":
    # Bootstrap uses this checkout solely to build; child tests import the wheel.
    with tempfile.TemporaryDirectory(prefix="projection-", dir=ROOT) as temporary:
        target, wheel = install_candidate(Path(temporary))
        runtime_temporary = Path("C:/tmp/plaina-projection-85184cb")
        runtime_temporary.mkdir(parents=True, exist_ok=True)
        environment = dict(os.environ, PYTHONPATH=str(target),
                           PLAINA_PROJECTION_WHEEL=str(wheel), PYTHONDONTWRITEBYTECODE="1",
                           TEMP=str(runtime_temporary), TMP=str(runtime_temporary))
        print("Installed projection source SHA256:", hashlib.sha256((target / "plaina/json_projection.py").read_bytes()).hexdigest())
        print("Installed wheel SHA256:", hashlib.sha256(wheel.read_bytes()).hexdigest())
        suites = sys.argv[1:] or ["tests/test_json_projection.py", "tests/test_node_library.py",
            "tests/test_serialization.py", "tests/test_definitions.py", "tests/test_text.py"]
        args = [sys.executable, "-B", "-m", "pytest", *suites, "-q", "-p", "no:cacheprovider"]
        print("PYTHONPATH:", target)
        print("Command:", subprocess.list2cmdline(args), flush=True)
        print(run_process(args, ROOT, environment, timeout=600), end="")
