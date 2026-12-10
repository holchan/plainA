"""Literal oracles and installed-wheel workflows across real persistence boundaries."""

from contextlib import closing
from copy import deepcopy
from decimal import Decimal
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
import uuid

import pytest

from plaina import json_filter, node_library
from plaina.api import ApiError
from plaina.definitions import text_definition
from plaina.runtime import open_workspace
from plaina.serialization import encode_json
from plaina.sources import FileStore


ROOT = Path(__file__).resolve().parents[1]
DOCUMENT = '[{"id":"a","state":"ready"},{"id":"b","state":"held"},{"id":"a","state":"ready"}]'
ROWS = [{"id": "a", "state": "ready"}, {"id": "b", "state": "held"},
        {"id": "a", "state": "ready"}]
SELECTED = [{"id": "a", "state": "ready"}, {"id": "a", "state": "ready"}]
ENCODED = '[{"id":"a","state":"ready"},{"id":"a","state":"ready"}]'
MESSAGE = "Literal JSON filter rejected the request"


def run_process(args, cwd, env=None):
    result = subprocess.run([str(arg) for arg in args], cwd=cwd, env=env,
        capture_output=True, text=True, encoding="utf-8", timeout=120,
        creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0)
    assert result.returncode == 0, result.stdout + result.stderr
    return result.stdout


@pytest.fixture(scope="session", autouse=True)
def installed_candidate(tmp_path_factory):
    """Build without mutating the checkout or installing into the shared cache."""
    scratch = tmp_path_factory.mktemp("filter-wheel")
    source = scratch / "source"
    source.mkdir()
    for name in ("pyproject.toml", "README.md", "MANIFEST.in"):
        shutil.copy2(ROOT / name, source / name)
    shutil.copytree(ROOT / "src", source / "src",
                    ignore=shutil.ignore_patterns("*.egg-info", "__pycache__"))
    wheels, target = scratch / "wheels", scratch / "target"
    run_process([sys.executable, "-I", "-m", "pip", "wheel", "--no-index", "--no-deps",
        "--no-build-isolation", "--wheel-dir", wheels, source], scratch)
    wheel, = wheels.glob("*.whl")
    run_process([sys.executable, "-I", "-m", "pip", "install", "--no-index", "--no-deps",
                 "--no-compile", "--target", target, wheel], scratch)
    artifact = hashlib.sha256(wheel.read_bytes()).hexdigest()
    env = {**os.environ, "PYTHONPATH": str(target), "PYTHONDONTWRITEBYTECODE": "1"}
    probe = run_process([sys.executable, "-B", "-c", '''
import hashlib, json
from pathlib import Path
from plaina import json_filter, node_library, text
from plaina.runtime import open_workspace
with open_workspace("probe-workspace") as runtime:
    print(json.dumps({"artifact": runtime.describe()["artifact_sha256"], "modules": {
        module.__name__: {"file": module.__file__,
            "sha256": hashlib.sha256(Path(module.__file__).read_bytes()).hexdigest()}
        for module in (json_filter, node_library, text)}}))
'''], scratch, env)
    evidence = json.loads(probe)
    assert evidence["artifact"] == artifact
    # Candidate bytes are read independently, not from wheel RECORD or build output.
    for name, module in evidence["modules"].items():
        candidate = ROOT / "src" / "plaina" / (name.rsplit(".", 1)[1] + ".py")
        assert Path(module["file"]).is_relative_to(target)
        assert module["sha256"] == hashlib.sha256(candidate.read_bytes()).hexdigest()
    (scratch / "provenance.json").write_text(json.dumps(evidence, indent=2), encoding="utf-8")
    # Behavioral tests themselves must also consume an installed exact candidate.
    assert not Path(json_filter.__file__).is_relative_to(ROOT / "src")
    for module in (json_filter, node_library, importlib.import_module("plaina.text")):
        assert Path(module.__file__).read_bytes() == (
            ROOT / "src" / "plaina" / Path(module.__file__).name).read_bytes()
    with open_workspace(scratch / "current-host") as runtime:
        assert runtime.describe()["artifact_sha256"] is not None
    return evidence


