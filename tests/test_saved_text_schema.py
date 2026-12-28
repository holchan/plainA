"""Retained Text reports wired to a constrained deterministic operation."""

from copy import deepcopy
from hashlib import sha256
from types import SimpleNamespace

import pytest

from plaina import external_nodes, saved_outputs, text
from plaina.api import ApiError
from plaina.definitions import ports, text_definition
from plaina.external_nodes import external_definition
from plaina.external_operations import ExternalOperation
from plaina.runtime import open_workspace
from plaina.saved_outputs import saved_output_definition
from test_external_nodes import Provider, json_value
from test_host import api, command, inspect
from test_runtime import JSON, TEXT, binding, command as runtime_command
from test_saved_output_schema_wire import installed_code, recorded_host
from test_saved_outputs import WorkspaceGraph, port, read, selection, value


REPORT = {**TEXT, "$defs": {"report/~": {"type": "string", "minLength": 1, "maxLength": 12}},
          "properties": {"kind": {"const": "text"}, "value": {"$ref": "#/$defs/report~1~0"}}}


def test_text_pin_is_explicit_and_detached():
    schema = deepcopy(REPORT)
    reader = saved_output_definition({}, "text", value_schema=schema)
    schema["$defs"]["report/~"]["maxLength"] = 2
    assert ports(reader)["value"]["type"] == REPORT
    assert ports(reader)["request"]["type"] == JSON
    assert reader["implementation"]["code"]["entrypoint"] == "execute_text"
    assert ports(saved_output_definition({}, "text"))["value"]["type"] == TEXT
    with pytest.raises(TypeError):
        saved_output_definition({}, "text", REPORT)


def test_refuse_incomplete_or_unsupported_text_pin():
    for schema in (True, {"type": "string"}, JSON, {**REPORT, "required": ["kind"]},
                   {**REPORT, "required": ["value"]}, {**REPORT, "additionalProperties": True},
                   {**REPORT, "properties": {**REPORT["properties"], "extra": {}}},
                   {**REPORT, "properties": {"kind": {"type": "string"}, "value": {}}}):
        with pytest.raises(ApiError) as failure:
            saved_output_definition({}, "text", value_schema=schema)
        assert failure.value.error["code"] == "invalid_declaration"
    for definitions in ({}, {"report/~": {"maxLength": -1}}):
        with pytest.raises(ApiError) as failure:
            saved_output_definition({}, "text", value_schema={**REPORT, "$defs": definitions})
        assert failure.value.error["code"] == "unsupported_schema"


@pytest.mark.parametrize("target", ["#/$defs", "#/properties", "#/$defs/sample/const",
                                    "#/$defs/sample/const/unknown", "#/$defs/flag/const"])
def test_text_pin_rejects_references_to_maps_and_literals(target):
    schema = deepcopy(REPORT)
    schema["$defs"].update({"sample": {"const": {"maxLength": "12", "unknown": {"typo": 1}}},
                            "flag": {"const": True}})
    schema["properties"]["value"] = {"allOf": [{"$ref": target}]}
    with pytest.raises(ApiError) as failure:
        saved_output_definition({}, "text", value_schema=schema)
    assert failure.value.error["code"] == "unsupported_schema"


def test_text_pin_preserves_opaque_literals_and_nested_schema_targets():
    schema = deepcopy(REPORT)
    literal = {"$ref": "#/$defs", "maxLength": "12"}
    schema["$defs"]["sample"] = {"properties": {"const": {"not": False}},
                                  "const": literal, "enum": [literal]}
    schema["allOf"] = [{"$ref": "#/$defs/sample/properties/const"},
                       {"not": {"$ref": "#/$defs/sample/properties/const/not"}}]
    reader = saved_output_definition({}, "text", value_schema=schema)
    assert ports(reader)["value"]["type"] == schema


def prepare(workspace, effect):
    provider = Provider()
    provider.description["inputs"]["text"] = deepcopy(REPORT)
    operation = ExternalOperation(provider, "transform")
    with open_workspace(workspace) as runtime:
        graph = WorkspaceGraph(runtime)
        source_ref = graph.put(text_definition(graph.code(text)))
        source = graph.place(source_ref, key="source", state={"text": "ALPHA BETA"})
        producer_ref = graph.leaf(b'''from pathlib import Path
def execute(context, inputs):
    path = context.runtime.inspect(context.instance)["body"]["settings"]["log"]
    report = inputs["input"]["value"]["value"]
    with Path(path).open("ab") as stream:
        stream.write(report.encode() + b"\\n")
    return {"value": inputs["input"], "data": {"kind": "json", "value": report}}
''', [port("run", "in", action=True), port("input", "in"), port("value"), port("data", schema=JSON)],
            effects=["local_commit"])
        producer = graph.place(producer_ref, key="producer", settings={"log": str(effect)})
        graph.wire("source", "producer", "input")
        first = graph.run(producer)
        original = read(runtime, first)
        assert original["value"] == value("text", "ALPHA BETA")
        assert {"kind": "state", "ref": source, "revision": "s0"} in original["sources"]
        for definition in (source_ref, producer_ref):
            assert {"kind": "definition", **definition} in original["sources"]
        capture, = [item for item in original["sources"] if item["kind"] == "capture"]
        assert capture["sha256"] == sha256(b"ALPHA BETA").hexdigest()
        graph.state(source, {"text": "REPORT TOO LONG"})
        second = graph.run(producer)
        assert effect.read_bytes() == b"ALPHA BETA\nREPORT TOO LONG\n"

        external = installed_code(graph, external_nodes)
        target_ref = graph.put(external_definition(external, operation, "tool"))
        target = graph.place(target_ref, key="tool", settings={"preconditions": json_value({"authorized": True})})
        schema = ports(runtime.inspect(target_ref["ref"])["body"])["in.text"]["type"]
        code = installed_code(graph, saved_outputs)
        reader_ref = graph.put(saved_output_definition(code, "text", value_schema=schema))
        reader = graph.place(reader_ref, key="reader")
        graph.place(graph.put(saved_output_definition(code, "text")), key="broad")
        selector = graph.selector(selection(first))
        graph.wire("selector", "reader")
        graph.wire("selector", "broad")
        return SimpleNamespace(root=graph.root, first=first, second=second, original=original,
            selector=selector, selector_ref=runtime.inspect(selector)["body"]["definition"],
            reader=reader, reader_ref=reader_ref, target_ref=target_ref, provider=provider,
            operation=operation, submit=graph.request(target), run=graph.request(reader))


