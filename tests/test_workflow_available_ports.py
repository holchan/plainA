"""Discover retained port selections through installed nodes and the loopback host."""

from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from threading import Event
from types import SimpleNamespace

import pytest

from plaina import external_nodes, node_library, saved_outputs, text
from plaina.api import ApiError
from plaina.definitions import text_definition
from plaina.external_nodes import external_definition
from plaina.external_operations import ExternalOperation
from plaina.runtime import open_workspace
from test_external_nodes import Provider, json_value
from test_host import api, inspect
from test_saved_output_schema_wire import installed_code, recorded_host
from test_saved_outputs import TEXT, WorkspaceGraph, read, selection


class ReportProvider(Provider):
    def __init__(self, identity):
        super().__init__(identity)
        self.description["outputs"] = {"report": TEXT}

    def invoke(self, request):
        self.calls.append(deepcopy(request))
        if len(self.calls) == 1:
            return {**self.observation(request, "accepted"), "handle": {"job": "J7"}}
        report = {"value": {"kind": "text", "value": "finished report"}, "sources": []}
        return {**self.observation(request, "succeeded"), "outputs": {"report": report}}


def inventory_node(graph, **options):
    code = installed_code(graph, saved_outputs)
    definition = graph.put(saved_outputs.saved_output_inventory_definition(code))
    return graph.place(definition, key="inventory", **options)


def prepare_reports(workspace):
    provider = ReportProvider("fixture.reports")
    replacement = ReportProvider("fixture.replacement")
    operations = {"first": ExternalOperation(provider, "transform"),
                  "second": ExternalOperation(replacement, "transform")}
    with open_workspace(workspace, capabilities=operations) as runtime:
        graph = WorkspaceGraph(runtime)
        source = graph.place(graph.put(text_definition(graph.code(text))), key="source",
                             state={"text": "original manifest"})
        code = installed_code(graph, external_nodes)
        original = graph.put(external_definition(code, operations["first"], "first"))
        invoke = graph.place(original, key="invoke",
                             settings={"preconditions": json_value({"authorized": True})})
        graph.wire("source", "invoke", "in.text")
        pending = graph.run(invoke)
        evidence = read(runtime, pending, "evidence")
        assert evidence["value"]["value"]["native"]["status"] == "accepted"
        assert {"kind": "state", "ref": source, "revision": "s0"} in evidence["sources"]
        graph.state(source, {"text": "revised manifest"})
        complete = graph.run(invoke)
        assert read(runtime, complete, "out.report")["value"] == {"kind": "text", "value": "finished report"}
        newer = graph.put(external_definition(code, operations["second"], "second"))
        graph.edit([{"kind": "adopt", "child": "invoke", "definition": newer}])
        assert runtime.inspect(invoke)["body"]["definition"] == newer != original

        inventory = inventory_node(graph, settings={"request": json_value(pending)})
        graph.place(graph.put(node_library.node_definition(graph.code(node_library), "select")),
                    key="select", settings={"path": json_value(["ports", 0, "selection"])})
        reader = graph.reader("json", key="reader")
        graph.wire("inventory", "select", "input")
        graph.wire("select", "reader")
        saved = graph.run(inventory, inputs={"request": json_value(complete)})
        return SimpleNamespace(provider=provider, replacement=replacement, original=original,
                               pending=pending, complete=complete, evidence=evidence, inventory=inventory,
                               reader=reader, saved=saved)


def test_pending_and_complete_port_inventory(tmp_path, monkeypatch):
    case = prepare_reports(tmp_path)
    with recorded_host(tmp_path, monkeypatch) as (server, paths):
        pending = inspect(server, case.pending)
        complete = inspect(server, case.complete)
        saved = inspect(server, case.saved)["body"]
        assert saved["inputs"] == {"request": {"value": json_value(case.complete), "sources": []}}
        assert saved["status"] == "succeeded"
        retained = api(server, "POST", "/api/read", {
            "kind": "execution_output", "execution": case.saved, "port": "value"})
        assert retained == saved["outputs"]["value"]
        assert retained["value"] == json_value({
            "execution": case.complete, "revision": complete["revision"], "definition": case.original,
            "status": "succeeded", "dispatch": "observed", "ports": [
                {"port": "evidence", "kind": "json", "selection": selection(case.complete, "evidence")},
                {"port": "out.report", "kind": "text", "selection": selection(case.complete, "out.report")},
            ]})
        preview = api(server, "POST", "/api/evaluate", {
            "port": {"node": case.inventory, "port": "value"}, "frame": None})
        assert preview["value"] == json_value({
            "execution": case.pending, "revision": pending["revision"], "definition": case.original,
            "status": "succeeded", "dispatch": "observed", "ports": [
                {"port": "evidence", "kind": "json", "selection": selection(case.pending, "evidence")},
            ]})
        recovered = api(server, "POST", "/api/evaluate", {
            "port": {"node": case.reader, "port": "value"}, "frame": None})
        assert recovered["value"] == case.evidence["value"]
        assert recovered["value"]["value"]["native"]["handle"] == {"job": "J7"}
        assert recovered["sources"][:len(case.evidence["sources"])] == case.evidence["sources"]
        assert paths == ["/api/inspect"] * 3 + ["/api/read", "/api/evaluate", "/api/evaluate"]
    assert [call["invocation_id"] for call in case.provider.calls] == [case.pending["object"], case.complete["object"]]
    assert not case.replacement.calls
    for provider in (case.provider, case.replacement):
        assert not provider.reads and not provider.cancels