def tagged(value):
    return {"kind": "json", "value": value}


def command(runtime, op, args, identity=None):
    receipt = runtime.invoke({"id": identity or uuid.uuid4().hex, "op": op, "args": args})
    assert receipt["disposition"] == "accepted", receipt
    assert receipt["error"] is None
    return receipt


def publish_code(runtime, root, module=None, *, name=None, content=None):
    data = Path(module.__file__).read_bytes() if module else content
    file = command(runtime, "file.create", {"owner": root,
        "relative_path": name or Path(module.__file__).name, "content": data.decode("utf-8"),
        "encoding": "utf-8", "immutable": True})["refs"]["file"]
    capture = command(runtime, "source.capture", {"file": file})["refs"]["capture"]
    artifact = runtime.describe()["artifact_sha256"]
    assert artifact is not None
    return {"source": capture, "sha256": hashlib.sha256(data).hexdigest(),
            "artifact_sha256": artifact, "entrypoint": "unused"}, file, data


def put(runtime, body):
    ref = command(runtime, "definition.put", {"body": body})["refs"]["definition"]
    return {"ref": ref, "revision": runtime.inspect(ref)["revision"]}


def edit(runtime, root, edits):
    return command(runtime, "graph.edit", {"composition": root,
        "expected_revision": runtime.inspect(root)["body"]["graph_revision"],
        "edits": edits})["refs"]


def add(key, definition, settings=None, state=None):
    child = {"key": key, "definition": definition, "settings": settings or {}}
    if state is not None:
        child["initial_state"] = state
    return {"kind": "add", "child": child}


def wire(source, target, port="input"):
    return {"kind": "connect", "binding": {"source": {"child": source, "port": "value"},
        "target": {"child": target, "port": port}, "order": 0, "read": "current"}}


def submit_args(runtime, node, inputs=None):
    return {"target": {"node": node, "port": "run"},
        "expected_definition": runtime.inspect(node)["body"]["definition"]["revision"],
        "inputs": inputs or {}, "parent": None}


def output_request(receipt):
    return {"kind": "execution_output", "execution": receipt["refs"]["execution"], "port": "value"}


def execution_count(runtime):
    with closing(sqlite3.connect(runtime.workspace.database)) as db:
        return db.execute("SELECT count(*) FROM executions").fetchone()[0]


def database_image(runtime):
    """Read every table, schema and cell via an independent SQLite connection."""
    with closing(sqlite3.connect(runtime.workspace.database)) as db:
        return tuple(db.iterdump())


def preserve_preimage(runtime, before):
    # Authored edits append/change owned records. Every original immutable revision,
    # code body, source capture and receipt must remain byte-for-byte readable.
    with closing(sqlite3.connect(runtime.workspace.database)) as db:
        after = {table: db.execute('SELECT * FROM "' + table + '"').fetchall()
                 for table in before}
    for table, rows in before.items():
        assert all(row in after[table] for row in rows), table


def immutable_preimage(runtime):
    with closing(sqlite3.connect(runtime.workspace.database)) as db:
        return {table: db.execute('SELECT * FROM "' + table + '"').fetchall()
                for table in ("revisions", "code", "source_bodies", "source_captures", "receipts")}


@pytest.fixture
def host(tmp_path):
    with open_workspace(tmp_path / "workspace") as runtime:
        root = command(runtime, "composition.create", {"name": "Literal records"})["refs"]["composition"]
        captured, _, _ = publish_code(runtime, root, json_filter)
        yield runtime, root, captured


class ListSubclass(list):
    pass


class StringSubclass(str):
    pass


class IntSubclass(int):
    pass


class FloatSubclass(float):
    pass


class DictSubclass(dict):
    pass


