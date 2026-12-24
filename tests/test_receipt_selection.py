"""Resolve a lost acknowledgement without resubmitting or inspecting the job."""

from collections import deque
from contextlib import closing
import hashlib
import json
from pathlib import Path
import sqlite3
from types import SimpleNamespace

import pytest

from plaina import external_nodes, receipt_selection, saved_outputs
from plaina.api import ApiError
from plaina.external_operations import ExternalOperation
from plaina.runtime import open_workspace
from test_command_receipt_read import PendingProvider
from test_external_nodes import json_value, text
from test_host import api, serving
from test_run_history import durable_rows
from test_saved_outputs import WorkspaceGraph, read_calls


COMMAND = "report-pending-1"


def observed(payload, *sources):
    return {"value": json_value(payload), "sources": list(sources)}


def settings(request):
    return {"request": json_value(request)}


def publish(graph, module, declare, *args):
    installed = Path(module.__file__).resolve()
    candidate = Path(__file__).resolve().parents[1] / "src" / "plaina" / installed.name
    assert installed != candidate and installed.read_bytes() == candidate.read_bytes()
    definition = graph.put(declare(graph.code(module), *args))
    with closing(sqlite3.connect(graph.runtime.workspace.database)) as connection:
        revision, body = connection.execute(
            "SELECT revision,body FROM objects WHERE id=?", (definition["ref"]["object"],)).fetchone()
        assert revision == definition["revision"] == "definition-" + hashlib.sha256(body).hexdigest()
        code = json.loads(body)["implementation"]["code"]
        assert code["artifact_sha256"] == graph.artifact
        assert code["sha256"] == hashlib.sha256(installed.read_bytes()).hexdigest()
        [(source,)] = connection.execute("SELECT source FROM code WHERE sha256=? AND artifact=?",
                                        (code["sha256"], graph.artifact))
        assert source == installed.read_bytes()
    return definition


def stored_executions(database):
    with closing(sqlite3.connect(database)) as connection:
        return {identity: json.loads(body) for identity, body in connection.execute(
            "SELECT objects.id,body FROM objects JOIN executions ON objects.id=executions.id")}