def test_inventory_retains_the_running_revision_after_settlement(tmp_path):
    entered, release = Event(), Event()

    class PausedProvider(ReportProvider):
        def invoke(self, request):
            self.execution_id = request["invocation_id"]
            entered.set()
            assert release.wait(30), "provider was not released"
            return super().invoke(request)

    provider = PausedProvider("fixture.paused")
    operation = ExternalOperation(provider, "transform")
    with open_workspace(tmp_path, capabilities={"tool": operation}) as runtime:
        graph = WorkspaceGraph(runtime)
        inventory = inventory_node(graph)
        definition = graph.put(external_definition(graph.code(external_nodes), operation, "tool"))
        invoke = graph.place(definition, settings={"preconditions": json_value({"authorized": True}),
                                                   "in.text": {"kind": "text", "value": "draft"}})
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(graph.run, invoke)
            try:
                assert entered.wait(30), "provider did not receive the request"
                ref = {"workspace": invoke["workspace"], "object": provider.execution_id}
                running = runtime.inspect(ref)
                saved = graph.run(inventory, inputs={"request": json_value(ref)})
                assert not future.done()
            finally:
                release.set()
            assert future.result(timeout=30) == ref
    with open_workspace(tmp_path) as runtime:
        settled = runtime.inspect(ref)
        assert settled["revision"] != running["revision"]
        assert settled["body"]["status"] == "succeeded"
        assert read(runtime, saved)["value"] == json_value({
            "execution": ref, "revision": running["revision"], "definition": definition,
            "status": "running", "dispatch": "unknown", "ports": []})


def test_empty_success_failure_and_unknown_dispatch_are_distinct(tmp_path):
    with open_workspace(tmp_path) as runtime:
        graph = WorkspaceGraph(runtime)
        inventory = inventory_node(graph)
        empty = b"def execute(context, inputs): return {}"
        failure = b"def execute(context, inputs): raise TimeoutError()"
        for source, effects, status, dispatch in [
            (empty, [], "succeeded", "not_dispatched"),
            (failure, [], "failed", "not_dispatched"),
            (failure, ["local_commit"], "interrupted", "unknown"),
        ]:
            definition = graph.leaf(source, effects=effects)
            ref = graph.run(graph.place(definition))
            saved = graph.run(inventory, inputs={"request": json_value(ref)})
            assert read(runtime, saved)["value"] == json_value({
                "execution": ref, "revision": runtime.inspect(ref)["revision"], "definition": definition,
                "status": status, "dispatch": dispatch, "ports": []})
        for request, code in [({**ref, "workspace": "elsewhere"}, "missing_reference"),
                              (inventory, "integrity_error"), (selection(ref), "invalid_selection"),
                              ({**ref, "object": "x" * 65536}, "size_limit")]:
            refused = graph.run(inventory, inputs={"request": json_value(request)})
            body = runtime.inspect(refused)["body"]
            assert body["status"] == "failed" and body["outputs"] is None
            assert body["error"]["code"] == code


def test_inventory_checks_snapshot_and_bounds_before_returning_any_rows(tmp_path):
    with open_workspace(tmp_path) as runtime:
        graph = WorkspaceGraph(runtime)
        ref = graph.run(graph.place(graph.leaf(b'def execute(context, inputs): return {}')))
        original = runtime.inspect(ref)
    request = {"request": {"value": json_value(ref), "sources": []}}
    snapshot = deepcopy(original)
    context = SimpleNamespace(runtime=SimpleNamespace(inspect=lambda requested: snapshot))
    observation = {"value": json_value("private payload"), "sources": []}
    snapshot["body"]["outputs"] = {port: observation for port in ["z", "a.b", "A", " a", "\u00e9"]}
    result = saved_outputs.execute_inventory(context, request)["value"]["value"]
    assert [row["selection"]["port"] for row in result["ports"]] == [" a", "A", "a.b", "z", "\u00e9"]
    for changes, code in [
        ({"status": "running"}, "integrity_error"),
        ({"outputs": None}, "integrity_error"),
        ({"outputs": {"": observation}}, "integrity_error"),
        ({"outputs": {"valid": observation, "bad": {"value": json_value(1)}}}, "integrity_error"),
        ({"definition": {"ref": {**ref, "workspace": "other"}, "revision": "r1"}}, "integrity_error"),
        ({"outputs": {"x" * 65536: observation}}, "size_limit"),
        ({"command_id": "x" * 1048576}, "size_limit"),
    ]:
        snapshot = {**original, "body": {**original["body"], **changes}}
        with pytest.raises(ApiError) as failure:
            saved_outputs.execute_inventory(context, request)
        assert failure.value.error["code"] == code
    snapshot = {**original, "ref": {**ref, "object": "unrelated"}}
    with pytest.raises(ApiError) as failure:
        saved_outputs.execute_inventory(context, request)
    assert failure.value.error["code"] == "integrity_error"