@pytest.mark.parametrize("values,path,equals,expected", [
    (ROWS, ["state"], "ready", SELECTED),
    ([], [], None, []), ([], ["missing", 2], "x", []),
    ([{"state": "held"}], ["state"], "ready", []),
    ([None, False, 0, 0.0, "0", [], {}], [], None, [None]),
    ([False, 0, 0.0, True, 1, 1.0], [], False, [False]),
    ([False, 0, 0.0, True, 1, 1.0], [], 0, [0]),
    ([False, 0, 0.0, True, 1, 1.0], [], True, [True]),
    ([False, 0, 0.0, True, 1, 1.0], [], 1, [1]),
    ([False, 0, 0.0, True, 1, 1.0], [], 1.0, [1.0]),
    ([0, 0.0, -0.0, False], [], 0.0, [0.0]),
    ([0, 0.0, -0.0, False], [], -0.0, [-0.0]),
    ([{"a": [{"b": None}], "keep": [1, {"x": 2}]}, {"a": [{"b": False}]}],
     ["a", 0, "b"], None, [{"a": [{"b": None}], "keep": [1, {"x": 2}]}]),
    ([{"__proto__": {"a.b": {"a/b": "caf\u00e9\U0001f680"}}, "": [None]}],
     ["__proto__", "a.b", "a/b"], "caf\u00e9\U0001f680",
     [{"__proto__": {"a.b": {"a/b": "caf\u00e9\U0001f680"}}, "": [None]}]),
    ([{"0": "literal"}], ["0"], "literal", [{"0": "literal"}]),
    ([{"": ""}], [""], "", [{"": ""}]),
    ([{"x": []}, {"x": {}}, {"x": None}], ["x"], None, [{"x": None}]),
    ([{"state": "ready", "nested": {"kind": "ref", "value": {"object": "absent"}}}],
     ["state"], "ready", [{"state": "ready", "nested": {"kind": "ref", "value": {"object": "absent"}}}]),
    ([7] * 1024, [], 7, [7] * 1024),
])
def test_literal_results_types_signs_order_and_detachment(values, path, equals, expected):
    before = encode_json({"values": values, "path": path, "equals": equals})
    result = json_filter.filter_values(values, path, equals)
    assert encode_json(result) == encode_json(expected)
    assert encode_json({"values": values, "path": path, "equals": equals}) == before
    if result and type(result[0]) is float and result[0] == 0:
        assert math.copysign(1, result[0]) == math.copysign(1, expected[0])
    if result and type(result[0]) is dict:
        result[0]["injected"] = True
        assert encode_json({"values": values, "path": path, "equals": equals}) == before


@pytest.mark.parametrize("values,path,equals,code", [
    (None, [], None, "invalid_command"), ((), [], None, "invalid_command"),
    (ListSubclass(), [], None, "invalid_command"),
    ([], ListSubclass(), None, "invalid_command"), ([], (), None, "invalid_command"),
    ([], [True], None, "invalid_command"), ([], [-1], None, "invalid_command"),
    ([], [1.0], None, "invalid_command"), ([], [IntSubclass(0)], None, "invalid_command"),
    ([], [StringSubclass("x")], None, "invalid_command"), ([], [None], None, "invalid_command"),
    ([], [], [], "invalid_command"), ([], [], {}, "invalid_command"),
    ([], [], Decimal("1"), "invalid_command"), ([], [], IntSubclass(1), "invalid_command"),
    ([], [], FloatSubclass(1), "invalid_command"), ([], [], StringSubclass("x"), "invalid_command"),
    ([], [], float("nan"), "invalid_command"), ([], [], float("inf"), "invalid_command"),
    ([], [], float("-inf"), "invalid_command"),
    ([{"x": 0, "unselected": float("nan")}], ["x"], 1, "invalid_command"),
    ([{"x": 0, "unselected": set()}], ["x"], 1, "invalid_command"),
    ([{"x": 0, "unselected": DictSubclass()}], ["x"], 1, "invalid_command"),
    ([{"x": 0, "unselected": IntSubclass(1)}], ["x"], 1, "invalid_command"),
    ([{1: "bad"}], [], None, "invalid_command"),
    ([], ["\ud800"], None, "invalid_utf8"), ([], [], "\udfff", "invalid_utf8"),
    ([{"x": 0, "unselected": "\ud800"}], ["x"], 1, "invalid_utf8"),
    ([{"x": 0, "\ud800": "unused"}], ["x"], 1, "invalid_utf8"),
    ([{"x": 1}, {}], ["x"], 1, "invalid_selection"),
    ([{"x": None}, {}], ["x"], None, "invalid_selection"),
    ([{"x": 1}, {"x": []}], ["x", 0], 1, "invalid_selection"),
    ([[1], []], [0], 1, "invalid_selection"),
    ([{"0": 1}], [0], 1, "invalid_selection"),
    ([[1]], ["0"], 1, "invalid_selection"),
    ([{"a": None}], ["a", "b"], None, "invalid_selection"),
    ([None] * 1025, [], None, "size_limit"), ([], [0] * 33, None, "size_limit"),
    pytest.param([], [], 10**5000, "size_limit", id="integer-conversion-limit"),
    ([{"x": 0, "unselected": "\u00e9" * 32768}], ["x"], 1, "size_limit"),
])
def test_whole_request_refusals_are_fixed_and_payload_free(values, path, equals, code):
    with pytest.raises(ApiError) as failure:
        json_filter.filter_values(values, path, equals)
    assert failure.value.error == {"code": code, "message": MESSAGE, "refs": [], "evidence": []}


