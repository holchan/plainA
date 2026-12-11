"""Literal window oracles and real installed-source workspace retention."""

from contextlib import closing
import hashlib
import importlib
import math
from pathlib import Path
import sqlite3
import uuid

import pytest

from plaina.api import ApiError
from plaina.definitions import text_definition
import plaina.json_windows as windows
import plaina.json_flatten as flatten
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


@pytest.mark.parametrize("values,size,step,expected", [
    ([0, 1, 2, 3, 4], 3, 2, [[0, 1, 2], [2, 3, 4]]),
    ([0, 1, 2, 3, 4], 3, 1, [[0, 1, 2], [1, 2, 3], [2, 3, 4]]),
    ([0, 1, 2, 3, 4], 2, 2, [[0, 1], [2, 3]]),  # omit tail [4]
    ([0, 1, 2, 3, 4, 5], 2, 4, [[0, 1], [4, 5]]),  # intentional gap
    ([], 1, 1, []), ([0], 2, 1, []),
    ([None, False, 0], 1, 1024, [[None]]),
    ([None] * 1024, 1024, 1024, [[None] * 1024]),
])
def test_complete_windows_and_explicitly_omitted_tails(values, size, step, expected):
    assert windows.window_batches(values, size, step) == expected


def test_overlapping_nested_members_are_independent_of_source_and_each_other():
    member = {"caf\u00e9\U0001f680": [None, False, 0, 0.0, -0.0, [], {}],
              "$ref": {"object": "absent", "path": "not/fetched"}}
    values = ["first", member, member, ["last"]]
    result = windows.window_batches(values, 2, 1)
    assert result == [["first", member], [member, member], [member, ["last"]]]
    literals = result[0][1]["caf\u00e9\U0001f680"]
    assert literals[0] is None and literals[1] is False
    assert type(literals[2]) is int and type(literals[3]) is float
    assert math.copysign(1, literals[3]) == 1 and math.copysign(1, literals[4]) == -1
    result[0][1]["caf\u00e9\U0001f680"].append("changed output")
    assert result[1][0] == member and result[1][1] == member
    assert values == ["first", member, member, ["last"]]
    member["$ref"]["object"] = "changed input"
    assert result[2][0]["$ref"]["object"] == "absent"


@pytest.mark.parametrize("size,step,code", [
    (0, 1, "invalid_command"), (1, -1, "invalid_command"),
    (True, 1, "invalid_command"), (1, False, "invalid_command"),
    (1.0, 1, "invalid_command"), (1, "1", "invalid_command"),
    (None, 1, "invalid_command"), (1, IntSubclass(1), "invalid_command"),
    (IntSubclass(1), 1, "invalid_command"),
    (1025, 1, "size_limit"), (1, 1025, "size_limit"),
])
def test_invalid_parameters_are_checked_even_for_empty_input(size, step, code):
    with pytest.raises(ApiError) as caught:
        windows.window_batches([], size, step)
    assert caught.value.error == {"code": code, "message": "JSON windows request rejected",
                                  "refs": [], "evidence": []}


@pytest.mark.parametrize("values,code", [
    (None, "invalid_command"), ({}, "invalid_command"), ((1,), "invalid_command"),
    (ListSubclass([1]), "invalid_command"), ([0] * 1025, "size_limit"),
])
def test_array_shape_and_member_bound(values, code):
    with pytest.raises(ApiError) as caught:
        windows.window_batches(values, 1, 1)
    assert caught.value.error["code"] == code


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
], ids=["object", "tuple", "key", "string-subclass", "dict-subclass", "list-subclass",
        "int-subclass", "nan", "infinity", "negative-infinity", "surrogate-value",
        "surrogate-key", "bytes", "number"])
def test_invalid_later_data_is_rejected_even_in_an_omitted_tail(later, code):
    values = ["first", later]
    for size, step in ((1, 3), (3, 1)):
        with pytest.raises(ApiError) as caught:
            windows.window_batches(values, size, step)
        assert caught.value.error["code"] == code
        assert "private-payload" not in str(caught.value.error)
        assert values[0] == "first" and values[1] is later


def test_cycles_and_expansion_fail_atomically_at_exact_boundary():
    cycle = []
    cycle.append(cycle)
    previous = windows.window_batches(["kept"], 1, 1)
    with pytest.raises(ApiError) as caught:
        windows.window_batches(["first", cycle], 3, 1)
    assert caught.value.error["code"] == "invalid_command" and cycle[0] is cycle
    exact = windows.window_batches([None] * 519, 8, 1)
    assert exact == [[None] * 8] * 512  # exactly 4096 emitted member occurrences
    values = [None] * 257
    with pytest.raises(ApiError) as caught:
        windows.window_batches(values, 17, 1)  # 241 * 17 = 4097
    assert caught.value.error["code"] == "size_limit"
    assert values == [None] * 257 and previous == [["kept"]]


