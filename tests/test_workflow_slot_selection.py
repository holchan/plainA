"""Recover a recorded invocation, not the newest report or a new provider call."""

import hashlib
import json
import sqlite3
from contextlib import closing
from types import SimpleNamespace

import pytest

from plaina import saved_outputs, slot_selection
from plaina.api import ApiError, encode
from plaina.external_operations import ExternalOperation
from plaina.runtime import open_workspace
from test_external_workflow import MANIFEST, calls, setup, workflow
from test_host import api, inspect
from test_receipt_selection import observed, publish, settings, stored_executions
from test_run_history import durable_rows
from test_saved_output_schema_wire import recorded_host
from test_saved_outputs import WorkspaceGraph, read_calls


class RunningReports(workflow.ReportHarness):
    def invoke(self, request):
        workflow.record_call(self.directory, request)
        job = f"job-{len(calls(self.directory))}"
        return workflow.native(request, "running", handle={"job": job})


REFUSAL = b'''from plaina.api import DispatchRefused

def execute(context, inputs):
    raise DispatchRefused("path_collision", "Report destination already exists")
'''


def adopt_retention(runtime, report, definition, identity):
    workflow.command(runtime, identity, "graph.edit", {
        "composition": report, "expected_revision": runtime.inspect(report)["body"]["graph_revision"],
        "edits": [{"kind": "adopt", "child": "retain", "definition": definition}]})


def prepare_reports(tmp_path):
    manifest, workspace, directory = setup(tmp_path)
    operation = ExternalOperation(RunningReports(directory), "build-report")
    operations = {"immediate": operation, "harness": operation}
    with open_workspace(workspace, capabilities=operations) as runtime:
        report = workflow.create_workflow(runtime, manifest, directory, operations=operations)
        nodes = runtime.inspect(report)["body"]["children"]
        original = runtime.inspect(nodes["external"])["body"]["definition"]
        retention = runtime.inspect(nodes["retain"])["body"]["definition"]
        refused = runtime.inspect(retention["ref"])["body"]
        graph = WorkspaceGraph(runtime)
        refused["implementation"]["code"] = graph.code(REFUSAL)
        adopt_retention(runtime, report, graph.put(refused), "close-destination")
        manifest.write_bytes(b'{"message":"changed"}')
        decoded = runtime.evaluate({"node": nodes["decode"], "port": "value"})
        assert decoded["value"] == {"kind": "json", "value": json.loads(MANIFEST)}
        [capture] = [source for source in decoded["sources"] if source["kind"] == "capture"]
        assert capture["revision"] == capture["sha256"] == hashlib.sha256(MANIFEST).hexdigest()
        for key in ("capture", "decode"):
            definition = runtime.inspect(nodes[key])["body"]["definition"]
            assert {"kind": "definition", **definition} in decoded["sources"]

        play = graph.request(report, "first-report")
        first = runtime.invoke(play)
        parent = first["refs"]["execution"]
        failure = runtime.inspect(parent)["body"]
        assert failure["status"] == "failed" and failure["error"]["code"] == "path_collision"
        assert failure["outputs"] is None
        adopt_retention(runtime, report, retention, "open-destination")
        workflow.configure(runtime, report, "replace-binding", provider="harness", operations=operations)
        assert runtime.inspect(nodes["external"])["body"]["definition"] != original
        second = workflow.play(runtime, report, "second-report")
        _, decoy = workflow.retained(runtime, second)
        assert decoy["native"]["handle"] == {"job": "job-2"}
        journal = calls(directory)
        invocation, later = journal
        assert later == decoy["request"] and invocation["invocation_id"] != later["invocation_id"]
        assert invocation["inputs"] == {"manifest": decoded}
        assert invocation["expected_revision"] == "harness-1"
        database = runtime.workspace.database
        records = stored_executions(database)
        child = runtime.workspace.ref(invocation["invocation_id"])
        provider = records[child["object"]]
        assert provider["parent"] == {"execution": parent, "edge": "invoke", "iteration": 0}
        assert records[later["invocation_id"]]["parent"] == {
            "execution": second["refs"]["execution"], "edge": "invoke", "iteration": 0}
        assert provider["inputs"]["in.manifest"] == decoded
        assert provider["definition"] == original
        assert provider["target"] == {"node": nodes["external"], "port": "run"}
        evidence = provider["outputs"]["evidence"]
        assert evidence["sources"] == [*decoded["sources"], {"kind": "definition", **original}]
        assert evidence["value"]["value"]["request"] == invocation
        [downstream] = [body for body in records.values() if body["parent"] == {
            "execution": parent, "edge": "retain", "iteration": 0}]
        assert downstream["status"] == "failed" and downstream["inputs"]["input"] == evidence
        assert downstream["error"] == failure["error"] and downstream["dispatch"] == "not_dispatched"
    return SimpleNamespace(workspace=workspace, database=database, directory=directory, journal=journal,
                           records=records, child=child, provider=provider, downstream=downstream, evidence=evidence,
                           failure=failure, parent=parent, play=play, receipt=first, report=report, capture=capture,
                           request={"parent": parent, "edge": "invoke", "iteration": 0, "port": "evidence"})


