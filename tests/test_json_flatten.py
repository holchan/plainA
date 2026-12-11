"""Runtime persistence and independent value oracles for JSON flattening."""

from contextlib import closing
import hashlib
import math
from pathlib import Path
import sqlite3
import uuid

import pytest

from plaina import json_flatten, node_library
from plaina.api import ApiError
from plaina.definitions import text_definition
from plaina.runtime import open_workspace
from plaina.sources import FileStore


def tagged(value):
    return {"kind": "json", "value": value}


def command(runtime, operation, args, identity=None):
    receipt = runtime.invoke({"id": identity or uuid.uuid4().hex, "op": operation, "args": args})
    assert receipt["error"] is None, receipt
    return receipt


def captured_code(runtime, root, module, filename):
    data = Path(module.__file__).read_bytes()
    file = command(runtime, "file.create", {"owner": root, "relative_path": filename,
        "content": data.decode("utf-8"), "encoding": "utf-8", "immutable": True})["refs"]["file"]
    capture = command(runtime, "source.capture", {"file": file})["refs"]["capture"]
    return {"source": capture, "sha256": hashlib.sha256(data).hexdigest(),
            "artifact_sha256": runtime.describe()["artifact_sha256"] or "a" * 64,
            "entrypoint": "unused"}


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


def connect(source, target, port="input"):
    return {"kind": "connect", "binding": {
        "source": {"child": source, "port": "value"},
        "target": {"child": target, "port": port}, "order": 0, "read": "current"}}


def output_request(receipt):
    return {"kind": "execution_output", "execution": receipt["refs"]["execution"], "port": "value"}


def execution_count(runtime):
    with closing(sqlite3.connect(runtime.workspace.database)) as database:
        return database.execute("SELECT count(*) FROM executions").fetchone()[0]


def submit(runtime, node, definition, inputs=None, identity=None):
    receipt = runtime.invoke({"id": identity or uuid.uuid4().hex, "op": "execution.submit", "args": {
        "target": {"node": node, "port": "run"}, "expected_definition": definition["revision"],
        "inputs": inputs or {}, "parent": None}})
    return receipt


@pytest.mark.parametrize("values,expected", [
    ([], []),
    ([[]], []),
    ([["a", 0, 0.0, -0.0], [False, None], [[2], {"kind": "ref", "value": {
        "workspace": "literal", "object": "not-dereferenced"}}]],
     ["a", 0, 0.0, -0.0, False, None, [2], {"kind": "ref", "value": {
         "workspace": "literal", "object": "not-dereferenced"}}]),
])
def test_flatten_values_preserves_order_types_sign_and_nested_grandchildren(values, expected):
    result = json_flatten.flatten_values(values)
    assert result == expected
    if len(result) > 1:
        assert type(result[1]) is type(expected[1])
    if len(result) > 3:
        assert type(result[2]) is float and type(result[3]) is float
        assert math.copysign(1, result[3]) == -1
    if result and type(result[-2]) is list:
        assert result[-2] == [2]
        result[-2].append("changed")
        assert values[-1][0] == [2]


class ListSubclass(list):
    pass


@pytest.mark.parametrize("value", [
    None, (), [[], 1], [[], ListSubclass([2])], [[float("nan")]],
    [{"valid": 1}, [{"bad": float("inf")}]],
])
def test_flatten_rejects_non_arrays_and_invalid_later_members(value):
    with pytest.raises(ApiError):
        json_flatten.flatten_values(value)


def test_flatten_rejects_cycles_and_overflow_without_partial_results():
    cycle = []
    cycle.append(cycle)
    with pytest.raises(ApiError):
        json_flatten.flatten_values([[], cycle])
    with pytest.raises(ApiError) as failure:
        json_flatten.flatten_values([["x" * 600_000], ["y" * 600_000]])
    assert failure.value.error["code"] == "size_limit"


def test_definition_is_detached_pure_and_uses_run_json_abi(tmp_path):
    with open_workspace(tmp_path / "workspace") as runtime:
        root = command(runtime, "composition.create", {"name": "Declaration"})["refs"]["composition"]
        code = captured_code(runtime, root, json_flatten, "flatten.py")
        original = dict(code)
        definition = json_flatten.flatten_definition(code)
        assert [port["id"] for port in definition["ports"]] == ["input", "run", "value"]
        assert definition["ports"][-2] == {"id": "run", "direction": "in", "type": {"type": "null"},
                                           "cardinality": "one", "mode": "action"}
        assert definition["defaults"] == {}
        assert definition["state"] == {"schema": {"type": "object", "additionalProperties": False}, "initial": {}}
        assert definition["execution"] == {"behavior": "pure", "effects": []}
        assert definition["implementation"]["code"] == {**original, "entrypoint": "execute_flatten"}
        assert isinstance(runtime.sources, FileStore)
        assert execution_count(runtime) == 0
        definition["implementation"]["code"]["source"]["object"] = "mutated"
        assert code == original