def test_cycles_complete_combined_budgets_and_validation_before_traversal():
    cycle = []
    cycle.append(cycle)
    for values, path, equals, code in [
        ([{"x": 0, "unused": cycle}], ["x"], 1, "invalid_command"),
        # Each operand fits alone; the combined request does not.
        (["x" * 32768], [], "x" * 32768, "size_limit"),
        ([list(range(16)) for _ in range(1024)], [], None, "size_limit"),
        ([{}, {"unused": "\ud800"}], ["missing"], None, "invalid_utf8"),
    ]:
        with pytest.raises(ApiError) as failure:
            json_filter.filter_values(values, path, equals)
        assert failure.value.error["code"] == code
    nested = 0
    for _ in range(14):
        nested = [nested]
    assert json_filter.filter_values([nested], [], None) == []
    with pytest.raises(ApiError) as failure:
        json_filter.filter_values([[nested]], [], None)
    assert failure.value.error["code"] == "size_limit"
    # The wrapper bytes count too; exact inclusive wire budget, then one over.
    base = len(encode_json({"values": [""], "path": [], "equals": None}))
    assert json_filter.filter_values(["x" * (65536 - base)], [], None) == []
    with pytest.raises(ApiError) as failure:
        json_filter.filter_values(["x" * (65537 - base)], [], None)
    assert failure.value.error["code"] == "size_limit"


def test_declaration_is_detached_generic_and_performs_no_runtime_work(host):
    runtime, _, captured = host
    before = database_image(runtime)
    original = deepcopy(captured)
    body = json_filter.filter_definition(captured)
    schema = node_library.node_definition(captured, "encode_json")["ports"][0]["type"]
    assert body["ports"] == [
        *[{"id": name, "direction": "in", "mode": "value", "type": schema,
           "cardinality": "one"} for name in ("input", "path", "equals")],
        {"id": "run", "direction": "in", "mode": "action", "type": {"type": "null"}, "cardinality": "one"},
        {"id": "value", "direction": "out", "mode": "value", "type": schema, "cardinality": "one"}]
    assert body["defaults"] == {}
    assert body["state"] == {"schema": {"type": "object", "additionalProperties": False}, "initial": {}}
    assert body["execution"] == {"behavior": "pure", "effects": []}
    assert body["implementation"] == {"kind": "python", "code": {**original, "entrypoint": "execute_filter"}}
    body["implementation"]["code"]["source"]["object"] = "mutated"
    body["ports"][0]["type"]["properties"]["kind"]["const"] = "text"
    assert captured == original
    assert json_filter.filter_definition(captured)["ports"][1]["type"] == schema
    assert database_image(runtime) == before