def connect(server, case):
    revision = inspect(server, case.root)["body"]["graph_revision"]
    wire = binding(("reader", "value"), ("tool", "in.text"))
    args = {"composition": case.root, "expected_revision": revision, "edits": [wire]}
    broad = binding(("broad", "value"), ("tool", "in.text"))
    rejected = command(server, "graph.edit", {**args, "edits": [broad]}, expected=400)
    assert rejected["error"]["code"] == "invalid_declaration"
    assert command(server, "graph.edit", args)["error"] is None
    assert wire["binding"] in inspect(server, case.root)["body"]["graph"]["bindings"]


def test_read_constrained_text_after_reopen(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    effect = tmp_path / "producer.log"
    case = prepare(workspace, effect)
    with recorded_host(workspace, monkeypatch) as (server, paths):
        connect(server, case)

    with recorded_host(workspace, monkeypatch) as (server, paths):
        reader = inspect(server, case.reader_ref["ref"])["body"]
        target = inspect(server, case.target_ref["ref"])["body"]
        assert ports(reader)["value"]["type"] == ports(target)["in.text"]["type"] == REPORT
        paths.clear()
        preview = api(server, "POST", "/api/evaluate", {
            "port": {"node": case.reader, "port": "value"}, "frame": None})
        assert paths == ["/api/evaluate"]
        assert preview["value"] == value("text", "ALPHA BETA")
        assert preview["sources"] == case.original["sources"] + [
            {"kind": "state", "ref": case.selector, "revision": "s0"},
            {"kind": "definition", **case.selector_ref}, {"kind": "definition", **case.reader_ref}]
        assert case.provider.calls == []

    with open_workspace(workspace, capabilities={"tool": case.operation}) as runtime:
        receipt = runtime.invoke(case.submit)
        assert receipt["error"] is None
        execution = runtime.inspect(receipt["refs"]["execution"])["body"]
        assert execution["status"] == "succeeded"
        request, = case.provider.calls
        admitted = execution["inputs"]["in.text"]
        assert request["inputs"]["text"] == admitted
        assert admitted["value"] == preview["value"]
        assert all(source in admitted["sources"] for source in preview["sources"])
        assert read(runtime, case.first) == case.original
    assert effect.read_bytes() == b"ALPHA BETA\nREPORT TOO LONG\n"


@pytest.mark.parametrize("report_port, expected", [
    ("value", value("text", "REPORT TOO LONG")), ("data", json_value("ALPHA BETA"))])
def test_bad_selections_stop_dispatch_and_require_fresh_reader(tmp_path, monkeypatch, report_port, expected):
    workspace = tmp_path / "workspace"
    effect = tmp_path / "producer.log"
    case = prepare(workspace, effect)
    chosen = selection(case.second if report_port == "value" else case.first, report_port)
    with recorded_host(workspace, monkeypatch) as (server, paths):
        connect(server, case)
        command(server, "state.compare_set", {"instance": case.selector,
                "expected_revision": "s0", "value": chosen})
        before = api(server, "POST", "/api/read", {"kind": "execution_output", **chosen})
        assert before["value"] == expected
        refused = api(server, "POST", "/api/evaluate", {
            "port": {"node": case.reader, "port": "value"}, "frame": None}, expected=400)
        assert refused["error"]["code"] == "invalid_result"

    with open_workspace(workspace, capabilities={"tool": case.operation}) as runtime:
        rejected = runtime.invoke(case.submit)
        assert rejected["disposition"] == "rejected" and rejected["refs"] == {}
        assert rejected["error"]["code"] == "invalid_result"
        assert case.provider.calls == []

        failed = runtime.invoke(case.run)
        failure = runtime.inspect(failed["refs"]["execution"])["body"]
        assert failure["status"] == "failed" and failure["outputs"] is None
        assert failure["error"]["code"] == "invalid_result"
        current = runtime.read({"kind": "state_current", "instance": case.selector})
        runtime_command(runtime, "state.compare_set", {"instance": case.selector,
            "expected_revision": current["sources"][0]["revision"], "value": selection(case.first)})
        assert runtime.invoke(case.run) == failed
        fresh = runtime.invoke({**case.run, "id": "corrected-reader"})
        assert read(runtime, fresh["refs"]["execution"])["value"] == case.original["value"]

    with recorded_host(workspace, monkeypatch) as (server, paths):
        assert inspect(server, failed["refs"]["execution"])["body"] == failure
        assert api(server, "POST", "/api/read", {"kind": "execution_output", **chosen}) == before
        assert api(server, "POST", "/api/read", {"kind": "execution_output",
                   **selection(case.first)}) == case.original
    assert case.provider.calls == []
    assert effect.read_bytes() == b"ALPHA BETA\nREPORT TOO LONG\n"