def test_resolve_job_by_original_command(tmp_path, monkeypatch):
    provider = PendingProvider()
    operation = ExternalOperation(provider, "transform")
    with open_workspace(tmp_path, capabilities={"tool": operation}) as runtime:
        graph = WorkspaceGraph(runtime)
        workspace, database = runtime.workspace.id, runtime.workspace.database
        tool_def = publish(graph, external_nodes, external_nodes.external_definition, operation, "tool")
        tool = graph.place(tool_def, key="report",
                           settings={"preconditions": json_value({"authorized": True})})
        runtime.invoke(graph.request(tool, COMMAND, {"in.text": text("alpha beta")}))
        [invocation] = provider.calls
        assert provider.reads == provider.cancels == []

        selector_def = publish(graph, receipt_selection, receipt_selection.receipt_selection_definition)
        reader_def = publish(graph, saved_outputs, saved_outputs.saved_output_definition, "json")
        request = {"workspace": workspace, "command_id": COMMAND, "port": "evidence"}
        typo = {**request, "command_id": COMMAND + " "}
        selector = graph.place(selector_def, key="selector", settings=settings(typo))
        reader = graph.place(reader_def, key="reader")
        graph.wire("selector", "reader", source_port="selection")
        selector_source = {"kind": "definition", **selector_def}
        before_typo = durable_rows(database)
        assert runtime.evaluate({"node": selector, "port": "ready"}) == observed(False, selector_source)
        assert runtime.evaluate({"node": reader, "port": "value"})["error"]["code"] == "invalid_selection"
        assert durable_rows(database) == before_typo
        graph.edit([{"kind": "settings", "child": "selector", "settings": settings(request)}])
        retain = graph.request(selector, "retain-selection")

    before = durable_rows(database)
    trace = deque(maxlen=2)
    with serving(tmp_path) as server:
        class TracedHandler(server.RequestHandlerClass):
            def do_POST(self):
                trace.append(self.path)
                super().do_POST()

        server.RequestHandlerClass = TracedHandler
        reads = read_calls(monkeypatch, server.runtime)
        evidence = api(server, "POST", "/api/evaluate", {
            "port": {"node": reader, "port": "value"}, "frame": None})
    assert list(trace) == ["/api/evaluate"]
    assert durable_rows(database) == before
    assert len(provider.calls) == 1 and provider.reads == provider.cancels == []

    [(execution_id, original)] = stored_executions(database).items()
    execution = {"workspace": workspace, "object": execution_id}
    selection = {"execution": execution, "port": "evidence"}
    assert reads == [{"kind": "command_receipt", "workspace": workspace, "command_id": COMMAND},
                     {"kind": "execution_output", **selection}]
    assert original["command_id"] == COMMAND and original["definition"] == tool_def
    assert original["status"] == "succeeded" and original["dispatch"] == "observed"
    assert execution_id == invocation["invocation_id"]
    assert invocation["inputs"]["text"]["value"] == text("alpha beta")
    [capture] = invocation["inputs"]["text"]["sources"]
    assert capture["sha256"] == hashlib.sha256(b"alpha beta").hexdigest()
    expected = {"contract": "plaina.external-operation/1", "request": invocation,
                "dispatch": "observed", "error": None, "native": {
                    "provider_id": "fixture.tool", "operation_id": "transform",
                    "invocation_id": execution_id, "revision": "native-7", "status": "accepted",
                    "handle": {"job": "job-1"}, "outputs": None, "error": None}}
    tool_source = {"kind": "definition", **tool_def}
    assert original["outputs"] == {"evidence": observed(expected, capture, tool_source)}
    assert evidence == observed(expected, capture, tool_source, selector_source,
                                {"kind": "definition", **reader_def})

    with open_workspace(tmp_path, capabilities={"tool": operation}) as runtime:
        result = runtime.invoke(retain)
        assert result["disposition"] == "accepted"
        retained = result["refs"]["execution"]
        missing = {**request, "port": "Evidence"}
        edit = runtime.invoke({"id": "change-port", "op": "graph.edit", "args": {
            "composition": graph.root, "expected_revision": runtime.inspect(graph.root)["body"]["graph_revision"],
            "edits": [{"kind": "settings", "child": "selector", "settings": settings(missing)}]}})
        assert edit["disposition"] == "accepted"
        assert runtime.evaluate({"node": selector, "port": "ready"}) == observed(True, selector_source)
        assert runtime.evaluate({"node": reader, "port": "value"})["error"]["code"] == "missing_port"
    with closing(sqlite3.connect(database)) as connection:
        [(body,)] = connection.execute("SELECT body FROM receipts WHERE id=?", (COMMAND,))
    receipt = json.loads(body)
    assert receipt["refs"] == {"execution": execution} and receipt["disposition"] == "accepted"
    decision = {"workspace": workspace, "command_id": COMMAND, "receipt": {
        "command_id": COMMAND, "disposition": "accepted", "refs": {"execution": execution},
        "cursor": receipt["cursor"], "error_code": None}}
    outputs = {"decision": observed(decision, selector_source), "ready": observed(True, selector_source),
               "selection": observed(selection, selector_source)}
    with serving(tmp_path) as server:
        stored = stored_executions(database)
        assert set(stored) == {execution_id, retained["object"]}
        assert stored[execution_id] == original
        saved = stored[retained["object"]]
        assert retained["workspace"] == workspace and saved["command_id"] == "retain-selection"
        assert saved["target"] == {"node": selector, "port": "run"}
        assert saved["definition"] == selector_def and saved["status"] == "succeeded"
        assert saved["dispatch"] == "not_dispatched"
        assert saved["inputs"] == {"request": observed(request)}
        assert saved["outputs"] == outputs
        assert api(server, "POST", "/api/read", {
            "kind": "execution_output", "execution": retained, "port": "selection"}) == outputs["selection"]
    assert len(provider.calls) == 1 and provider.reads == provider.cancels == []