def test_retained_scalar_and_nested_literal_paths_use_the_same_ordinary_leaf(host):
    runtime, root, captured = host
    definition = put(runtime, json_filter.filter_definition(captured))
    node = edit(runtime, root, [add("filter", definition)])["filter"]
    cases = [
        ([False, 0, 1, 1.0, -0.0, 0.0, None, [], {}], [], False, [False]),
        ([False, 0, 1, 1.0, -0.0, 0.0, None, [], {}], [], 1.0, [1.0]),
        ([False, 0, 1, 1.0, -0.0, 0.0, None, [], {}], [], -0.0, [-0.0]),
        ([False, 0, 1, 1.0, -0.0, 0.0, None, [], {}], [], None, [None]),
        ([{"__proto__": [{"a.b/c": "\u00e9\U0001f680"}], "keep": {"all": [1, None]}}],
         ["__proto__", 0, "a.b/c"], "\u00e9\U0001f680",
         [{"__proto__": [{"a.b/c": "\u00e9\U0001f680"}], "keep": {"all": [1, None]}}]),
        ([], [0] * 32, None, []),
        ([{"x": []}, {"x": {}}], ["x"], "unused", []),
    ]
    for index, (values, path, equals, expected) in enumerate(cases):
        inputs = {"input": tagged(values), "path": tagged(path), "equals": tagged(equals)}
        receipt = command(runtime, "execution.submit", submit_args(runtime, node, inputs))
        result = runtime.read(output_request(receipt))
        assert encode_json(result["value"]) == encode_json(tagged(expected))
        consumed = runtime.inspect(receipt["refs"]["execution"])["body"]["inputs"]
        expected_inputs = {name: {"value": value, "sources": []} for name, value in inputs.items()}
        # Runtime canonicalizes object-key order; scalar types and zero signs
        # must survive that canonicalization and the actual SQLite round trip.
        assert json.dumps(consumed, sort_keys=True) == json.dumps(expected_inputs, sort_keys=True)
        assert execution_count(runtime) == index + 1


def set_text(runtime, node, document):
    return command(runtime, "state.compare_set", {"instance": node,
        "expected_revision": runtime.inspect(node)["body"]["state_revision"],
        "value": {"text": document}})


def build_workflow(runtime, root, sink_path):
    records = {name: publish_code(runtime, root, module) for name, module in (
        ("filter", json_filter), ("library", node_library),
        ("text", importlib.import_module("plaina.text")))}
    definitions = {
        "text": put(runtime, text_definition(records["text"][0])),
        "decode": put(runtime, node_library.node_definition(records["library"][0], "decode_json")),
        "filter": put(runtime, json_filter.filter_definition(records["filter"][0])),
        "encode": put(runtime, node_library.node_definition(records["library"][0], "encode_json")),
    }
    sink_code, sink_file, sink_data = publish_code(runtime, root, name="sink.py", content=b'''
from pathlib import Path
def execute(context, inputs):
    path = context.runtime.inspect(context.instance)["body"]["settings"]["sink"]
    with Path(path).open("ab") as stream:
        stream.write(inputs["input"]["value"]["value"].encode("utf-8"))
    return {"value": inputs["input"]}
''')
    sink = node_library.node_definition(sink_code, "encode_json")
    sink["ports"][0]["type"] = deepcopy(sink["ports"][-1]["type"])
    sink["execution"] = {"behavior": "explicit", "effects": ["local_commit"]}
    sink["implementation"]["code"]["entrypoint"] = "execute"
    definitions["sink"] = put(runtime, sink)
    records["sink"] = sink_code, sink_file, sink_data
    refs = edit(runtime, root, [
        add("text", definitions["text"], state={"text": DOCUMENT}),
        add("decode", definitions["decode"]),
        add("filter", definitions["filter"], {"path": tagged(["state"]), "equals": tagged("ready")}),
        add("encode", definitions["encode"]), add("sink", definitions["sink"], {"sink": str(sink_path)}),
        wire("text", "decode"), wire("decode", "filter"),
        wire("filter", "encode"), wire("encode", "sink")])
    return refs, definitions, records