def evaluate(server, node, port, expected=200):
    return api(server, "POST", "/api/evaluate", {"port": {"node": node, "port": port}, "frame": None}, expected)


def test_read_child_of_failed_report_after_reopen(tmp_path, monkeypatch):
    case = prepare_reports(tmp_path)
    with open_workspace(case.workspace) as runtime:
        graph = WorkspaceGraph(runtime)
        selector_def = publish(graph, slot_selection, slot_selection.slot_selection_definition)
        reader_def = publish(graph, saved_outputs, saved_outputs.saved_output_definition, "json")
        selector = graph.place(selector_def, key="slot", settings=settings(case.request))
        reader = graph.place(reader_def, key="reader")
        graph.wire("slot", "reader", source_port="selection")
        absent = graph.place(selector_def, settings=settings({**case.request, "iteration": 1}))
        retain = graph.request(selector, "retain-first-slot")

    before = durable_rows(case.database)
    selection = {"execution": case.child, "port": "evidence"}
    summary = {"parent": case.parent, "edge": "invoke", "iteration": 0, "execution": case.child,
               "target": case.provider["target"], "definition": case.provider["definition"],
               "status": "succeeded", "dispatch": "observed"}
    source = {"kind": "definition", **selector_def}
    outputs = {"selection": observed(selection, source), "summary": observed(summary, source)}
    with recorded_host(case.workspace, monkeypatch) as (server, paths):
        reads = read_calls(monkeypatch, server.runtime)
        result = evaluate(server, reader, "value")
        assert paths == ["/api/evaluate"]
        assert reads == [{"kind": "execution_output", **selection}]
        assert result == {"value": case.evidence["value"], "sources": [
            *case.evidence["sources"], source, {"kind": "definition", **reader_def}]}
        native = result["value"]["value"]["native"]
        assert native["status"] == "running" and native["handle"]["job"] == "job-1"
        assert native["invocation_id"] == case.child["object"]
        assert evaluate(server, selector, "summary") == outputs["summary"]
        assert evaluate(server, absent, "selection", 404)["error"]["code"] == "missing_reference"
        assert durable_rows(case.database) == before
        paths.clear()
        receipt = api(server, "POST", "/api/command", retain)
        assert paths == ["/api/command"] and receipt["disposition"] == "accepted"
        retained = receipt["refs"]["execution"]

    after = durable_rows(case.database)
    with recorded_host(case.workspace, monkeypatch) as (server, paths):
        assert api(server, "POST", "/api/command", retain) == receipt
        assert api(server, "POST", "/api/command", case.play) == case.receipt
        assert paths == ["/api/command", "/api/command"]
        saved = inspect(server, retained)["body"]
        assert saved["definition"] == selector_def and saved["inputs"] == {"request": observed(case.request)}
        assert saved["status"] == "succeeded" and saved["dispatch"] == "not_dispatched"
        assert saved["outputs"] == outputs
        assert stored_executions(case.database) == {**case.records, retained["object"]: saved}
        for port, expected in outputs.items():
            assert api(server, "POST", "/api/read", {
                "kind": "execution_output", "execution": retained, "port": port}) == expected
        assert inspect(server, case.parent)["body"] == case.failure
        failure = api(server, "POST", "/api/read", {
            "kind": "execution_output", "execution": case.parent, "port": "value"}, 400)
        assert failure["error"]["code"] == "execution_unsuccessful"
        assert api(server, "POST", "/api/read", {"kind": "execution_output", **selection}) == case.evidence
        assert evaluate(server, reader, "value") == result
        captured = api(server, "POST", "/api/read", {"kind": "capture", "capture": case.capture["ref"]})
        assert captured["value"]["value"].encode() == MANIFEST and case.capture in captured["sources"]
    assert durable_rows(case.database) == after and calls(case.directory) == case.journal


