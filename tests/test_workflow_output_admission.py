"""Composition publication, deliberate execution and durable report evidence."""

from contextlib import closing
from copy import deepcopy
from functools import partial
from hashlib import sha256
from http.client import HTTPConnection
import json
import sqlite3

import pytest

from plaina import capture_nodes, external_nodes, host, node_library
from plaina.definitions import ports
from plaina.external_operations import ExternalOperation
from plaina.runtime import open_workspace
from test_host import api, command, inspect, request, server, serving
from test_operation_wire_compatibility import leaf, publish, retain
from test_root_entry_action import ReportProvider, installed_code
from test_run_history import durable_rows
from test_runtime import EMPTY_STATE, JSON, add, binding, port


def exposure(child, name, read="current", gate=None):
    return {"source": {"child": child, "port": name}, "read": read, "gate": gate}


def report_body(definitions, evidence_type):
    settings = {"preconditions": {"kind": "json", "value": {}}}
    children = [add(key, definition, settings)["child"] for key, definition in definitions.items()]
    return {"ports": [port("run", "in", action=True), port("manifest", "in", JSON),
                      port("report", schema=evidence_type)],
            "defaults": {}, "state": EMPTY_STATE,
            "execution": {"behavior": "explicit", "effects": ["local_commit"]},
            "implementation": {"kind": "composition", "children": children, "bindings": [],
                "actions": [{"edge": "produce", "source": {"child": "$entry", "port": "run"},
                             "target": {"child": "a", "port": "run"}, "gate": None}],
                "exposed": {"manifest": [exposure(key, "in.manifest") for key in definitions],
                            "report": [exposure(key, "evidence", "result") for key in definitions]}}}


def post_once(server, monkeypatch, payload, expected):
    sent = []
    send = HTTPConnection.request

    def record(connection, method, path, body, headers):
        sent.append((connection.port, method, path, json.loads(body)))
        return send(connection, method, path, body, headers)

    with monkeypatch.context() as window:
        window.setattr(HTTPConnection, "request", record)
        status, _, data = request(server, "POST", "/api/command", payload)
    assert sent == [(server.server_port, "POST", "/api/command", payload)]
    receipt = json.loads(data)
    assert status == expected, receipt
    return receipt


def objects(database):
    with closing(sqlite3.connect(database)) as connection:
        return connection.execute("SELECT id, kind, revision, body FROM objects ORDER BY id").fetchall()


def adopt_report(server, root, definition, manifest):
    file = command(server, "file.reference", {"owner": root, "path": str(manifest)})["refs"]["file"]
    capture = command(server, "source.capture", {"file": file})["refs"]["capture"]
    manifest.write_text('{"values":[999]}', encoding="utf-8")
    reader = publish(server, capture_nodes.capture_definition(
        installed_code(server.runtime, root, capture_nodes), "text"))
    decoder = publish(server, node_library.node_definition(
        installed_code(server.runtime, root, node_library), "decode_json"))
    command(server, "graph.edit", {"composition": root,
        "expected_revision": inspect(server, root)["body"]["graph_revision"], "edits": [
            {"kind": "adopt", "child": "workflow", "definition": definition},
            add("read", reader, {"capture": {"kind": "capture", "value": capture}}), add("decode", decoder),
            binding(("read", "value"), ("decode", "input")),
            binding(("decode", "value"), ("workflow", "manifest"))]})
    return capture, reader, decoder