def test_editable_workflow_retains_revisions_and_replays_without_evaluation(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    with open_workspace(workspace) as runtime:
        assert isinstance(runtime.sources, FileStore)
        root = command(runtime, "composition.create", {"name": "Flatten records"})["refs"]["composition"]
        flatten = put(runtime, json_flatten.flatten_definition(
            captured_code(runtime, root, json_flatten, "flatten.py")))
        library_code = captured_code(runtime, root, node_library, "library.py")
        decoder = put(runtime, node_library.node_definition(library_code, "decode_json"))
        encoder = put(runtime, node_library.node_definition(library_code, "encode_json"))
        selector = put(runtime, node_library.node_definition(library_code, "select"))
        text_module = __import__("plaina.text", fromlist=["text"])
        text = put(runtime, text_definition(captured_code(runtime, root, text_module, "text.py")))
        refs = edit(runtime, root, [
            add("text", text, state={"text": '[["a",0,0.0,-0.0],[false,null],["a"]]'}),
            add("decode", decoder), add("flatten", flatten), add("encode", encoder),
            add("select", selector, {"path": tagged([4])}),
            connect("text", "decode"), connect("decode", "flatten"),
            connect("flatten", "encode"), connect("flatten", "select"),
        ])
        before = execution_count(runtime)
        preview = runtime.evaluate({"node": refs["encode"], "port": "value"})
        selected = runtime.evaluate({"node": refs["select"], "port": "value"})
        assert preview["value"] == {"kind": "text", "value": '["a",0,0.0,-0.0,false,null,"a"]'}
        assert selected["value"] == tagged(False)
        assert execution_count(runtime) == before == 0

        receipt = submit(runtime, refs["flatten"], flatten, identity="flatten-original")
        assert receipt["disposition"] == "accepted", receipt
        saved = runtime.read(output_request(receipt))
        assert saved["value"] == tagged(["a", 0, 0.0, -0.0, False, None, "a"])
        assert math.copysign(1, saved["value"]["value"][3]) == -1
        execution = runtime.inspect(receipt["refs"]["execution"])["body"]
        assert execution["status"] == "succeeded"
        assert execution["definition"] == flatten
        assert execution["inputs"]["input"]["value"] == tagged(
            [["a", 0, 0.0, -0.0], [False, None], ["a"]])
        assert {"kind": "definition", **text} in saved["sources"]
        assert {"kind": "definition", **decoder} in saved["sources"]
        assert {"kind": "definition", **flatten} in saved["sources"]
        text_revision = runtime.inspect(refs["text"])["body"]["state_revision"]
        assert {"kind": "state", "ref": refs["text"], "revision": text_revision} in saved["sources"]
        for definition in (text, decoder, flatten):
            snapshot = runtime.inspect(definition["ref"])
            assert snapshot["revision"] == definition["revision"]
            code_record = snapshot["body"]["implementation"]["code"]
            code_observation = runtime.read({"kind": "capture", "capture": code_record["source"]})
            assert code_observation["sources"][0]["revision"] == code_record["sha256"]
        assert execution_count(runtime) == 1

        command(runtime, "state.compare_set", {"instance": refs["text"],
            "expected_revision": text_revision, "value": {"text": '[["changed"],[],[null]]'}})
        fresh = runtime.evaluate({"node": refs["encode"], "port": "value"})
        assert fresh["value"] == {"kind": "text", "value": '["changed",null]'}
        assert runtime.read(output_request(receipt)) == saved
        workspace_path = runtime.workspace.path
        runtime.close()

    with open_workspace(workspace_path) as reopened:
        calls = []
        original = reopened._leaf
        monkeypatch.setattr(reopened, "_leaf", lambda *args, **kwargs: calls.append(True) or original(*args, **kwargs))
        assert reopened.read(output_request(receipt)) == saved
        assert submit(reopened, refs["flatten"], flatten, identity="flatten-original") == receipt
        assert calls == []
        assert execution_count(reopened) == 1


def test_admission_and_failed_scalar_recover_with_fresh_command(tmp_path):
    with open_workspace(tmp_path / "workspace") as runtime:
        root = command(runtime, "composition.create", {"name": "Recovery"})["refs"]["composition"]
        flatten = put(runtime, json_flatten.flatten_definition(
            captured_code(runtime, root, json_flatten, "flatten.py")))
        leaf = edit(runtime, root, [add("flatten", flatten,
            {"input": tagged([[1], 2])})])["flatten"]
        bad = submit(runtime, leaf, flatten,
                     {"input": {"kind": "text", "value": "[[1]]"}}, "bad-before-admission")
        assert bad["disposition"] == "rejected"
        assert bad["error"]["code"] == "invalid_command"
        assert execution_count(runtime) == 0

        failed = submit(runtime, leaf, flatten, identity="scalar-member")
        assert failed["disposition"] == "accepted"
        failed_body = runtime.inspect(failed["refs"]["execution"])["body"]
        assert failed_body["status"] == "failed"
        assert failed_body["outputs"] is None
        assert failed_body["error"]["code"] == "invalid_command"
        recovered = submit(runtime, leaf, flatten, {"input": tagged([[1], [2]])}, "corrected-member")
        assert output_request(recovered)["kind"] == "execution_output"
        assert runtime.read(output_request(recovered))["value"] == tagged([1, 2])
        assert runtime.inspect(failed["refs"]["execution"])["body"] == failed_body
        assert execution_count(runtime) == 2


def test_runtime_output_budget_failure_is_retained_and_correctable(tmp_path):
    with open_workspace(tmp_path / "workspace") as runtime:
        root = command(runtime, "composition.create", {"name": "Output budget"})["refs"]["composition"]
        flatten = put(runtime, json_flatten.flatten_definition(
            captured_code(runtime, root, json_flatten, "flatten.py")))
        leaf = edit(runtime, root, [add("flatten", flatten)])["flatten"]
        large = [["x" * 8_000] for _ in range(70)]
        failed = submit(runtime, leaf, flatten, {"input": tagged(large)}, "output-too-large")
        assert failed["disposition"] == "accepted"
        body = runtime.inspect(failed["refs"]["execution"])["body"]
        assert body["status"] == "failed"
        assert body["error"]["code"] == "size_limit"
        assert body["outputs"] is None
        corrected = submit(runtime, leaf, flatten, {"input": tagged([["ok"]])}, "output-corrected")
        assert runtime.read(output_request(corrected))["value"] == tagged(["ok"])
        assert execution_count(runtime) == 2