def test_missing_rejected_and_non_execution_decisions_stay_distinct(tmp_path):
    with open_workspace(tmp_path) as runtime:
        graph = WorkspaceGraph(runtime)
        workspace = runtime.workspace.id
        body = receipt_selection.receipt_selection_definition(graph.code(receipt_selection))
        assert body["execution"] == {"behavior": "read", "effects": ["local_read"]}
        schemas = {port["id"]: port["type"] for port in body["ports"]}
        assert schemas["decision"] == schemas["selection"] == schemas["request"]
        assert schemas["ready"]["properties"]["value"] == {"type": "boolean"}
        definition = graph.put(body)
        added = graph.command("graph.edit", {"composition": graph.root,
            "expected_revision": runtime.inspect(graph.root)["body"]["graph_revision"],
            "edits": [{"kind": "add", "child": {"key": "execution", "definition": definition,
                                               "settings": {}}}]}, "add-node")
        rejected = runtime.invoke({"id": "rejected", "op": "object.rename", "args": {
            "target": {"workspace": workspace, "object": "missing"},
            "name": "report", "expected_revision": "v1"}})
        assert rejected["error"]["code"] == "missing_reference"
        before = durable_rows(runtime.workspace.database)
        for command_id, summary in [
            ("unknown", None),
            ("rejected", {"command_id": "rejected", "disposition": "rejected", "refs": {},
                          "cursor": rejected["cursor"], "error_code": "missing_reference"}),
            ("add-node", {"command_id": "add-node", "disposition": "accepted", "refs": added["refs"],
                          "cursor": added["cursor"], "error_code": None}),
        ]:
            request = {"workspace": workspace, "command_id": command_id, "port": "evidence"}
            assert receipt_selection.execute(SimpleNamespace(runtime=runtime), {"request": observed(request)}) == {
                "decision": observed({"workspace": workspace, "command_id": command_id, "receipt": summary}),
                "ready": observed(False), "selection": observed(None)}
        with pytest.raises(ApiError) as error:
            receipt_selection.execute(SimpleNamespace(runtime=runtime), {
                "request": observed({**request, "workspace": "foreign"})})
        assert error.value.error["code"] == "missing_reference"
        assert durable_rows(runtime.workspace.database) == before


def test_malformed_or_oversized_requests_never_reach_lookup():
    request = {"workspace": "w", "command_id": COMMAND, "port": "evidence"}
    for invalid in [None, {**request, "workspace": 1}, {**request, "command_id": ""},
                    {**request, "port": False}, {**request, "port": ""}, {**request, "extra": 1},
                    {"command_id": COMMAND, "port": "evidence"}]:
        with pytest.raises(ApiError) as error:
            receipt_selection.execute(None, {"request": observed(invalid)})
        assert error.value.error["code"] == "invalid_selection"
    for observation, code in [
        ({"value": text("evidence"), "sources": []}, "invalid_selection"),
        ({"value": json_value(request)}, "invalid_selection"),
        (observed({**request, "port": "\ud800"}), "invalid_utf8"),
        (observed({**request, "command_id": "a" * 33000, "port": "b" * 33000}), "size_limit"),
    ]:
        with pytest.raises(ApiError) as error:
            receipt_selection.execute(None, {"request": observation})
        assert error.value.error["code"] == code


def test_lookup_validation_and_aggregate_output_limits():
    request = {"workspace": "w", "command_id": COMMAND, "port": " Missing \U0001f9ed "}
    ref = {"workspace": "w", "object": "original"}
    receipt = {"command_id": COMMAND, "disposition": "accepted", "cursor": "w:1",
               "error_code": None, "refs": {"execution": ref}}
    decision = {"workspace": "w", "command_id": COMMAND, "receipt": receipt}

    def resolve(reply):
        runtime = SimpleNamespace(read=lambda lookup: reply)
        return receipt_selection.execute(SimpleNamespace(runtime=runtime), {"request": observed(request)})

    assert resolve(observed(decision))["selection"] == observed({"execution": ref, "port": request["port"]})
    for bad_ref in [None, {**ref, "object": ""}, {**ref, "workspace": "foreign"}, {**ref, "extra": 1}]:
        reply = observed({**decision, "receipt": {**receipt, "refs": {"execution": bad_ref}}})
        assert resolve(reply) == {"decision": reply, "ready": observed(False), "selection": observed(None)}
    for invalid in [{"value": text("wrong"), "sources": []}, observed(decision, {}),
                    observed({**decision, "workspace": "other"}), {"error": {}},
                    observed({**decision, "receipt": {**receipt, "command_id": "other"}})]:
        with pytest.raises(ApiError) as error:
            resolve(invalid)
        assert error.value.error["code"] == "integrity_error"
    failure = {"code": "conflict", "message": "Lookup refused", "refs": [ref], "evidence": [ref]}
    with pytest.raises(ApiError) as error:
        resolve({"error": failure})
    assert error.value.error == failure
    large = {**receipt, "refs": {"execution": {**ref, "object": "a" * 530000}}}
    with pytest.raises(ApiError) as error:
        resolve(observed({**decision, "receipt": large}))
    assert error.value.error["code"] == "size_limit"
