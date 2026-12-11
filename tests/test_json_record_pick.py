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

from plaina import json_record_pick, json_projection, node_library
from plaina.api import ApiError
from plaina.definitions import text_definition
from plaina.runtime import open_workspace
from plaina.serialization import encode_json
from plaina.sources import FileStore


ROOT = Path(__file__).resolve().parents[1]
DOCUMENT = '[{"id":"b","n":2,"extra":false},{"id":"a","n":1,"extra":null}]'
RECORDS = [{"id": "b", "n": 2, "extra": False}, {"id": "a", "n": 1, "extra": None}]
SELECTED = [{"n": 2, "id": "b"}, {"n": 1, "id": "a"}]
MESSAGE = "Literal JSON record selection rejected the request"


def run_process(args, cwd, env=None):
    result = subprocess.run([str(arg) for arg in args], cwd=cwd, env=env,
        capture_output=True, text=True, encoding="utf-8", timeout=120,
        creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0)
    assert result.returncode == 0, result.stdout + result.stderr
    return result.stdout


@pytest.fixture(scope="session", autouse=True)
def installed_candidate(tmp_path_factory):
    """Build without mutating the checkout or installing into the shared cache."""
    scratch = tmp_path_factory.mktemp("record-pick-wheel")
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
from plaina import json_record_pick, json_projection, node_library, text
from plaina.runtime import open_workspace
with open_workspace("probe-workspace") as runtime:
    print(json.dumps({"artifact": runtime.describe()["artifact_sha256"], "modules": {
        module.__name__: {"file": module.__file__,
            "sha256": hashlib.sha256(Path(module.__file__).read_bytes()).hexdigest()}
        for module in (json_record_pick, json_projection, node_library, text)}}))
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
    assert not Path(json_record_pick.__file__).is_relative_to(ROOT / "src")
    for module in (json_record_pick, json_projection, node_library, importlib.import_module("plaina.text")):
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


class ListSubclass(list):
    pass


class DictSubclass(dict):
    pass


class StringSubclass(str):
    pass


class IntSubclass(int):
    pass


@pytest.mark.parametrize("records,keys,expected", [
    (RECORDS, ["n", "id"], SELECTED),
    (RECORDS, [], [{}, {}]), ([], ["missing"], []), ([], [], []),
    ([{}, {}], [], [{}, {}]),
    ([{"id": "b"}, {"id": "b"}, {"id": "a"}], ["id"],
     [{"id": "b"}, {"id": "b"}, {"id": "a"}]),
    ([{"a.b": "literal", "a": {"b": "nested"}, "": None,
       "__proto__": False, "0": 0, "a/b": {"$ref": "opaque"}}],
     ["a.b", "", "__proto__", "0", "a/b"],
     [{"a.b": "literal", "": None, "__proto__": False, "0": 0, "a/b": {"$ref": "opaque"}}]),
    ([{"e\u0301": 1, "\u00e9": 2, "A": 3, "a": 4}], ["\u00e9", "a"],
     [{"\u00e9": 2, "a": 4}]),
])
def test_literal_rows_field_order_and_input_preservation(records, keys, expected):
    before = encode_json({"records": records, "keys": keys})
    result = json_record_pick.pick_records(records, keys)
    assert encode_json(result) == encode_json(expected)
    assert all(list(row) == keys for row in result)
    assert encode_json({"records": records, "keys": keys}) == before


def test_scalar_types_signs_and_detachment_across_rows_and_fields():
    shared = {"items": [None, False, 0, 1.0, -0.0]}
    record = {"first": shared, "second": shared}
    records = [record, record]
    result = json_record_pick.pick_records(records, ["second", "first"])
    values = result[0]["first"]["items"]
    assert values == [None, False, 0, 1.0, -0.0]
    assert [type(x) for x in values] == [type(None), bool, int, float, float]
    assert math.copysign(1, values[-1]) == -1
    result[0]["first"]["items"].append(9)
    assert result[0]["second"] == {"items": [None, False, 0, 1.0, -0.0]}
    assert result[1]["first"] == {"items": [None, False, 0, 1.0, -0.0]}
    assert shared == {"items": [None, False, 0, 1.0, -0.0]}
    shared["items"].clear()
    assert result[1]["second"] == {"items": [None, False, 0, 1.0, -0.0]}