def test_slot_rejects_invalid_observations_and_out_of_range_iterations(tmp_path):
    with open_workspace(tmp_path) as runtime:
        context = SimpleNamespace(runtime=runtime)
        request = {"parent": runtime.workspace.ref("absent"), "edge": "invoke", "iteration": 0, "port": "evidence"}
        invalid = [{"value": observed(request)["value"]}, observed(request, {}),
                   {"value": {"kind": "text", "value": "not JSON"}, "sources": []},
                   observed({**request, "extra": True}), observed({**request, "parent": {}}),
                   observed({**request, "edge": ""}), observed({**request, "port": ""})]
        invalid.extend(observed({**request, "iteration": value}) for value in (-1, False, 0.0, "0", 2**63))
        before = durable_rows(runtime.workspace.database)
        for observation in invalid:
            with pytest.raises(ApiError) as caught:
                slot_selection.execute_slot_selection(context, {"request": observation})
            assert caught.value.error["code"] == "invalid_selection"
        deep = json.loads("[" * 17 + "]" * 17)
        for excess in ("x" * 65536, [0] * 16384, deep):
            with pytest.raises(ApiError) as caught:
                slot_selection.execute_slot_selection(context, {"request": observed({**request, "port": excess})})
            assert caught.value.error["code"] == "size_limit"
        assert durable_rows(runtime.workspace.database) == before


@pytest.fixture
def selected_report(tmp_path):
    case = prepare_reports(tmp_path)
    with open_workspace(case.workspace) as runtime:
        graph = WorkspaceGraph(runtime)
        definition = publish(graph, slot_selection, slot_selection.slot_selection_definition)
        selector = graph.place(definition, key="slot", settings=settings(case.request))
        yield case, runtime, graph, selector
    assert calls(case.directory) == case.journal


def test_slot_refuses_bad_links_but_reader_owns_availability(selected_report):
    case, runtime, graph, selector = selected_report
    reader = graph.reader("json", key="reader")
    graph.wire("slot", "reader", source_port="selection")

    def choose(**changes):
        graph.edit([{"kind": "settings", "child": "slot",
                     "settings": settings({**case.request, **changes})}])

    for changes in ({"edge": "invoke "}, {"parent": case.report},
                    {"parent": {**case.parent, "workspace": "foreign"}}):
        choose(**changes)
        before = durable_rows(case.database)
        assert runtime.evaluate({"node": selector, "port": "selection"})["error"]["code"] == "missing_reference"
        assert durable_rows(case.database) == before

    choose(port="Evidence ")
    selection = runtime.evaluate({"node": selector, "port": "selection"})["value"]["value"]
    assert selection == {"execution": case.child, "port": "Evidence "}
    assert runtime.evaluate({"node": reader, "port": "value"})["error"]["code"] == "missing_port"
    choose(edge="retain")
    summary = runtime.evaluate({"node": selector, "port": "summary"})["value"]["value"]
    assert summary["status"] == "failed" and summary["edge"] == "retain"
    assert runtime.evaluate({"node": reader, "port": "value"})["error"]["code"] == "execution_unsuccessful"
    choose(port="x" * 65200)
    assert runtime.evaluate({"node": selector, "port": "selection"})["error"]["code"] == "size_limit"
    choose()
    before = durable_rows(case.database)
    assert runtime.evaluate({"node": reader, "port": "value"})["value"] == case.evidence["value"]
    assert durable_rows(case.database) == before
    for change in ({"parent": {**case.provider["parent"], "edge": "retain"}},
                   {"parent": {**case.provider["parent"], "iteration": 0.0}},
                   {"target": {**case.provider["target"], "port": "evidence"}},
                   {key: case.downstream[key] for key in ("target", "definition")},
                   {"definition": {**case.provider["definition"], "revision": "other"}}):
        with runtime.workspace.write() as connection:
            connection.execute("UPDATE objects SET body=? WHERE id=?",
                               (encode({**case.provider, **change}), case.child["object"]))
        before = durable_rows(case.database)
        assert runtime.evaluate({"node": reader, "port": "value"})["error"]["code"] == "integrity_error"
        assert durable_rows(case.database) == before


