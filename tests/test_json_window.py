"""Literal window oracles and installed-source composition across real persistence."""

from contextlib import closing
import hashlib
import importlib
import json
import math
from pathlib import Path
import sqlite3
import uuid

import pytest

from plaina.api import ApiError
from plaina.definitions import text_definition
import plaina.json_window as window
import plaina.node_library as library
from plaina.runtime import open_workspace
from plaina.serialization import Limits, encode_json
from plaina.sources import FileStore


class ListSubclass(list):
    pass


class IntSubclass(int):
    pass


class StringSubclass(str):
    pass


class DictSubclass(dict):
    pass


@pytest.mark.parametrize("start,count,expected", [
    (1, 3, [{"name": "Ada"}, None, False]),
    (4, 8, [{"name": "Lin"}]), (5, 1, []), (0, 0, []),
    (0, 1024, ["zero", {"name": "Ada"}, None, False, {"name": "Lin"}]),
    ((1 << 256) - 1, 1024, []),
])
def test_literal_windows(start, count, expected):
    assert window.window_values(
        ["zero", {"name": "Ada"}, None, False, {"name": "Lin"}],
        start=start, count=count) == expected


def test_detached_values_preserve_types_signs_duplicates_and_opaque_references():
    metadata = {"caf\u00e9\U0001f680": [None, False, 0, 0.0, -0.0, [], {}],
                "$ref": {"object": "absent", "path": "not/fetched"}}
    values = ["before", metadata, metadata, ["nested"], "after"]
    result = window.window_values(values, start=1, count=3)
    assert result == [metadata, metadata, ["nested"]]
    literals = result[0]["caf\u00e9\U0001f680"]
    assert literals[0] is None and literals[1] is False
    assert type(literals[2]) is int and literals[2] == 0
    assert type(literals[3]) is float and math.copysign(1, literals[3]) == 1
    assert type(literals[4]) is float and math.copysign(1, literals[4]) == -1
    assert result[0] is not result[1] and result[0] is not metadata
    result[0]["caf\u00e9\U0001f680"].append("changed")
    assert result[1] == metadata
    assert values == ["before", metadata, metadata, ["nested"], "after"]
    metadata["$ref"]["object"] = "changed input"
    assert result[1]["$ref"]["object"] == "absent"


@pytest.mark.parametrize("values,start,count,code", [
    (None, 0, 0, "invalid_command"), ({}, 0, 1, "invalid_command"),
    ((1,), 0, 1, "invalid_command"), (ListSubclass([1]), 0, 1, "invalid_command"),
    *[([1], value, 0, "invalid_command") for value in
      (-1, True, 1.0, "1", None, IntSubclass(1))],
    *[([1], 100, value, "invalid_command") for value in
      (-1, False, 1.0, "1", None, IntSubclass(1))],
    ([1], 1 << 256, 0, "size_limit"), ([1], 0, 1025, "size_limit"),
    ([0] * 1025, 10000, 0, "size_limit"),
])
def test_invalid_requests_are_payload_free(values, start, count, code):
    with pytest.raises(ApiError) as caught:
        window.window_values(values, start=start, count=count)
    assert caught.value.error == {"code": code, "message": "JSON window request rejected",
                                  "refs": [], "evidence": []}


@pytest.mark.parametrize("later,code", [
    ({"private-payload": object()}, "invalid_command"),
    ({"private-payload": (1,)}, "invalid_command"),
    ({1: "private-payload"}, "invalid_command"),
    (StringSubclass("private-payload"), "invalid_command"),
    (DictSubclass(a=1), "invalid_command"), (ListSubclass([1]), "invalid_command"),
    (IntSubclass(1), "invalid_command"),
    (float("nan"), "invalid_command"), (float("inf"), "invalid_command"),
    (-float("inf"), "invalid_command"),
    ({"private-payload": "\ud800"}, "invalid_utf8"),
    ({"\udfff": "private-payload"}, "invalid_utf8"),
    ("private-payload" * 6000, "size_limit"), (10 ** 5000, "size_limit"),
    (10 ** 100000, "size_limit"),
], ids=["object", "tuple", "key", "string-subclass", "dict-subclass", "list-subclass",
        "int-subclass", "nan", "infinity", "negative-infinity", "surrogate-value",
        "surrogate-key", "bytes", "number-conversion", "number-bytes"])