def test_complete_combined_request_and_tagged_result_serialization_limits():
    limits = Limits(max_bytes=65536, max_depth=16, max_values=16384)
    # Source fits alone; the combined request does not, even without a window.
    payload = "x" * 65530
    encode_json([payload], limits=limits)
    with pytest.raises(ApiError) as caught:
        windows.window_batches([payload], 2, 1)
    assert caught.value.error["code"] == "size_limit"
    # Output expansion fits the member cap but reaches the tagged byte boundary.
    base = len(encode_json({"kind": "json", "value": [["", ""], ["", ""]]}))
    first, middle = "x" * (65536 - base - 64000), "y" * 32000
    result = windows.window_batches([first, middle, ""], 2, 1)
    assert len(encode_json({"kind": "json", "value": result}, limits=limits)) == 65536
    with pytest.raises(ApiError) as caught:
        windows.window_batches([first + "x", middle, ""], 2, 1)
    assert caught.value.error["code"] == "size_limit"
    # Tagged result reaches exactly 16384 value occurrences before one more.
    middle = [0] * 8186
    result = windows.window_batches([[0], middle, None], 2, 1)
    assert result == [[[0], middle], [middle, None]]
    encode_json({"kind": "json", "value": result}, limits=limits)
    with pytest.raises(ApiError) as caught:
        windows.window_batches([[0, 0], middle, None], 2, 1)
    assert caught.value.error["code"] == "size_limit"
    # Request has seven structural/key/scalar occurrences before source members.
    rows = [[0] * 14 for _ in range(1023)]
    rows[0].extend([0] * 1032)
    assert windows.window_batches(rows, 1024, 1) == []  # exactly 16384 values
    rows[0].append(0)
    with pytest.raises(ApiError) as caught:
        windows.window_batches(rows, 1024, 1)
    assert caught.value.error["code"] == "size_limit"
    nested = 0
    for _ in range(12):
        nested = [nested]
    assert windows.window_batches([nested], 1, 1) == [[nested]]
    # Fits the combined request, but the extra window container exceeds depth 16.
    with pytest.raises(ApiError) as caught:
        windows.window_batches([[[nested]]], 1, 1)
    assert caught.value.error["code"] == "size_limit"


def tagged(value):
    return {"kind": "json", "value": value}


def test_leaf_abi_rejects_malformed_tags_and_detaches_valid_output():
    inputs = {key: {"value": tagged(value), "sources": []}
              for key, value in (("input", [0, 1, 2]), ("size", 2), ("step", 1))}
    assert windows.execute_windows(None, inputs) == {"value": tagged([[0, 1], [1, 2]])}
    for malformed in ({}, {**inputs, "size": None},
                      {**inputs, "step": {"value": {"kind": "text", "value": "private-payload"}}}):
        with pytest.raises(ApiError) as caught:
            windows.execute_windows(None, malformed)
        assert caught.value.error["code"] == "invalid_command"
        assert caught.value.error["message"] == "JSON windows request rejected"


def command(runtime, operation, args, identity=None):
    receipt = runtime.invoke({"id": identity or uuid.uuid4().hex, "op": operation, "args": args})
    assert receipt["error"] is None, receipt
    return receipt


def code(runtime, module):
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


def submission(runtime, node, inputs=None):
    return {"target": {"node": node, "port": "run"},
            "expected_definition": runtime.inspect(node)["body"]["definition"]["revision"],
            "inputs": inputs or {}, "parent": None}


def output(receipt):
    return {"kind": "execution_output", "execution": receipt["refs"]["execution"], "port": "value"}


def preview(runtime, node):
    return runtime.evaluate({"node": node, "port": "value"})


def snapshot(runtime):
    with closing(sqlite3.connect(runtime.workspace.database)) as database:
        return tuple(database.iterdump())


def execution_ids(runtime):
    with closing(sqlite3.connect(runtime.workspace.database)) as database:
        records = database.execute("SELECT id FROM objects WHERE kind='execution' ORDER BY id").fetchall()
        assert records == database.execute("SELECT id FROM executions ORDER BY id").fetchall()
        assert database.execute("SELECT * FROM slots").fetchall() == []
        return {row[0] for row in records}


@pytest.fixture
def graph(tmp_path):
    candidate = Path(__file__).resolve().parents[1] / "src/plaina/json_windows.py"
    assert Path(windows.__file__).read_bytes() == candidate.read_bytes()
    assert Path(windows.__file__).resolve() != candidate.resolve()
    with open_workspace(tmp_path / "workspace") as runtime:
        assert isinstance(runtime.sources, FileStore)
        root = command(runtime, "composition.create", {"name": "Overlapping windows"})["refs"]["composition"]
        yield runtime, root, code(runtime, windows)