def assert_source_bytes(runtime, records):
    for code, file, data in records.values():
        metadata = runtime.inspect(file)["body"]
        current_path = runtime.workspace.path / ".plaina" / "files" / metadata["path"]
        assert current_path.read_bytes() == data
        retained = runtime.read({"kind": "capture", "capture": code["source"]})
        assert retained["value"] == {"kind": "text", "value": data.decode("utf-8")}
        assert hashlib.sha256(retained["value"]["value"].encode("utf-8")).hexdigest() == code["sha256"]
        assert retained["sources"][0]["revision"] == runtime.inspect(code["source"])["revision"]


def test_editable_workflow_retains_exact_evidence_across_reopen(tmp_path, monkeypatch):
    workspace, sink_path = tmp_path / "workspace", tmp_path / "sink.json"
    sink_path.write_bytes(b"scratch-preimage\n")
    with open_workspace(workspace) as runtime:
        assert isinstance(runtime.sources, FileStore)
        root = command(runtime, "composition.create", {"name": "Select records"})["refs"]["composition"]
        original_db = database_image(runtime)
        original_rows = immutable_preimage(runtime)
        refs, definitions, records = build_workflow(runtime, root, sink_path)
        assert original_db
        preserve_preimage(runtime, original_rows)
        assert execution_count(runtime) == 0
        assert_source_bytes(runtime, records)
        before = database_image(runtime)
        state_revision = runtime.inspect(refs["text"])["body"]["state_revision"]
        sources = [{"kind": "state", "ref": refs["text"], "revision": state_revision},
                   {"kind": "definition", **definitions["text"]},
                   {"kind": "definition", **definitions["decode"]}]
        for _ in range(2):
            assert runtime.evaluate({"node": refs["filter"], "port": "value"}) == {
                "value": tagged(SELECTED), "sources": sources + [{"kind": "definition", **definitions["filter"]}]}
            assert runtime.evaluate({"node": refs["encode"], "port": "value"})["value"] == {
                "kind": "text", "value": ENCODED}
        assert runtime.evaluate({"node": refs["sink"], "port": "value"})["error"]["code"] == "activation_required"
        assert database_image(runtime) == before
        assert sink_path.read_bytes() == b"scratch-preimage\n"
        args = submit_args(runtime, refs["filter"])
        receipt = command(runtime, "execution.submit", args, "original-filter")
        request = output_request(receipt)
        saved = runtime.read(request)
        execution = runtime.inspect(receipt["refs"]["execution"])["body"]
        assert execution["status"] == "succeeded"
        assert execution["dispatch"] == "not_dispatched"
        assert execution["definition"] == definitions["filter"]
        assert execution["inputs"] == {
            "input": {"value": tagged(ROWS), "sources": sources},
            "path": {"value": tagged(["state"]), "sources": []},
            "equals": {"value": tagged("ready"), "sources": []}}
        assert execution["outputs"] == {"value": saved}
        assert saved == {"value": tagged(SELECTED),
                         "sources": sources + [{"kind": "definition", **definitions["filter"]}]}
        assert execution_count(runtime) == 1
        assert sink_path.read_bytes() == b"scratch-preimage\n"
        for key in ("text", "decode", "filter", "encode"):
            body = runtime.inspect(definitions[key]["ref"])
            assert body["revision"] == definitions[key]["revision"]
            record = records["library" if key in ("decode", "encode") else key]
            assert body["body"]["implementation"]["code"]["source"] == record[0]["source"]
        retained_rows = immutable_preimage(runtime)
        set_text(runtime, refs["text"], '[{"id":"b","state":"ready","extra":[null,{"n":3}]}]')
        new_revision = runtime.inspect(refs["text"])["body"]["state_revision"]
        assert new_revision != state_revision
        edited = database_image(runtime)
        fresh = runtime.evaluate({"node": refs["filter"], "port": "value"})
        assert fresh["value"] == tagged([{"id": "b", "state": "ready", "extra": [None, {"n": 3}]}])
        assert fresh["sources"][0] == {"kind": "state", "ref": refs["text"], "revision": new_revision}
        assert database_image(runtime) == edited
        second = command(runtime, "execution.submit", args, "changed-filter")
        assert runtime.read(output_request(second)) == fresh
        assert execution_count(runtime) == 2
        assert runtime.read(request) == saved
        assert runtime.inspect(receipt["refs"]["execution"])["body"] == execution
        preserve_preimage(runtime, retained_rows)
        assert_source_bytes(runtime, records)
    with open_workspace(workspace) as runtime:
        before = database_image(runtime)
        calls = []
        original_leaf = runtime._leaf
        original_read = runtime.sources.read

        def counted_leaf(*args, **kwargs):
            calls.append("leaf")
            return original_leaf(*args, **kwargs)

        def counted_read(*args, **kwargs):
            calls.append("source")
            return original_read(*args, **kwargs)

        monkeypatch.setattr(runtime, "_leaf", counted_leaf)
        monkeypatch.setattr(runtime.sources, "read", counted_read)
        for _ in range(2):
            assert runtime.read(request) == saved
            assert command(runtime, "execution.submit", args, "original-filter") == receipt
        conflict = runtime.invoke({"id": "original-filter", "op": "execution.submit",
            "args": {**args, "inputs": {"equals": tagged("held")}}})
        assert conflict["error"]["code"] == "command_conflict"
        assert calls == []
        assert database_image(runtime) == before
        assert runtime.inspect(receipt["refs"]["execution"])["body"] == execution
        assert execution_count(runtime) == 2
        assert sink_path.read_bytes() == b"scratch-preimage\n"
        assert_source_bytes(runtime, records)
        assert runtime.evaluate({"node": refs["encode"], "port": "value"})["value"] == {
            "kind": "text", "value": '[{"extra":[null,{"n":3}],"id":"b","state":"ready"}]'}
        assert "leaf" in calls
        # Only an explicit consumer action may change the scratch sink.
        command(runtime, "execution.submit", submit_args(runtime, refs["sink"]), "write-sink")
        assert sink_path.read_bytes() == b'scratch-preimage\n[{"extra":[null,{"n":3}],"id":"b","state":"ready"}]'
        assert execution_count(runtime) == 3