@pytest.mark.parametrize("start,count", [(0, 1), (0, 0), ((1 << 256) - 1, 1)])
def test_complete_unselected_tail_is_validated(later, code, start, count):
    previous = window.window_values([{"kept": [None, False]}], start=0, count=1)
    values = ["first", later]
    with pytest.raises(ApiError) as caught:
        window.window_values(values, start=start, count=count)
    assert caught.value.error["code"] == code
    assert "private-payload" not in str(caught.value.error)
    assert values[0] == "first" and values[1] is later
    assert previous == [{"kept": [None, False]}]


def test_cycles_fail_without_modifying_input_or_previous_result():
    cycle = []
    cycle.append(cycle)
    previous = window.window_values(["kept"], start=0, count=1)
    for start, count in ((0, 1), (0, 0), (999, 1)):
        with pytest.raises(ApiError) as caught:
            window.window_values(["first", cycle], start=start, count=count)
        assert caught.value.error["code"] == "invalid_command"
        assert cycle[0] is cycle and len(cycle) == 1
    assert previous == ["kept"]


def test_inclusive_array_and_combined_serialization_budgets():
    assert window.window_values([], start=0, count=1024) == []
    assert window.window_values([None] * 1024, start=0, count=1024) == [None] * 1024
    assert window.window_values([None] * 1024, start=1023, count=2) == [None]
    # Request root + three keys + array + two selectors = seven occurrences.
    rows = [[0] * 14 for _ in range(1024)]
    rows[0].extend([0] * 1017)
    assert window.window_values(rows, start=0, count=0) == []  # exactly 16384
    rows[0].append(0)
    with pytest.raises(ApiError) as caught:
        window.window_values(rows, start=0, count=0)
    assert caught.value.error["code"] == "size_limit"
    nested = 0
    for _ in range(14):
        nested = [nested]
    assert window.window_values([nested], start=0, count=1) == [nested]
    with pytest.raises(ApiError) as caught:
        window.window_values([[nested]], start=100, count=0)
    assert caught.value.error["code"] == "size_limit"
    overhead = len(b'{"values":[""],"start":0,"count":1}')
    payload = "x" * (65536 - overhead)
    assert window.window_values([payload], start=0, count=1) == [payload]
    with pytest.raises(ApiError) as caught:
        window.window_values([payload + "x"], start=0, count=1)
    assert caught.value.error["code"] == "size_limit"
    # The array itself fits; the combined request must still fail, even empty.
    payload = "x" * 65530
    encode_json([payload], limits=Limits(max_bytes=65536, max_depth=16, max_values=16384))
    with pytest.raises(ApiError) as caught:
        window.window_values([payload], start=999, count=0)
    assert caught.value.error["code"] == "size_limit"


def command(runtime, operation, args, identity=None):
    result = runtime.invoke({"id": identity or uuid.uuid4().hex, "op": operation, "args": args})
    assert result["error"] is None, result
    return result


def code(runtime, module=None, data=None):
    if data is None:
        data = Path(module.__file__).read_bytes()
    artifact = runtime.describe()["artifact_sha256"]
    assert artifact is not None, "Run against an isolated installed candidate wheel"
    return {"source": runtime.sources.retain(data), "sha256": hashlib.sha256(data).hexdigest(),
            "artifact_sha256": artifact, "entrypoint": "unused"}


def put(runtime, body):
    ref = command(runtime, "definition.put", {"body": body})["refs"]["definition"]
    return {"ref": ref, "revision": runtime.inspect(ref)["revision"]}


def edit(runtime, root, edits):
    return command(runtime, "graph.edit", {"composition": root,
        "expected_revision": runtime.inspect(root)["body"]["graph_revision"], "edits": edits})["refs"]


def add(key, definition, settings=None, state=None):
    child = {"key": key, "definition": definition, "settings": settings or {}}
    if state is not None:
        child["initial_state"] = state
    return {"kind": "add", "child": child}


def connect(source, target, port="input"):
    return {"kind": "connect", "binding": {
        "source": {"child": source, "port": "value"},
        "target": {"child": target, "port": port}, "order": 0, "read": "current"}}


def tagged(value):
    return {"kind": "json", "value": value}


