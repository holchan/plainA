"""Retained JSON evidence across real host reopens and a deterministic provider."""

from contextlib import contextmanager
from copy import deepcopy
import hashlib
from pathlib import Path
from types import SimpleNamespace

import pytest

from plaina import external_nodes, node_library, saved_outputs, text
from plaina.api import ApiError
from plaina.definitions import ports, text_definition
from plaina.external_nodes import external_definition
from plaina.external_operations import ExternalOperation
from plaina.runtime import open_workspace
from plaina.saved_outputs import saved_output_definition
from test_external_nodes import Provider, json_value
from test_host import api, command, inspect, serving
from test_runtime import binding
from test_saved_outputs import WorkspaceGraph, read, selection


def test_schema_is_detached_without_rewriting_local_references():
    schema = ports(saved_output_definition({}, "json"))["value"]["type"]
    schema["$defs"] = {"payload": {"type": "integer", "minimum": 2}}
    schema["properties"]["value"] = {"$ref": "#/$defs/payload"}
    original = deepcopy(schema)
    reader = saved_output_definition({}, "json", value_schema=schema)
    schema["$defs"]["payload"]["minimum"] = 99
    assert ports(reader)["value"]["type"] == original
    assert ports(reader)["request"]["type"]["properties"]["value"] == {}
    assert reader["implementation"]["code"]["entrypoint"] == "execute_json"


def test_reject_incomplete_or_unsupported_value_schemas():
    envelope = ports(saved_output_definition({}, "json"))["value"]["type"]
    for kind in ("text", "capture", "ref"):
        with pytest.raises(ApiError) as failure:
            saved_output_definition({}, kind, value_schema=envelope)
        assert failure.value.error["code"] == "invalid_declaration"
    for schema in (True, {"type": "object"}, {**envelope, "required": ["kind"]},
                   {**envelope, "required": ["value"]},
                   {**envelope, "additionalProperties": True},
                   {**envelope, "properties": {"kind": {"const": "text"}, "value": {}}},
                   {**envelope, "properties": {"kind": True, "value": {}}}):
        with pytest.raises(ApiError) as failure:
            saved_output_definition({}, "json", value_schema=schema)
        assert failure.value.error["code"] == "invalid_declaration"
    for payload in (None, {"$ref": "#/$defs/missing"}, {"unsupported": True}):
        schema = {**envelope, "properties": {"kind": {"const": "json"}, "value": payload}}
        with pytest.raises(ApiError) as failure:
            saved_output_definition({}, "json", value_schema=schema)
        assert failure.value.error["code"] == "unsupported_schema"


def installed_code(graph, module):
    installed = Path(module.__file__).resolve()
    candidate = Path(__file__).resolve().parents[1] / "src" / "plaina" / installed.name
    assert installed != candidate and installed.read_bytes() == candidate.read_bytes()
    code = graph.code(module)
    assert code["sha256"] == hashlib.sha256(candidate.read_bytes()).hexdigest()
    assert len(code["artifact_sha256"]) == 64
    return code


def prepare(workspace, *, wrong_selection=False):
    provider = Provider(active=True)
    operation = ExternalOperation(provider, "transform")
    with open_workspace(workspace, capabilities={"tool": operation}) as runtime:
        graph = WorkspaceGraph(runtime)
        source = graph.place(graph.put(text_definition(graph.code(text))), key="source",
                             state={"text": "alpha beta"})
        external = installed_code(graph, external_nodes)
        invoke = graph.place(graph.put(external_definition(external, operation, "tool")),
            key="invoke", settings={"preconditions": json_value({"authorized": True})})
        graph.wire("source", "invoke", "in.text")
        execution = graph.run(invoke)
        original = read(runtime, execution, "evidence")
        evidence = original["value"]["value"]
        assert provider.calls == [evidence["request"]]
        assert evidence["request"]["invocation_id"] == execution["object"]
        assert evidence["native"]["handle"] == {"job": "job-1"}
        assert evidence["native"]["status"] == "running"
        assert {"kind": "state", "ref": source, "revision": "s0"} in original["sources"]
        graph.state(source, {"text": "edited after dispatch"})

        inspect_ref = graph.put(external_definition(external, operation, "tool", action="inspect"))
        inspector = graph.place(inspect_ref, key="inspect")
        graph.place(graph.put(external_definition(external, operation, "tool", action="cancel")),
                    key="cancel")
        prior = ports(runtime.inspect(inspect_ref["ref"])["body"])["prior"]["type"]
        code = installed_code(graph, saved_outputs)
        reader_ref = graph.put(saved_output_definition(code, "json", value_schema=prior))
        reader = graph.place(reader_ref, key="reader")
        chosen = selection(execution, "evidence")
        if wrong_selection:
            length = graph.place(graph.put(node_library.node_definition(graph.code(node_library), "length")))
            scalar = graph.run(length, inputs={"input": json_value("1234567")})
            assert read(runtime, scalar)["value"] == json_value(7)
            chosen = selection(scalar)
        selector = graph.selector(chosen)
        return SimpleNamespace(root=graph.root, operation=operation,
            provider=provider, original=original, execution=execution,
            inspect_command=graph.request(inspector, "inspect-once"),
            reader=reader, reader_ref=reader_ref, prior=prior, code=code, selector=selector,
            selector_ref=runtime.inspect(selector)["body"]["definition"])