def test_declaration_is_detached_and_construction_is_inert(graph, monkeypatch):
    runtime, _, captured = graph
    before = snapshot(runtime)
    original = {**captured, "source": dict(captured["source"])}

    def unexpected(*args, **kwargs):
        pytest.fail("Declaration construction accessed runtime or source storage")

    with monkeypatch.context() as guard:
        for name in ("read", "evaluate", "invoke"):
            guard.setattr(runtime, name, unexpected)
        for name in ("read", "retain", "inspect"):
            guard.setattr(runtime.sources, name, unexpected)
        body = windows.windows_definition(captured)
    generic = library.node_definition(captured, "select")["ports"][0]["type"]
    assert body == {
        "ports": [{"id": key, "direction": direction, "type": schema,
                   "cardinality": "one", "mode": mode}
                  for key, direction, schema, mode in (
                      ("input", "in", generic, "value"), ("size", "in", generic, "value"),
                      ("step", "in", generic, "value"),
                      ("run", "in", {"type": "null"}, "action"),
                      ("value", "out", generic, "value"))],
        "defaults": {}, "state": {"schema": {"type": "object", "additionalProperties": False}, "initial": {}},
        "execution": {"behavior": "pure", "effects": []},
        "implementation": {"kind": "python", "code": {**original, "entrypoint": "execute_windows"}}}
    body["ports"][0]["type"]["properties"]["kind"]["const"] = "changed"
    body["implementation"]["code"]["source"]["object"] = "changed"
    assert captured == original
    assert windows.windows_definition(captured)["ports"][0]["type"] == generic
    assert snapshot(runtime) == before


@pytest.mark.parametrize("inputs,error", [
    ({}, "missing_port"),
    ({"input": tagged([]), "size": tagged(1)}, "missing_port"),
    ({"input": {"kind": "text", "value": "private-payload"},
      "size": tagged(1), "step": tagged(1)}, "invalid_command"),
])
def test_pre_admission_refusal_creates_no_occurrence(graph, inputs, error):
    runtime, root, captured = graph
    node = edit(runtime, root, [add("windows", put(runtime, windows.windows_definition(captured)))])["windows"]
    before = snapshot(runtime)
    receipt = runtime.invoke({"id": "refused", "op": "execution.submit",
                              "args": submission(runtime, node, inputs)})
    assert receipt["disposition"] == "rejected" and receipt["refs"] == {}
    assert receipt["error"]["code"] == error and "private-payload" not in str(receipt)
    added = set(snapshot(runtime)) - set(before)
    assert set(before) <= set(snapshot(runtime)) and len(added) == 2
    assert {line.split(' VALUES')[0] for line in added} == {
        'INSERT INTO "commands"', 'INSERT INTO "receipts"'}
    assert execution_ids(runtime) == set()