def test_occupied_slot_requires_an_existing_execution(selected_report):
    case, runtime, _, _ = selected_report
    context = SimpleNamespace(runtime=runtime)

    def refused(request, code, ref):
        before = durable_rows(case.database)
        with pytest.raises(ApiError) as caught:
            slot_selection.execute_slot_selection(context, {"request": observed(request)})
        assert caught.value.error["code"] == code and caught.value.error["refs"] == [ref]
        assert durable_rows(case.database) == before

    absent = runtime.workspace.ref("absent")
    refused({**case.request, "parent": absent}, "missing_reference", absent)
    refused({**case.request, "iteration": 1}, "missing_reference", case.parent)
    for damaged_body in (b"{", b"\xff", b"{}"):
        with runtime.workspace.write() as connection:
            connection.execute("UPDATE objects SET body=? WHERE id=?", (damaged_body, case.child["object"]))
        refused(case.request, "integrity_error", case.child)
    update = "UPDATE slots SET child=? WHERE parent=? AND edge='invoke' AND iteration=0"
    with closing(sqlite3.connect(case.database)) as damaged:
        for ref in (case.report, absent):
            damaged.execute("PRAGMA foreign_keys=ON" if ref == case.report else "PRAGMA foreign_keys=OFF")
            with damaged:
                assert damaged.execute(update, (ref["object"], case.parent["object"])).rowcount == 1
            refused(case.request, "integrity_error", ref)


def test_occupied_slot_requires_intact_closure_evidence(selected_report):
    case, runtime, _, selector = selected_report
    port = {"node": selector, "port": "selection"}
    closure = case.provider["closure"]
    original = runtime.inspect(closure)["body"]
    target = case.provider["target"]["node"]["object"]
    nodes = original["nodes"]

    def replace(connection, ref, body):
        assert connection.execute("UPDATE objects SET body=? WHERE id=?",
                                  (encode(body), ref["object"])).rowcount == 1

    def check_damage(name):
        before = durable_rows(case.database)
        result = runtime.evaluate(port)
        assert durable_rows(case.database) == before
        assert result.get("error", {}).get("code") == "integrity_error", (name, result)

    for ancestor in (case.parent, case.child, runtime.workspace.ref("missing")):
        link = {"execution": ancestor, "edge": "invoke", "iteration": 0}
        with runtime.workspace.write() as connection:
            replace(connection, case.parent, {**case.failure, "parent": link})
        check_damage(link)
    for ref in (case.report, runtime.workspace.ref("absent-closure"), closure):
        with runtime.workspace.write() as connection:
            replace(connection, case.parent, {**case.failure, "closure": ref})
            replace(connection, case.child, {**case.provider, "closure": ref})
        if ref != closure:
            check_damage(ref)
    assert runtime.evaluate(port)["value"]["value"] == {"execution": case.child, "port": "evidence"}

    def changed(key, **fields):
        return {**original, "nodes": {**nodes, key: {**nodes[key], **fields}}}

    parent = case.report["object"]
    sibling = case.downstream["target"]["node"]["object"]
    for name, body in {
        "invalid body": [],
        "wrong kind": {**original, "kind": "instance"},
        "invalid nodes": {"kind": "closure", "nodes": []},
        "missing target": {**original, "nodes": {key: node for key, node in nodes.items() if key != target}},
        "invalid target": {**original, "nodes": {**nodes, target: []}},
        "invalid instance": changed(target, instance=None),
        "wrong owner": changed(target, instance={**nodes[target]["instance"], "owner": target}),
        "missing children": changed(parent, instance={**nodes[parent]["instance"], "children": {}}),
        "invalid definition": changed(target, definition={}),
        "different valid definition": changed(target, definition=nodes[sibling]["definition"]),
        "different parent revision": changed(parent, definition={**nodes[parent]["definition"], "defaults": {"x": 1}}),
    }.items():
        with runtime.workspace.write() as connection:
            replace(connection, closure, body)
        check_damage(name)


def test_slot_rejects_unreadable_sqlite_text(selected_report):
    case, runtime, _, selector = selected_report
    with closing(sqlite3.connect(case.database)) as database:
        for ref in (case.child, case.parent, case.provider["closure"]):
            revision = runtime.inspect(ref)["revision"]
            with database:
                database.execute("UPDATE objects SET revision=CAST(X'FF' AS TEXT) WHERE id=?", (ref["object"],))
            before = database.execute("PRAGMA data_version").fetchone()
            error = runtime.evaluate({"node": selector, "port": "selection"})["error"]
            assert error["code"] == "integrity_error" and error["refs"] == [ref], error
            assert database.execute("PRAGMA data_version").fetchone() == before
            with database:
                database.execute("UPDATE objects SET revision=? WHERE id=?", (revision, ref["object"]))