@pytest.mark.parametrize("records,keys,code", [
    (None, [], "invalid_command"), ({}, [], "invalid_command"),
    ((), [], "invalid_command"), (ListSubclass(), [], "invalid_command"),
    ([], (), "invalid_command"), ([], ListSubclass(), "invalid_command"),
    ([{}, None], [], "invalid_command"), ([{}, []], [], "invalid_command"),
    ([{}, 1], [], "invalid_command"), ([DictSubclass()], [], "invalid_command"),
    ([], [False], "invalid_command"), ([], [0], "invalid_command"),
    ([], [None], "invalid_command"), ([], [StringSubclass("a")], "invalid_command"),
    ([{1: "bad"}], [], "invalid_command"),
    ([{"a": 1}, {}], ["a"], "invalid_selection"),
    ([{"a": 1}], ["a", "a"], "invalid_selection"),
    ([], ["a", "a"], "invalid_selection"),
    ([{"a": {"b": 1}}], ["a.b"], "invalid_selection"),
    ([{}, {"unused": float("nan")}], [], "invalid_command"),
    ([{}, {"unused": float("inf")}], [], "invalid_command"),
    ([{}, {"unused": Decimal("1")}], [], "invalid_command"),
    ([{}, {"unused": IntSubclass(1)}], [], "invalid_command"),
    ([{}, {"unused": (1,)}], [], "invalid_command"),
    ([{}, {"unused": set()}], [], "invalid_command"),
    ([{}, {"unused": b"data"}], [], "invalid_command"),
    ([{}, {"unused": "\ud800"}], [], "invalid_utf8"),
    ([{}, {"\udfff": 1}], [], "invalid_utf8"),
    ([], ["\ud800"], "invalid_utf8"),
    ([{"a": 1}, {"unused": "\ud800"}], ["a"], "invalid_utf8"),
    ([{"unused": "\ud800"}], ["a", "a"], "invalid_utf8"),
    pytest.param([{"unused": 10**5000}], [], "size_limit", id="integer-limit"),
])
def test_complete_request_refusals_are_sanitized(records, keys, code):
    with pytest.raises(ApiError) as failure:
        json_record_pick.pick_records(records, keys)
    assert failure.value.error == {"code": code, "message": MESSAGE, "refs": [], "evidence": []}


def test_inclusive_row_key_counts_and_one_over():
    assert json_record_pick.pick_records([{}] * 1024, []) == [{}] * 1024
    keys = [str(i) for i in range(1024)]
    record = dict.fromkeys(keys, None)
    assert json_record_pick.pick_records([record], keys) == [dict.fromkeys(keys, None)]
    assert json_record_pick.pick_records([], keys) == []
    for records, selection in (([{}] * 1025, []), ([], keys + ["extra"])):
        with pytest.raises(ApiError) as failure:
            json_record_pick.pick_records(records, selection)
        assert failure.value.error["code"] == "size_limit"