@contextmanager
def recorded_host(workspace, monkeypatch):
    paths = []
    with serving(workspace) as server, monkeypatch.context() as patch:
        handler = server.RequestHandlerClass
        post = handler.do_POST

        def record(request):
            paths.append(request.path)
            return post(request)

        patch.setattr(handler, "do_POST", record)
        yield server, paths


def connect(server, case, paths):
    published = inspect(server, case.reader_ref["ref"])["body"]
    assert ports(published)["value"]["type"] == case.prior
    assert published["implementation"]["code"] == {**case.code, "entrypoint": "execute_json"}
    assert api(server, "POST", "/api/read", {"kind": "capture", "capture": case.code["source"]})[
        "value"]["value"].encode() == Path(saved_outputs.__file__).read_bytes()
    root = inspect(server, case.root)["body"]
    assert paths == ["/api/inspect", "/api/read", "/api/inspect"]
    paths.clear()
    wires = [binding(("selector", "value"), ("reader", "request")),
             binding(("reader", "value"), ("inspect", "prior")),
             binding(("reader", "value"), ("cancel", "prior"))]
    command(server, "graph.edit", {"composition": case.root,
        "expected_revision": root["graph_revision"], "edits": wires})
    bindings = inspect(server, case.root)["body"]["graph"]["bindings"]
    assert all(wire["binding"] in bindings for wire in wires)
    assert paths == ["/api/command", "/api/inspect"]
    paths.clear()


def evaluate(server, case, expected=200):
    return api(server, "POST", "/api/evaluate", {
        "port": {"node": case.reader, "port": "value"}, "frame": None}, expected)


def test_saved_evidence_drives_inspect_after_reopen(tmp_path, monkeypatch):
    case = prepare(tmp_path)
    provider = case.provider
    with recorded_host(tmp_path, monkeypatch) as (server, paths):
        connect(server, case, paths)
        preview = evaluate(server, case)
        assert paths == ["/api/evaluate"]
        assert preview["value"] == case.original["value"]
        assert preview["sources"] == case.original["sources"] + [
            {"kind": "state", "ref": case.selector, "revision": "s0"},
            {"kind": "definition", **case.selector_ref}, {"kind": "definition", **case.reader_ref}]
        assert len(provider.calls) == 1 and provider.reads == provider.cancels == []

    provider.phase = "succeeded"
    with open_workspace(tmp_path, capabilities={"tool": case.operation}) as runtime:
        receipt = runtime.invoke(case.inspect_command)
        assert receipt["error"] is None
        inspected = receipt["refs"]["execution"]
        assert runtime.inspect(inspected)["body"]["inputs"]["prior"] == preview
        assert read(runtime, inspected, "evidence")["value"]["value"]["native"]["status"] == "succeeded"

    with recorded_host(tmp_path, monkeypatch) as (server, paths):
        retained = api(server, "POST", "/api/read", {
            "kind": "execution_output", **selection(case.execution, "evidence")})
        assert paths == ["/api/read"]
        assert retained == case.original
        assert retained["value"]["value"]["native"]["status"] == "running"
    assert provider.calls == [case.original["value"]["value"]["request"]]
    assert provider.reads == [{**provider.calls[0], "handle": {"job": "job-1"}}]
    assert provider.cancels == []


def test_wrong_shape_stops_before_inspect(tmp_path, monkeypatch):
    case = prepare(tmp_path, wrong_selection=True)
    with recorded_host(tmp_path, monkeypatch) as (server, paths):
        connect(server, case, paths)
        refused = evaluate(server, case, expected=400)
        assert set(refused) == {"error"} and refused["error"]["code"] == "invalid_result"
        assert paths == ["/api/evaluate"]
    with open_workspace(tmp_path, capabilities={"tool": case.operation}) as runtime:
        rejected = runtime.invoke(case.inspect_command)
        assert rejected["disposition"] == "rejected" and rejected["refs"] == {}
        assert rejected["error"]["code"] == "invalid_result"
        assert case.provider.reads == case.provider.cancels == []
    with recorded_host(tmp_path, monkeypatch) as (server, correction):
        command(server, "state.compare_set", {"instance": case.selector,
            "expected_revision": "s0", "value": selection(case.execution, "evidence")})
        corrected = evaluate(server, case)
        assert paths + correction == ["/api/evaluate", "/api/command", "/api/evaluate"]
        correction.clear()
        current = api(server, "POST", "/api/read", {"kind": "state_current", "instance": case.selector})
        assert correction == ["/api/read"]
        assert current["value"] == json_value(selection(case.execution, "evidence"))
        assert current["sources"][0]["revision"] != "s0"
        assert corrected["value"] == case.original["value"]
        assert corrected["sources"] == case.original["sources"] + current["sources"] + [
            {"kind": "definition", **case.selector_ref}, {"kind": "definition", **case.reader_ref}]
    assert len(case.provider.calls) == 1 and case.provider.reads == case.provider.cancels == []