def settings(value, start=0, count=1024):
    return {"input": tagged(value), "start": tagged(start), "count": tagged(count)}


def submission(runtime, node, inputs=None):
    return {"target": {"node": node, "port": "run"},
            "expected_definition": runtime.inspect(node)["body"]["definition"]["revision"],
            "inputs": inputs or {}, "parent": None}


def output(receipt):
    return {"kind": "execution_output", "execution": receipt["refs"]["execution"], "port": "value"}


def preview(runtime, node):
    return runtime.evaluate({"node": node, "port": "value"})


def snapshot(runtime):
    # Independent complete SQLite logical snapshot, including code, cells, receipts,
    # revisions, events and runtime bookkeeping, rather than a self-reported count.
    with closing(sqlite3.connect(runtime.workspace.database)) as database:
        return tuple(database.iterdump())


def execution_ids(runtime):
    with closing(sqlite3.connect(runtime.workspace.database)) as database:
        records = database.execute("SELECT id FROM objects WHERE kind='execution' ORDER BY id").fetchall()
        assert records == database.execute("SELECT id FROM executions ORDER BY id").fetchall()
        assert database.execute("SELECT * FROM slots").fetchall() == []
        return {row[0] for row in records}


def assert_only_rejection_receipt_added(runtime, before, receipt, identity):
    after = snapshot(runtime)
    assert set(before) - set(after) == set()
    added = set(after) - set(before)
    assert len(added) == 2
    assert {line.split(' VALUES')[0] for line in added} == {
        'INSERT INTO "commands"', 'INSERT INTO "receipts"'}
    with closing(sqlite3.connect(runtime.workspace.database)) as database:
        saved = database.execute("SELECT body FROM receipts WHERE id=?", (identity,)).fetchone()
        assert json.loads(saved[0]) == receipt
        fingerprint = database.execute("SELECT fingerprint FROM commands WHERE id=?", (identity,)).fetchone()
        assert fingerprint is not None
    assert receipt["disposition"] == "rejected" and receipt["refs"] == {}
    assert execution_ids(runtime) == set()


@pytest.fixture
def graph(tmp_path):
    candidate = Path(__file__).resolve().parents[1] / "src/plaina/json_window.py"
    assert Path(window.__file__).read_bytes() == candidate.read_bytes()
    assert Path(window.__file__).resolve() != candidate.resolve()
    with open_workspace(tmp_path / "workspace") as runtime:
        assert isinstance(runtime.sources, FileStore)
        root = command(runtime, "composition.create", {"name": "Array window"})["refs"]["composition"]
        yield runtime, root, code(runtime, window)


def test_declaration_is_detached_and_construction_is_inert(graph, monkeypatch):
    runtime, _, captured = graph
    before = snapshot(runtime)
    original = {**captured, "source": dict(captured["source"])}

    def unexpected(*args, **kwargs):
        pytest.fail("Declaration construction touched runtime or source storage")

    with monkeypatch.context() as guard:
        for name in ("read", "evaluate", "invoke"):
            guard.setattr(runtime, name, unexpected)
        for name in ("read", "retain", "inspect"):
            guard.setattr(runtime.sources, name, unexpected)
        body = window.window_definition(captured)
    generic = library.node_definition(captured, "select")["ports"][0]["type"]
    start_type = {**generic, "properties": {"kind": {"const": "json"},
                                            "value": {"type": "integer", "minimum": 0}}}
    count_type = {**generic, "properties": {"kind": {"const": "json"},
        "value": {"type": "integer", "minimum": 0, "maximum": 1024}}}
    assert body == {
        "ports": [{"id": key, "direction": direction, "type": schema,
                   "cardinality": "one", "mode": mode}
                  for key, direction, schema, mode in (
                      ("input", "in", generic, "value"), ("start", "in", start_type, "value"),
                      ("count", "in", count_type, "value"),
                      ("run", "in", {"type": "null"}, "action"),
                      ("value", "out", generic, "value"))],
        "defaults": {}, "state": {"schema": {"type": "object", "additionalProperties": False}, "initial": {}},
        "execution": {"behavior": "pure", "effects": []},
        "implementation": {"kind": "python", "code": {**original, "entrypoint": "execute_window"}}}
    assert captured == original
    body["ports"][0]["type"]["properties"]["kind"]["const"] = "changed"
    body["implementation"]["code"]["source"]["object"] = "changed"
    assert captured == original
    assert window.window_definition(captured)["ports"][0]["type"] == generic
    assert snapshot(runtime) == before