@pytest.mark.parametrize("inputs,code", [
    ({}, "missing_port"),
    ({"input": tagged([]), "path": tagged([])}, "missing_port"),
    ({"input": {"kind": "text", "value": "[]"}, "path": tagged([]), "equals": tagged(None)}, "invalid_command"),
    ({"input": tagged([]), "path": {"kind": "text", "value": "[]"}, "equals": tagged(None)}, "invalid_command"),
    ({"input": tagged([]), "path": tagged([]), "equals": {"kind": "text", "value": "x"}}, "invalid_command"),
])
def test_tagged_input_refusals_precede_admission(host, inputs, code):
    runtime, root, captured = host
    definition = put(runtime, json_filter.filter_definition(captured))
    node = edit(runtime, root, [add("filter", definition)])["filter"]
    before = immutable_preimage(runtime)
    receipt = runtime.invoke({"id": "refused", "op": "execution.submit",
                              "args": submit_args(runtime, node, inputs)})
    assert receipt["disposition"] == "rejected"
    assert receipt["error"]["code"] == code
    assert receipt["refs"] == {}
    assert execution_count(runtime) == 0
    preserve_preimage(runtime, before)


@pytest.mark.parametrize("value,path,equals,code", [
    ([], [True], None, "invalid_command"), ([], "state", None, "invalid_command"),
    ([], [], [], "invalid_command"),
    ([{"state": "ready"}, {}], ["state"], "ready", "invalid_selection"),
    ([{"a": [1]}, {"a": []}], ["a", 0], 1, "invalid_selection"),
    ([{"state": "ready", "unused": "x" * 65536}], ["state"], "ready", "size_limit"),
    ([None] * 1025, [], None, "size_limit"),
    ([list(range(16)) for _ in range(1024)], [], None, "size_limit"),
    ([[[[[[[[[[[[[[[[0]]]]]]]]]]]]]]]], [], None, "size_limit"),
])
def test_transform_failures_are_accepted_retained_and_recoverable(host, value, path, equals, code):
    runtime, root, captured = host
    definition = put(runtime, json_filter.filter_definition(captured))
    node = edit(runtime, root, [add("filter", definition)])["filter"]
    inputs = {"input": tagged(value), "path": tagged(path), "equals": tagged(equals)}
    receipt = command(runtime, "execution.submit", submit_args(runtime, node, inputs), "failed-filter")
    failed = runtime.inspect(receipt["refs"]["execution"])["body"]
    assert failed["status"] == "failed"
    assert failed["outputs"] is None
    assert failed["error"] == {"code": code, "message": MESSAGE, "refs": [], "evidence": []}
    assert failed["inputs"] == {name: {"value": data, "sources": []} for name, data in inputs.items()}
    assert runtime.read(output_request(receipt))["error"]["code"] == "execution_unsuccessful"
    corrected = {"input": tagged(ROWS), "path": tagged(["state"]), "equals": tagged("ready")}
    recovered = command(runtime, "execution.submit", submit_args(runtime, node, corrected), "recovered-filter")
    assert runtime.read(output_request(recovered))["value"] == tagged(SELECTED)
    assert execution_count(runtime) == 2
    workspace = runtime.workspace.path
    runtime.close()
    with open_workspace(workspace) as reopened:
        assert reopened.inspect(receipt["refs"]["execution"])["body"] == failed
        assert reopened.read(output_request(recovered))["value"] == tagged(SELECTED)