def test_refuse_two_unconditional_report_sources(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    providers = {key: ReportProvider("fixture." + key, "v1") for key in ("a", "b")}
    operations = {key: ExternalOperation(provider, "sum") for key, provider in providers.items()}
    monkeypatch.setattr(host, "open_workspace", partial(open_workspace, capabilities=operations))
    with serving(workspace) as server:
        database = server.runtime.workspace.database
        root = command(server, "composition.create", {"name": "Reports"})["refs"]["composition"]
        code = installed_code(server.runtime, root, external_nodes)
        bodies = {key: external_nodes.external_definition(code, operation, key)
                  for key, operation in operations.items()}
        definitions = {key: publish(server, body) for key, body in bodies.items()}
        workflow = command(server, "graph.edit", {"composition": root,
            "expected_revision": inspect(server, root)["body"]["graph_revision"],
            "edits": [add("workflow", definitions["a"])]})["refs"]["workflow"]
        before = inspect(server, root)
        original = objects(database)
        body = report_body(definitions, ports(bodies["a"])["evidence"]["type"])
        bad = {"id": "publish-report", "op": "definition.put", "args": {"body": body}}
        rejected = post_once(server, monkeypatch, bad, 400)
        assert rejected["disposition"] == "rejected" and rejected["refs"] == {}
        assert rejected["error"]["code"] == "invalid_declaration"
        assert inspect(server, root) == before and objects(database) == original
        assert not any(provider.invocations for provider in providers.values())

    with serving(workspace) as server:
        assert post_once(server, monkeypatch, bad, 400) == rejected
        corrected = deepcopy(bad)
        corrected["args"]["body"]["implementation"]["exposed"]["report"].pop()
        conflict = post_once(server, monkeypatch, corrected, 409)
        assert conflict["disposition"] == "rejected" and conflict["error"]["code"] == "command_conflict"
        assert inspect(server, root) == before and objects(database) == original
        corrected["id"] = "publish-one-source"
        accepted = post_once(server, monkeypatch, corrected, 200)
        ref = accepted["refs"]["definition"]
        definition = {"ref": ref, "revision": inspect(server, ref)["revision"]}
        manifest = tmp_path / "manifest.json"
        data = b'{"values":[7,11]}'
        manifest.write_bytes(data)
        capture, reader, decoder = adopt_report(server, root, definition, manifest)
        current = inspect(server, workflow)["body"]
        assert current["definition"] == definition
        assert api(server, path="/api/telemetry")["executions"] == []
        assert not any(provider.invocations for provider in providers.values())
        run = {"id": "run-once", "op": "execution.submit", "args": {
            "target": {"node": workflow, "port": "run"}, "expected_definition": definition["revision"],
            "inputs": {}, "parent": None}}
        first = post_once(server, monkeypatch, run, 200)
        parent = first["refs"]["execution"]
        history = api(server, path="/api/telemetry")["executions"]
        assert len(history) == 2
        child, = [row["ref"] for row in history if row["parent"] is not None]
        execution, routed = inspect(server, parent), inspect(server, child)
        result, action = execution["body"], routed["body"]
        assert result["status"] == action["status"] == "succeeded"
        assert result["definition"] == definition and action["definition"] == definitions["a"]
        assert action["target"] == {"node": current["children"]["a"], "port": "run"}
        assert action["parent"] == {"execution": parent, "edge": "produce", "iteration": 0}
        assert result["closure"] == action["closure"]
        closure = inspect(server, result["closure"])
        nodes = closure["body"]["nodes"]
        assert nodes[workflow["object"]]["definition"] == corrected["args"]["body"]
        for key, node in current["children"].items():
            assert nodes[node["object"]]["instance"]["definition"] == definitions[key]
            assert nodes[node["object"]]["definition"] == bodies[key]
        digest = sha256(data).hexdigest()
        observed = {"value": {"kind": "json", "value": {"values": [7, 11]}}, "sources": [
            {"kind": "capture", "ref": capture, "revision": digest, "sha256": digest, "encoding": "utf-8"},
            {"kind": "definition", **reader}, {"kind": "definition", **decoder}]}
        assert result["inputs"] == {"manifest": observed}
        assert action["inputs"]["in.manifest"] == observed
        identity = {"provider_id": "fixture.a", "operation_id": "sum", "invocation_id": child["object"]}
        sent = {**identity, "expected_revision": "v1", "inputs": {"manifest": observed}, "preconditions": {}}
        assert providers["a"].invocations == [sent] and not providers["b"].invocations
        report = result["outputs"]["report"]
        assert report["value"] == action["outputs"]["evidence"]["value"]
        assert report["sources"] == [*observed["sources"], {"kind": "definition", **definitions["a"]},
                                     {"kind": "definition", **definition}]
        assert report["value"]["value"]["request"] == sent
        assert report["value"]["value"]["native"] == {**identity, "status": "succeeded", "error": None,
            "revision": "result-1", "handle": None,
            "outputs": {"total": {"value": {"kind": "json", "value": 18}, "sources": []}}}

    with closing(sqlite3.connect(database)) as connection:
        assert connection.execute("SELECT parent, edge, iteration, child FROM slots").fetchall() == [
            (parent["object"], "produce", 0, child["object"])]
        assert connection.execute("SELECT count(*) FROM executions").fetchone() == (2,)
        for receipt in (rejected, accepted, first):
            row = connection.execute("SELECT body FROM receipts WHERE id=?", (receipt["command_id"],)).fetchone()
            assert json.loads(row[0]) == receipt
    ledger = durable_rows(database)
    with serving(workspace) as server:
        assert post_once(server, monkeypatch, run, 200) == first
        assert post_once(server, monkeypatch, bad, 400) == rejected
        assert api(server, path="/api/telemetry")["executions"] == history
        for snapshot in (execution, routed, closure):
            assert inspect(server, snapshot["ref"]) == snapshot
        assert api(server, "POST", "/api/read", {"kind": "execution_output", "execution": parent,
                                                  "port": "report"}) == report
    assert durable_rows(database) == ledger
    assert providers["a"].invocations == [sent] and not providers["b"].invocations


@pytest.fixture
def alternatives(server):
    root = command(server, "composition.create", {"name": "Select"})["refs"]["composition"]
    code = retain(server, root, "choices.py", '''
def execute(context, inputs):
    return {"choice": {"kind": "json", "value": True},
            "left": {"kind": "text", "value": "first"},
            "right": {"kind": "text", "value": "second"}}
''')
    source = publish(server, leaf(code, [port("choice", schema=JSON), port("left"), port("right")]))
    body = {"ports": [port("report"), port("first"), port("second")], "defaults": {},
            "state": EMPTY_STATE, "execution": {"behavior": "pure", "effects": []},
            "implementation": {"kind": "composition", "children": [add("options", source)["child"]],
                "bindings": [], "actions": [], "exposed": {
                    "first": [exposure("options", "left")], "second": [exposure("options", "right")]}}}
    return root, body


def choice(value):
    return {"source": {"child": "options", "port": "choice"}, "equals": value}


@pytest.mark.parametrize("entries", [
    [exposure("options", "left")] * 2,
    [exposure("options", "left", "result"), exposure("options", "right", gate=choice(False)),
     exposure("options", "right")],
])
def test_count_unconditional_entries_not_distinct_endpoints(server, alternatives, entries):
    _, body = alternatives
    body["implementation"]["exposed"]["report"] = entries
    refusal = command(server, "definition.put", {"body": body}, expected=400)
    assert refusal["error"]["code"] == "invalid_declaration"


@pytest.mark.parametrize("left, right, expected", [
    (False, True, "second"), (False, False, None), (True, True, None),
    (None, False, "first"), (None, True, None),
])
def test_gates_select_at_evaluation_only(server, alternatives, left, right, expected):
    root, body = alternatives
    body["implementation"]["exposed"]["report"] = [
        exposure("options", "left", gate=None if left is None else choice(left)),
        exposure("options", "right", gate=choice(right))]
    definition = publish(server, body)
    node = command(server, "graph.edit", {"composition": root,
        "expected_revision": inspect(server, root)["body"]["graph_revision"],
        "edits": [add("select", definition)]})["refs"]["select"]
    result = api(server, "POST", "/api/evaluate", {"port": {"node": node, "port": "report"}, "frame": None},
                 expected=400 if expected is None else 200)
    if expected is None:
        assert result["error"]["code"] == "invalid_result"
    else:
        assert result["value"] == {"kind": "text", "value": expected}