@pytest.mark.parametrize("changed,expected", [("sha256", "integrity_error"),
                                               ("artifact_sha256", "invalid_version")])
def test_real_source_and_artifact_validation(graph, changed, expected):
    runtime, _, captured = graph
    body = window.window_definition(captured)
    body["implementation"]["code"][changed] = "b" * 64
    before = snapshot(runtime)
    result = runtime.invoke({"id": "bad-code", "op": "definition.put", "args": {"body": body}})
    assert result["error"]["code"] == expected
    assert_only_rejection_receipt_added(runtime, before, result, "bad-code")


@pytest.mark.parametrize("value,start,count,expected", [
    ([], 0, 1024, []), ([None, False, 0], 0, 1024, [None, False, 0]),
    (["same", "same", "last"], 0, 2, ["same", "same"]),
    (["first", {"caf\u00e9": [[], {"$ref": "absent"}]}], 1, 9,
     [{"caf\u00e9": [[], {"$ref": "absent"}]}]),
    ([0], (1 << 256) - 1, 1024, []), ([0], 0, 0, []),
    ([None] * 1024, 0, 1024, [None] * 1024),
])
def test_installed_leaf_preview_and_explicit_retention(graph, value, start, count, expected):
    runtime, root, captured = graph
    definition = put(runtime, window.window_definition(captured))
    node = edit(runtime, root, [add("window", definition, settings(value, start, count))])["window"]
    before = snapshot(runtime)
    assert preview(runtime, node)["value"] == tagged(expected)
    assert preview(runtime, node)["value"] == tagged(expected)
    assert snapshot(runtime) == before
    assert execution_ids(runtime) == set()
    receipt = command(runtime, "execution.submit", submission(runtime, node))
    assert runtime.read(output(receipt))["value"] == tagged(expected)
    assert execution_ids(runtime) == {receipt["refs"]["execution"]["object"]}
    observation = runtime.read(output(receipt))
    observation["value"]["value"].append("changed")
    assert runtime.read(output(receipt))["value"] == tagged(expected)


@pytest.mark.parametrize("inputs,error", [
    ({}, "missing_port"),
    ({"input": tagged([]), "start": tagged(0)}, "missing_port"),
    ({"input": {"kind": "text", "value": "private-payload"}, "start": tagged(0), "count": tagged(1)}, "invalid_command"),
    ({"input": tagged([]), "start": tagged(True), "count": tagged(1)}, "invalid_command"),
    ({"input": tagged([]), "start": tagged(0), "count": tagged(1025)}, "invalid_command"),
])
def test_actual_pre_admission_failure_saves_only_rejection_receipt(graph, inputs, error):
    runtime, root, captured = graph
    node = edit(runtime, root, [add("window", put(runtime, window.window_definition(captured)))])["window"]
    before = snapshot(runtime)
    result = runtime.invoke({"id": "invalid-request", "op": "execution.submit",
                             "args": submission(runtime, node, inputs)})
    assert result["error"]["code"] == error and result["refs"] == {}
    assert "private-payload" not in str(result)
    assert_only_rejection_receipt_added(runtime, before, result, "invalid-request")


@pytest.mark.parametrize("bad,expected_code", [("private-payload", "invalid_command"),
    ([None] * 1025, "size_limit"), (["x" * 65536], "size_limit")])