def test_editable_decoded_parameters_pipeline_and_retained_recovery(graph, monkeypatch):
    runtime, root, captured = graph
    definitions = {op: put(runtime, library.node_definition(code(runtime, library), op))
                   for op in ("decode_json", "encode_json")}
    definitions["text"] = put(runtime, text_definition(code(runtime, importlib.import_module("plaina.text"))))
    definitions["windows"] = put(runtime, windows.windows_definition(captured))
    definitions["flatten"] = put(runtime, flatten.flatten_definition(code(runtime, flatten)))
    refs = edit(runtime, root, [
        add("text", definitions["text"], state={"text": '[0,1,2,3,4]'}),
        add("decode", definitions["decode_json"]),
        add("size_text", definitions["text"], state={"text": '3'}),
        add("size_decode", definitions["decode_json"]),
        add("step_text", definitions["text"], state={"text": '1'}),
        add("step_decode", definitions["decode_json"]),
        add("windows", definitions["windows"]), add("flatten", definitions["flatten"]),
        add("encode", definitions["encode_json"])])
    assert execution_ids(runtime) == set()
    edit(runtime, root, [connect("text", "decode"), connect("decode", "windows"),
        connect("size_text", "size_decode"), connect("size_decode", "windows", "size"),
        connect("step_text", "step_decode"), connect("step_decode", "windows", "step"),
        connect("windows", "flatten"), connect("flatten", "encode")])
    state = runtime.inspect(refs["step_text"])["body"]["state_revision"]
    command(runtime, "state.compare_set", {"instance": refs["step_text"],
        "expected_revision": state, "value": {"text": '2'}})
    before = snapshot(runtime)
    assert preview(runtime, refs["windows"])["value"] == tagged([[0, 1, 2], [2, 3, 4]])
    assert preview(runtime, refs["encode"])["value"] == {"kind": "text", "value": '[0,1,2,2,3,4]'}
    assert snapshot(runtime) == before and execution_ids(runtime) == set()
    provenance = {}
    for port, producer in (("input", "text"), ("size", "size_text"), ("step", "step_text")):
        provenance[port] = [
            {"kind": "state", "ref": refs[producer],
             "revision": runtime.inspect(refs[producer])["body"]["state_revision"]},
            {"kind": "definition", **definitions["text"]},
            {"kind": "definition", **definitions["decode_json"]}]
    args = submission(runtime, refs["windows"])
    receipt = command(runtime, "execution.submit", args, "original-windows")
    saved = runtime.read(output(receipt))
    execution = runtime.inspect(receipt["refs"]["execution"])["body"]
    assert execution["status"] == "succeeded" and execution["definition"] == definitions["windows"]
    assert execution["inputs"] == {
        port: {"value": tagged(value), "sources": provenance[port]}
        for port, value in (("input", [0, 1, 2, 3, 4]), ("size", 3), ("step", 2))}
    assert saved == {"value": tagged([[0, 1, 2], [2, 3, 4]]),
        "sources": [*provenance["input"], provenance["size"][0], provenance["step"][0],
                    {"kind": "definition", **definitions["windows"]}]}
    assert execution_ids(runtime) == {receipt["refs"]["execution"]["object"]}
    retained_code = []
    for definition in definitions.values():
        declared = runtime.inspect(definition["ref"])["body"]["implementation"]["code"]
        observation = runtime.read({"kind": "capture", "capture": declared["source"]})
        raw = observation["value"]["value"].encode()
        assert hashlib.sha256(raw).hexdigest() == declared["sha256"]
        retained_code.append((declared, observation))
    assert runtime.read({"kind": "capture", "capture": captured["source"]})["value"]["value"].encode() == Path(windows.__file__).read_bytes()

    def change_text(key, text):
        state = runtime.inspect(refs[key])["body"]["state_revision"]
        command(runtime, "state.compare_set", {"instance": refs[key],
            "expected_revision": state, "value": {"text": text}})

    change_text("text", '[5,6,7,8,9]')
    revised = command(runtime, "execution.submit", args, "revised-windows")
    assert runtime.read(output(revised))["value"] == tagged([[5, 6, 7], [7, 8, 9]])
    # Well-tagged semantic failure is admitted, has no output, and stays retained.
    change_text("size_text", '0')
    failed = command(runtime, "execution.submit", args, "failed-windows")
    failure = runtime.inspect(failed["refs"]["execution"])["body"]
    assert failure["status"] == "failed" and failure["outputs"] is None
    assert failure["inputs"]["size"]["value"] == tagged(0)
    assert failure["error"]["code"] == "invalid_command"
    assert failure["error"]["message"] == "JSON windows request rejected"
    assert runtime.read(output(failed))["error"]["code"] == "execution_unsuccessful"
    change_text("size_text", '2')
    recovered = command(runtime, "execution.submit", args, "recovered-windows")
    assert runtime.read(output(recovered))["value"] == tagged([[5, 6], [7, 8]])
    path, before = runtime.workspace.path, snapshot(runtime)
    runtime.close()
    with open_workspace(path) as reopened:
        assert snapshot(reopened) == before

        def unexpected(*args, **kwargs):
            pytest.fail("Retained read/replay performed source access or evaluation")

        with monkeypatch.context() as guard:
            guard.setattr(reopened, "evaluate", unexpected)
            guard.setattr(reopened, "_leaf", unexpected)
            guard.setattr(reopened.sources, "read", unexpected)
            guard.setattr(reopened.sources, "retain", unexpected)
            assert reopened.read(output(receipt)) == saved
            for identity, original in (("original-windows", receipt), ("revised-windows", revised),
                                       ("failed-windows", failed), ("recovered-windows", recovered)):
                assert command(reopened, "execution.submit", args, identity) == original
        assert reopened.inspect(receipt["refs"]["execution"])["body"] == execution
        assert reopened.inspect(failed["refs"]["execution"])["body"] == failure
        assert reopened.read(output(revised))["value"] == tagged([[5, 6, 7], [7, 8, 9]])
        assert reopened.read(output(recovered))["value"] == tagged([[5, 6], [7, 8]])
        for declared, observation in retained_code:
            assert reopened.read({"kind": "capture", "capture": declared["source"]}) == observation
        assert snapshot(reopened) == before
        assert execution_ids(reopened) == {item["refs"]["execution"]["object"]
            for item in (receipt, revised, failed, recovered)}