def test_producer_edit_and_path_correction_preserve_failed_evidence(tmp_path):
    workspace = tmp_path / "workspace"
    with open_workspace(workspace) as runtime:
        root = command(runtime, "composition.create", {"name": "Recovery"})["refs"]["composition"]
        refs, _, _ = build_workflow(runtime, root, tmp_path / "sink")
        set_text(runtime, refs["text"], '[{"state":"ready"},{}]')
        args = submit_args(runtime, refs["filter"])
        failed_receipt = command(runtime, "execution.submit", args, "bad-later-record")
        failed = runtime.inspect(failed_receipt["refs"]["execution"])["body"]
        assert failed["status"] == "failed" and failed["outputs"] is None
        assert failed["error"]["code"] == "invalid_selection"
        assert failed["inputs"]["input"]["value"] == tagged([{"state": "ready"}, {}])
        set_text(runtime, refs["text"], '[{"status":"ready","id":"fixed"}]')
        edit(runtime, root, [{"kind": "settings", "child": "filter",
            "settings": {"path": tagged(["status"]), "equals": tagged("ready")}}])
        recovered = command(runtime, "execution.submit", args, "fixed-producer-path")
        assert runtime.read(output_request(recovered))["value"] == tagged([{"status": "ready", "id": "fixed"}])
    with open_workspace(workspace) as runtime:
        assert runtime.inspect(failed_receipt["refs"]["execution"])["body"] == failed
        assert command(runtime, "execution.submit", args, "bad-later-record") == failed_receipt
        assert execution_count(runtime) == 2
        assert not (tmp_path / "sink").exists()


@pytest.mark.parametrize("field,code", [("sha256", "integrity_error"),
                                        ("artifact_sha256", "invalid_version")])
def test_real_source_digest_and_artifact_refusals(host, field, code):
    runtime, _, captured = host
    body = json_filter.filter_definition(captured)
    body["implementation"]["code"][field] = "b" * 64
    receipt = runtime.invoke({"id": "bad-code", "op": "definition.put", "args": {"body": body}})
    assert receipt["disposition"] == "rejected"
    assert receipt["error"]["code"] == code
    assert execution_count(runtime) == 0