def test_transformation_failure_retains_null_output_and_recovers_after_producer_edit(
        graph, bad, expected_code):
    runtime, root, captured = graph
    text = put(runtime, text_definition(code(runtime, importlib.import_module("plaina.text"))))
    decode = put(runtime, library.node_definition(code(runtime, library), "decode_json"))
    definition = put(runtime, window.window_definition(captured))
    document = encode_json(bad).decode()
    refs = edit(runtime, root, [add("text", text, state={"text": document}), add("decode", decode),
        add("window", definition, {"start": tagged(0), "count": tagged(0)}),
        connect("text", "decode"), connect("decode", "window")])
    before = snapshot(runtime)
    assert preview(runtime, refs["window"])["error"]["code"] == expected_code
    assert snapshot(runtime) == before
    args = submission(runtime, refs["window"])
    failed = command(runtime, "execution.submit", args, "failed-window")
    failure = runtime.inspect(failed["refs"]["execution"])["body"]
    assert failure["status"] == "failed" and failure["outputs"] is None
    assert failure["inputs"]["input"]["value"] == tagged(bad)
    assert failure["error"]["code"] == expected_code
    assert "private-payload" not in str(failure["error"])
    assert runtime.read(output(failed))["error"]["code"] == "execution_unsuccessful"
    state = runtime.inspect(refs["text"])["body"]["state_revision"]
    command(runtime, "state.compare_set", {"instance": refs["text"],
        "expected_revision": state, "value": {"text": '[{"name":"recovered"}]'}})
    recovered = command(runtime, "execution.submit", args, "recovered-window")
    assert runtime.read(output(recovered))["value"] == tagged([])
    assert runtime.inspect(failed["refs"]["execution"])["body"] == failure
    assert command(runtime, "execution.submit", args, "failed-window") == failed
    assert execution_ids(runtime) == {failed["refs"]["execution"]["object"],
                                      recovered["refs"]["execution"]["object"]}
    path = runtime.workspace.path
    runtime.close()
    with open_workspace(path) as reopened:
        assert reopened.inspect(failed["refs"]["execution"])["body"] == failure
        assert reopened.read(output(recovered))["value"] == tagged([])