def test_cycles_and_inclusive_combined_byte_depth_value_budgets():
    cycle = []
    cycle.append(cycle)
    with pytest.raises(ApiError) as failure:
        json_record_pick.pick_records([{}, {"unused": cycle}], [])
    assert failure.value.error["code"] == "invalid_command"
    # Eight occurrences outside the unselected array's members.
    assert json_record_pick.pick_records([{"a": [0] * 16376}], []) == [{}]
    nested = 0
    for _ in range(13):
        nested = [nested]
    assert json_record_pick.pick_records([{"a": nested}], ["a"]) == [{"a": nested}]
    base = len(b'{"records":[{"a":""}],"keys":[]}')
    exact = "\u00e9" * ((65536 - base) // 2) + "x" * ((65536 - base) % 2)
    assert len(encode_json({"records": [{"a": exact}], "keys": []})) == 65536
    assert json_record_pick.pick_records([{"a": exact}], []) == [{}]
    for records in ([{"a": [0] * 16377}], [{"a": [nested]}], [{"a": exact + "x"}]):
        with pytest.raises(ApiError) as failure:
            json_record_pick.pick_records(records, [])
        assert failure.value.error["code"] == "size_limit"
    key = "x" * 32768
    assert len(encode_json([{key: None}])) < 65536
    assert len(encode_json([key])) < 65536
    with pytest.raises(ApiError) as failure:
        json_record_pick.pick_records([{key: None}], [key])
    assert failure.value.error["code"] == "size_limit"


def test_inclusive_tagged_result_budget_and_one_over():
    # This shortest selected name makes request and tagged result equally large.
    base = len(b'{"kind":"json","value":[{"":""}]}')
    exact = "x" * (65536 - base)
    assert len(encode_json({"kind": "json", "value": [{"": exact}]})) == 65536
    assert len(encode_json({"records": [{"": exact}], "keys": [""]})) == 65536
    assert json_record_pick.pick_records([{"": exact}], [""]) == [{"": exact}]
    with pytest.raises(ApiError) as failure:
        json_record_pick.pick_records([{"": exact + "x"}], [""])
    assert failure.value.error["code"] == "size_limit"


@pytest.fixture
def host(tmp_path):
    with open_workspace(tmp_path / "workspace") as runtime:
        root = command(runtime, "composition.create", {"name": "Report fields"})["refs"]["composition"]
        code, _, _ = publish_code(runtime, root, json_record_pick)
        yield runtime, root, code


def test_definition_is_detached_required_generic_and_inert(host):
    runtime, _, code = host
    before, original = database_image(runtime), deepcopy(code)
    body = json_record_pick.record_pick_definition(code)
    schema = node_library.node_definition(code, "encode_json")["ports"][0]["type"]
    assert body["ports"] == [
        *[{"id": name, "direction": "in", "mode": "value", "type": schema,
           "cardinality": "one"} for name in ("input", "keys")],
        {"id": "run", "direction": "in", "mode": "action", "type": {"type": "null"}, "cardinality": "one"},
        {"id": "value", "direction": "out", "mode": "value", "type": schema, "cardinality": "one"}]
    assert body["defaults"] == {}
    assert body["state"] == {"schema": {"type": "object", "additionalProperties": False}, "initial": {}}
    assert body["execution"] == {"behavior": "pure", "effects": []}
    assert body["implementation"]["code"] == {**code, "entrypoint": "execute_pick_records"}
    body["implementation"]["code"]["source"]["object"] = "changed"
    body["ports"][0]["type"]["properties"]["kind"]["const"] = "text"
    assert code == original
    assert json_record_pick.record_pick_definition(code)["ports"][0]["type"] == schema
    assert database_image(runtime) == before


def build_workflow(runtime, root, sink_path=None):
    records = {name: publish_code(runtime, root, module) for name, module in (
        ("pick", json_record_pick), ("project", json_projection),
        ("library", node_library), ("text", importlib.import_module("plaina.text")))}
    definitions = {
        "text": put(runtime, text_definition(records["text"][0])),
        "pick": put(runtime, json_record_pick.record_pick_definition(records["pick"][0])),
        "project": put(runtime, json_projection.projection_definition(records["project"][0])),
        **{name: put(runtime, node_library.node_definition(records["library"][0], operation))
           for name, operation in (("decode", "decode_json"), ("encode", "encode_json"))}}
    edits = [
        add("text", definitions["text"], state={"text": DOCUMENT}),
        add("keys", definitions["text"], state={"text": '["n","id"]'}),
        add("decode", definitions["decode"]), add("decode_keys", definitions["decode"]),
        add("pick", definitions["pick"]), add("encode", definitions["encode"]),
        add("project", definitions["project"], {"path": tagged(["id"])}),
        wire("text", "decode"), wire("keys", "decode_keys"),
        wire("decode", "pick"), wire("decode_keys", "pick", "keys"),
        wire("pick", "encode"), wire("pick", "project")]
    if sink_path is not None:
        code, file, data = publish_code(runtime, root, name="sink.py", content=b'''
from pathlib import Path

def execute(context, inputs):
    path = context.runtime.inspect(context.instance)["body"]["settings"]["sink"]
    with Path(path).open("ab") as stream:
        stream.write(inputs["input"]["value"]["value"].encode("utf-8"))
    return {"value": inputs["input"]}
''')
        sink = node_library.node_definition(code, "encode_json")
        sink["ports"][0]["type"] = deepcopy(sink["ports"][-1]["type"])
        sink["execution"] = {"behavior": "explicit", "effects": ["local_commit"]}
        sink["implementation"]["code"]["entrypoint"] = "execute"
        definitions["sink"] = put(runtime, sink)
        records["sink"] = code, file, data
        edits += [add("sink", definitions["sink"], {"sink": str(sink_path)}), wire("encode", "sink")]
    refs = edit(runtime, root, edits)
    return refs, definitions, records


def set_text(runtime, node, document):
    command(runtime, "state.compare_set", {"instance": node,
        "expected_revision": runtime.inspect(node)["body"]["state_revision"],
        "value": {"text": document}})


def state_source(runtime, node):
    return {"kind": "state", "ref": node,
            "revision": runtime.inspect(node)["body"]["state_revision"]}


def test_editable_composition_retains_original_observations_and_reopens(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    sink_path = tmp_path / "sink.json"
    sink_path.write_bytes(b"sentinel\n")
    with open_workspace(workspace) as runtime:
        assert isinstance(runtime.sources, FileStore)
        assert runtime.describe()["limits"] == {"iterations": 2, "descendants": 8, "depth": 4,
            "retained_bytes": 1048576, "deadline_ms": 30000}
        root = command(runtime, "composition.create", {"name": "Report fields"})["refs"]["composition"]
        refs, definitions, records = build_workflow(runtime, root, sink_path)
        assert execution_count(runtime) == 0
        for name, (code, file, data) in records.items():
            if name != "sink":
                assert data == (ROOT / "src/plaina" / Path(runtime.inspect(file)["body"]["path"]).name).read_bytes()
            assert runtime.read({"kind": "capture", "capture": code["source"]})["value"] == {
                "kind": "text", "value": data.decode("utf-8")}
        input_sources = [state_source(runtime, refs["text"]),
            {"kind": "definition", **definitions["text"]}, {"kind": "definition", **definitions["decode"]}]
        key_sources = [state_source(runtime, refs["keys"]),
            {"kind": "definition", **definitions["text"]}, {"kind": "definition", **definitions["decode"]}]
        # Shared definition provenance is deduplicated in the output observation.
        expected = {"value": tagged(SELECTED), "sources": input_sources + [key_sources[0],
            {"kind": "definition", **definitions["pick"]}]}
        before = database_image(runtime)
        for _ in range(2):
            assert runtime.evaluate({"node": refs["pick"], "port": "value"}) == expected
            assert runtime.evaluate({"node": refs["project"], "port": "value"})["value"] == tagged(["b", "a"])
            assert runtime.evaluate({"node": refs["encode"], "port": "value"})["value"] == {
                "kind": "text", "value": '[{"id":"b","n":2},{"id":"a","n":1}]'}
        assert database_image(runtime) == before
        assert runtime.evaluate({"node": refs["sink"], "port": "value"})["error"]["code"] == "activation_required"
        assert sink_path.read_bytes() == b"sentinel\n"
        args = submit_args(runtime, refs["pick"])
        receipt = command(runtime, "execution.submit", args, "original-report")
        saved = runtime.read(output_request(receipt))
        original = runtime.inspect(receipt["refs"]["execution"])["body"]
        assert original["status"] == "succeeded" and original["dispatch"] == "not_dispatched"
        assert original["inputs"] == {
            "input": {"value": tagged(RECORDS), "sources": input_sources},
            "keys": {"value": tagged(["n", "id"]), "sources": key_sources}}
        assert original["definition"] == definitions["pick"]
        assert original["outputs"] == {"value": expected} and saved == expected
        assert execution_count(runtime) == 1
        for name, definition in definitions.items():
            record = runtime.inspect(definition["ref"])
            assert record["revision"] == definition["revision"]
            source = records["library" if name in ("decode", "encode") else name][0]
            assert record["body"]["implementation"]["code"]["source"] == source["source"]
            assert record["body"]["implementation"]["code"]["sha256"] == source["sha256"]
        preimage = immutable_preimage(runtime)
        set_text(runtime, refs["keys"], '["extra","id"]')
        set_text(runtime, refs["text"], '[{"id":"c","extra":true},{"id":"c","extra":null}]')
        before = database_image(runtime)
        fresh = runtime.evaluate({"node": refs["pick"], "port": "value"})
        assert fresh["value"] == tagged([{"extra": True, "id": "c"}, {"extra": None, "id": "c"}])
        assert fresh["sources"][0] == state_source(runtime, refs["text"])
        assert fresh["sources"][3] == state_source(runtime, refs["keys"])
        assert fresh["sources"][0] != input_sources[0]
        assert database_image(runtime) == before and execution_count(runtime) == 1
        second = command(runtime, "execution.submit", args, "fresh-report")
        assert runtime.read(output_request(second)) == fresh
        assert execution_count(runtime) == 2
        assert runtime.read(output_request(receipt)) == saved
        preserve_preimage(runtime, preimage)
        assert sink_path.read_bytes() == b"sentinel\n"
    with open_workspace(workspace) as runtime:
        calls = []
        original_leaf, original_read = runtime._leaf, runtime.sources.read
        def counted_leaf(*args, **kwargs):
            calls.append("leaf")
            return original_leaf(*args, **kwargs)
        def counted_read(*args, **kwargs):
            calls.append("source")
            return original_read(*args, **kwargs)
        monkeypatch.setattr(runtime, "_leaf", counted_leaf)
        monkeypatch.setattr(runtime.sources, "read", counted_read)
        before = database_image(runtime)
        for _ in range(2):
            assert runtime.read(output_request(receipt)) == saved
            assert runtime.read(output_request(second)) == fresh
            assert command(runtime, "execution.submit", args, "original-report") == receipt
        assert calls == [] and database_image(runtime) == before
        assert runtime.inspect(receipt["refs"]["execution"])["body"] == original
        assert execution_count(runtime) == 2
        assert runtime.evaluate({"node": refs["project"], "port": "value"})["value"] == tagged(["c", "c"])
        assert "leaf" in calls and execution_count(runtime) == 2
        assert sink_path.read_bytes() == b"sentinel\n"
        command(runtime, "execution.submit", submit_args(runtime, refs["sink"]), "explicit-sink")
        assert sink_path.read_bytes() == b'sentinel\n[{"extra":true,"id":"c"},{"extra":null,"id":"c"}]'
        assert execution_count(runtime) == 3


@pytest.mark.parametrize("records,keys,code", [
    ([{"n": 2}, {}], ["n"], "invalid_selection"),
    (RECORDS, ["id", "id"], "invalid_selection"),
    ([{}, None], [], "invalid_command"),
    ([{"unused": "x" * 65536}], [], "size_limit"),
])
def test_leaf_failure_correction_retains_old_failure_across_reopen(host, records, keys, code):
    runtime, root, captured = host
    definition = put(runtime, json_record_pick.record_pick_definition(captured))
    node = edit(runtime, root, [add("pick", definition)])["pick"]
    inputs = {"input": tagged(records), "keys": tagged(keys)}
    receipt = command(runtime, "execution.submit", submit_args(runtime, node, inputs), "failed-report")
    failed = runtime.inspect(receipt["refs"]["execution"])["body"]
    assert failed["status"] == "failed" and failed["outputs"] is None
    assert failed["error"] == {"code": code, "message": MESSAGE, "refs": [], "evidence": []}
    assert failed["inputs"] == {name: {"value": data, "sources": []} for name, data in inputs.items()}
    assert runtime.read(output_request(receipt))["error"]["code"] == "execution_unsuccessful"
    recovered = command(runtime, "execution.submit", submit_args(runtime, node,
        {"input": tagged(RECORDS), "keys": tagged(["n", "id"])}), "corrected-report")
    assert runtime.read(output_request(recovered))["value"] == tagged(SELECTED)
    workspace = runtime.workspace.path
    runtime.close()
    with open_workspace(workspace) as reopened:
        assert reopened.inspect(receipt["refs"]["execution"])["body"] == failed
        assert reopened.read(output_request(recovered))["value"] == tagged(SELECTED)
        assert execution_count(reopened) == 2


def test_editable_later_row_correction_keeps_failed_evidence(tmp_path):
    workspace = tmp_path / "workspace"
    with open_workspace(workspace) as runtime:
        root = command(runtime, "composition.create", {"name": "Correct report"})["refs"]["composition"]
        refs, _, _ = build_workflow(runtime, root)
        set_text(runtime, refs["text"], '[{"id":"b","n":2},{"id":"a"}]')
        args = submit_args(runtime, refs["pick"])
        failed_receipt = command(runtime, "execution.submit", args, "missing-later-field")
        failed = runtime.inspect(failed_receipt["refs"]["execution"])["body"]
        assert failed["status"] == "failed" and failed["outputs"] is None
        assert failed["error"]["code"] == "invalid_selection"
        assert failed["inputs"]["input"]["value"] == tagged([{"id": "b", "n": 2}, {"id": "a"}])
        set_text(runtime, refs["text"], DOCUMENT)
        corrected = command(runtime, "execution.submit", args, "corrected-later-field")
        assert runtime.read(output_request(corrected))["value"] == tagged(SELECTED)
    with open_workspace(workspace) as runtime:
        assert runtime.inspect(failed_receipt["refs"]["execution"])["body"] == failed
        assert command(runtime, "execution.submit", args, "missing-later-field") == failed_receipt
        assert execution_count(runtime) == 2


@pytest.mark.parametrize("inputs,code", [
    ({}, "missing_port"), ({"input": tagged([])}, "missing_port"),
    ({"keys": tagged([])}, "missing_port"),
    ({"input": {"kind": "text", "value": "[]"}, "keys": tagged([])}, "invalid_command"),
    ({"input": tagged([]), "keys": {"kind": "text", "value": "[]"}}, "invalid_command"),
])
def test_required_inputs_and_exact_tags_reject_before_admission(host, inputs, code):
    runtime, root, captured = host
    definition = put(runtime, json_record_pick.record_pick_definition(captured))
    node = edit(runtime, root, [add("pick", definition)])["pick"]
    preimage = immutable_preimage(runtime)
    receipt = runtime.invoke({"id": "refused", "op": "execution.submit",
        "args": submit_args(runtime, node, inputs)})
    assert receipt["disposition"] == "rejected" and receipt["error"]["code"] == code
    assert receipt["refs"] == {} and execution_count(runtime) == 0
    preserve_preimage(runtime, preimage)