def test_editable_pipeline_retains_original_consumption_after_close_reopen(graph, tmp_path, monkeypatch):
    runtime, root, captured = graph
    source_sentinel = tmp_path / "source-loaded"
    effect_sentinel = tmp_path / "effect-written"
    # A real captured explicit leaf: loading and invoking it have independent
    # filesystem sentinels. No patch replaces its source or effect implementation.
    sink_source = ("from pathlib import Path\n"
        f"Path({str(source_sentinel)!r}).write_bytes(b'loaded')\n"
        "def execute(context, inputs):\n"
        f"    with Path({str(effect_sentinel)!r}).open('ab') as stream:\n"
        "        stream.write(inputs['input']['value']['value'].encode('utf-8'))\n"
        "    return {'value': inputs['input']}\n").encode()
    sink_body = library.node_definition(code(runtime, data=sink_source), "encode_json")
    sink_body["implementation"]["code"]["entrypoint"] = "execute"
    sink_body["ports"][0]["type"] = sink_body["ports"][-1]["type"]
    sink_body["execution"] = {"behavior": "explicit", "effects": ["local_commit"]}
    definitions = {op: put(runtime, library.node_definition(code(runtime, library), op))
                   for op in ("decode_json", "select", "encode_json")}
    definitions["text"] = put(runtime, text_definition(code(runtime, importlib.import_module("plaina.text"))))
    definitions["window"] = put(runtime, window.window_definition(captured))
    definitions["sink"] = put(runtime, sink_body)
    assert execution_ids(runtime) == set()
    assert not source_sentinel.exists() and not effect_sentinel.exists()
    rows = [{"name": "Zero"}, {"name": "Ada"}, {"name": "Lin"}, {"name": "Last"}]
    document = '[{"name":"Zero"},{"name":"Ada"},{"name":"Lin"},{"name":"Last"}]'
    refs = edit(runtime, root, [
        add("text", definitions["text"], state={"text": document}),
        add("decode", definitions["decode_json"]),
        add("window", definitions["window"], {"start": tagged(0), "count": tagged(1)}),
        add("select", definitions["select"], {"path": tagged([0, "name"])}),
        add("encode", definitions["encode_json"]), add("sink", definitions["sink"])])
    assert execution_ids(runtime) == set()
    edit(runtime, root, [connect("text", "decode"), connect("decode", "window"),
        connect("window", "select"), connect("select", "encode"), connect("encode", "sink")])
    edit(runtime, root, [{"kind": "settings", "child": "window",
                          "settings": {"start": tagged(1), "count": tagged(2)}}])
    before = snapshot(runtime)
    state = runtime.inspect(refs["text"])["body"]["state_revision"]
    provenance = [{"kind": "state", "ref": refs["text"], "revision": state},
                  {"kind": "definition", **definitions["text"]},
                  {"kind": "definition", **definitions["decode_json"]}]
    for _ in range(3):
        assert preview(runtime, refs["decode"])["value"] == tagged(rows)
        assert preview(runtime, refs["window"])["value"] == tagged([{"name": "Ada"}, {"name": "Lin"}])
        assert preview(runtime, refs["select"])["value"] == tagged("Ada")
        assert preview(runtime, refs["encode"])["value"] == {"kind": "text", "value": '"Ada"'}
        assert preview(runtime, refs["sink"])["error"]["code"] == "activation_required"
    assert snapshot(runtime) == before and execution_ids(runtime) == set()
    assert not source_sentinel.exists() and not effect_sentinel.exists()
    args = submission(runtime, refs["window"])
    receipt = command(runtime, "execution.submit", args, "original-window")
    saved = runtime.read(output(receipt))
    execution = runtime.inspect(receipt["refs"]["execution"])["body"]
    assert execution["status"] == "succeeded"
    assert execution["inputs"] == {
        "input": {"value": tagged(rows), "sources": provenance},
        "start": {"value": tagged(1), "sources": []},
        "count": {"value": tagged(2), "sources": []}}
    assert saved == {"value": tagged([{"name": "Ada"}, {"name": "Lin"}]),
                     "sources": provenance + [{"kind": "definition", **definitions["window"]}]}
    assert execution_ids(runtime) == {receipt["refs"]["execution"]["object"]}
    saved_code = {}
    for definition in definitions.values():
        declared = runtime.inspect(definition["ref"])["body"]["implementation"]["code"]
        observation = runtime.read({"kind": "capture", "capture": declared["source"]})
        raw = observation["value"]["value"].encode()
        assert hashlib.sha256(raw).hexdigest() == declared["sha256"]
        saved_code[definition["ref"]["object"]] = (declared, observation)
    assert saved_code[definitions["window"]["ref"]["object"]][1]["value"]["value"].encode() == Path(window.__file__).read_bytes()
    command(runtime, "state.compare_set", {"instance": refs["text"], "expected_revision": state,
        "value": {"text": '[{"name":"New Zero"},{"name":"Grace"},{"name":"New Lin"}]'}})
    revised = command(runtime, "execution.submit", args, "revised-window")
    assert runtime.read(output(revised))["value"] == tagged([{"name": "Grace"}, {"name": "New Lin"}])
    assert runtime.read(output(receipt)) == saved
    assert runtime.inspect(receipt["refs"]["execution"])["body"] == execution
    assert not source_sentinel.exists() and not effect_sentinel.exists()
    path = runtime.workspace.path
    before = snapshot(runtime)
    runtime.close()
    with open_workspace(path) as reopened:
        assert snapshot(reopened) == before

        def unexpected(*args, **kwargs):
            pytest.fail("Saved read/replay performed source access or evaluation")

        with monkeypatch.context() as guard:
            guard.setattr(reopened, "evaluate", unexpected)
            guard.setattr(reopened, "_leaf", unexpected)
            guard.setattr(reopened.sources, "read", unexpected)
            guard.setattr(reopened.sources, "retain", unexpected)
            assert reopened.read(output(receipt)) == saved
            assert command(reopened, "execution.submit", args, "original-window") == receipt
            assert command(reopened, "execution.submit", args, "revised-window") == revised
        assert reopened.inspect(receipt["refs"]["execution"])["body"] == execution
        for declared, observation in saved_code.values():
            assert reopened.read({"kind": "capture", "capture": declared["source"]}) == observation
        assert snapshot(reopened) == before
        assert execution_ids(reopened) == {receipt["refs"]["execution"]["object"],
                                           revised["refs"]["execution"]["object"]}
        assert not source_sentinel.exists() and not effect_sentinel.exists()
        # Prove the sentinels observe a real boundary when deliberately activated.
        sink_args = submission(reopened, refs["sink"])
        sink = command(reopened, "execution.submit", sink_args, "explicit-effect")
        assert reopened.inspect(sink["refs"]["execution"])["body"]["status"] == "succeeded"
        assert source_sentinel.read_bytes() == b"loaded"
        assert effect_sentinel.read_bytes() == b'"Grace"'
        assert command(reopened, "execution.submit", sink_args, "explicit-effect") == sink
        assert effect_sentinel.read_bytes() == b'"Grace"'
