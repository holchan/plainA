"""Named roots through loopback HTTP and an installed, capability-bound Runtime."""

from contextlib import closing
from copy import deepcopy
import hashlib
from http.client import HTTPConnection
import json
from pathlib import Path
import sqlite3

from plaina import capture_nodes, external_nodes, node_library, text
from plaina.api import INTERFACE_SHA256, require_capabilities
from plaina.definitions import text_definition
from plaina.external_operations import ExternalOperation
from plaina.run_history import RunHistory
from plaina.runtime import open_workspace
from test_host import api, command, inspect, serving
from test_run_history import durable_rows
from test_runtime import JSON, add, binding, command as invoke, edit, put


RECEIPT_PIN = "309acdcc405f5bee0d0368679ba35f2f56acbbd718259024d3ed87d3d581e416"
REPORT = {"name": "Report", "entry_action": "build"}
BUILD = {"id": "build", "direction": "in", "mode": "action",
         "type": {"type": "null"}, "cardinality": "one"}


def route(child):
    return {"kind": "route", "route": {"edge": "produce", "gate": None,
        "source": {"child": "$entry", "port": "build"}, "target": {"child": child, "port": "run"}}}


def build(root, definition):
    return {"target": {"node": root, "port": "build"}, "expected_definition": definition["revision"],
            "inputs": {}, "parent": None}


def installed_code(runtime, root, module):
    path = Path(module.__file__).resolve()
    source = Path(__file__).resolve().parents[1] / "src/plaina" / path.name
    artifact = runtime.describe()["artifact_sha256"]
    assert artifact and path != source, "Run against a scratch-installed candidate wheel"
    assert path.read_bytes() == source.read_bytes()
    file = invoke(runtime, "file.reference", {"owner": root, "path": str(path)})["refs"]["file"]
    capture = invoke(runtime, "source.capture", {"file": file})["refs"]["capture"]
    return {"source": capture, "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
            "artifact_sha256": artifact, "entrypoint": "unused"}


def stored(database, snapshot):
    with closing(sqlite3.connect(database)) as connection:
        [(revision, body)] = connection.execute("SELECT revision, body FROM objects WHERE id=?",
                                                (snapshot["ref"]["object"],))
    assert (revision, json.loads(body)) == (snapshot["revision"], snapshot["body"])


def test_creation_is_opt_in_and_malformed_commands_never_register(tmp_path):
    with serving(tmp_path) as server:
        description = api(server)
        assert description["capabilities"]["composition_entry_action"] is True
        assert description["interface_sha256"] == INTERFACE_SHA256 != RECEIPT_PIN
        assert require_capabilities(server.runtime, RECEIPT_PIN, ["composition.create"]) == description
        database = server.runtime.workspace.database
        before = durable_rows(database)
        for args in ({"name": "Report", "entry_action": ""}, {**REPORT, "entry_action": None},
                     {**REPORT, "entry_action": ["build"]}, {**REPORT, "routes": []},
                     {"entry_action": "build"}):
            error = command(server, "composition.create", args, "create", expected=400)
            assert error["error"]["code"] == "invalid_command"
            assert durable_rows(database) == before
        ref = command(server, "composition.create", {"name": "Page"}, "create")["refs"]["composition"]
        definition = inspect(server, ref)["body"]["definition"]
        assert inspect(server, definition["ref"])["body"]["ports"] == []
        rejected = command(server, "execution.submit", build(ref, definition), expected=400)
        assert rejected["error"]["code"] == "missing_port"
        assert api(server, path="/api/telemetry")["executions"] == []


def test_route_one_explicit_root_after_reopen(tmp_path, monkeypatch):
    with serving(tmp_path) as server:
        root = command(server, "composition.create", REPORT, "create")["refs"]["composition"]
        initial = inspect(server, root)["body"]
        assert initial["owner"] is None and initial["name"] == "Report"
        assert initial["graph"] == {"kind": "composition", "children": [], "actions": [],
                                    "bindings": [], "exposed": {}}
        assert inspect(server, initial["definition"]["ref"])["body"]["ports"] == [BUILD]
        code = installed_code(server.runtime, root, text)
        leaf = text_definition(code)
        ref = command(server, "definition.put", {"body": leaf})["refs"]["definition"]
        definition = {"ref": ref, "revision": inspect(server, ref)["revision"]}
        edits = [add("title", definition, initial={"text": "Report title"}),
                 add("draft", definition, initial={"text": "Do not run"}), route("title")]
        change = {"composition": root, "expected_revision": initial["graph_revision"], "edits": edits}
        refs = command(server, "graph.edit", change, "wire")["refs"]
        title = refs["title"]
        current = inspect(server, root)["body"]
        assert current["graph_revision"] != initial["graph_revision"]
        assert current["children"] == {"title": title, "draft": refs["draft"]}
        assert command(server, "graph.edit", change, "stale-edit", 409)["error"]["code"] == "conflict"
        args = build(root, current["definition"])
        stale = command(server, "execution.submit", build(root, initial["definition"]), "stale", 409)
        assert stale["error"]["code"] == "conflict"
        other = {**args, "target": {"node": root, "port": "run"}}
        assert command(server, "execution.submit", other, "other", 400)["error"]["code"] == "missing_port"
        database = server.runtime.workspace.database
        with closing(sqlite3.connect(database)) as connection:
            assert connection.execute("SELECT count(*) FROM executions").fetchone() == (0,)
            assert connection.execute("SELECT count(*) FROM slots").fetchone() == (0,)
            assert connection.execute("SELECT sha256, artifact, source FROM code").fetchall() == [
                (code["sha256"], code["artifact_sha256"], Path(text.__file__).read_bytes())]

    with serving(tmp_path) as server:
        assert inspect(server, root)["body"] == current
        trace = []
        send = HTTPConnection.request

        def record(connection, method, path, body=None, *args, **kwargs):
            trace.append((connection.port, method, path, body))
            return send(connection, method, path, body, *args, **kwargs)

        with monkeypatch.context() as window:
            window.setattr(HTTPConnection, "request", record)
            first = command(server, "execution.submit", args, "build-1")
            duplicate = command(server, "execution.submit", args, "build-1")
            history = api(server, path="/api/telemetry")["executions"]
        assert [entry[:3] for entry in trace] == [(server.server_port, "POST", "/api/command")] * 2 + [
            (server.server_port, "GET", "/api/telemetry")]
        assert trace[0][3] == trace[1][3]
        assert first == duplicate and first["disposition"] == "accepted"
        parent = first["refs"]["execution"]
        assert len(history) == 2
        [root_record] = [record for record in history if record["parent"] is None]
        [child_record] = [record for record in history if record["parent"] is not None]
        assert root_record["command_id"] == "build-1" and root_record["ref"] == parent
        child = child_record["ref"]
        slot = {"execution": parent, "edge": "produce", "iteration": 0}
        execution = inspect(server, parent)
        routed = inspect(server, child)
        closure = inspect(server, execution["body"]["closure"])
        for snapshot in (execution, routed, closure):
            stored(database, snapshot)
        for snapshot, record, target, declared, owner in (
                (execution, root_record, args["target"], current["definition"], None),
                (routed, child_record, {"node": title, "port": "run"}, definition, slot)):
            body = snapshot["body"]
            assert record["revision"] == snapshot["revision"]
            assert body["target"] == record["target"] == target
            assert body["parent"] == record["parent"] == owner
            assert body["definition"] == record["definition"] == declared
            assert body["status"] == "succeeded" and body["dispatch"] == "not_dispatched"
            assert body["inputs"] == {} and body["closure"] == closure["ref"]
        assert execution["body"]["outputs"] == {}
        assert routed["body"]["outputs"] == {"value": {
            "value": {"kind": "text", "value": "Report title"}, "sources": [
                {"kind": "state", "ref": title, "revision": "s0"}, {"kind": "definition", **definition}]}}
        nodes = closure["body"]["nodes"]
        assert set(nodes) == {root["object"], title["object"], refs["draft"]["object"]}
        captured = nodes[root["object"]]
        assert captured["instance"]["definition"] == current["definition"]
        assert captured["instance"]["children"] == current["children"]
        assert captured["definition"]["ports"] == [BUILD]
        assert captured["definition"]["implementation"] == current["graph"]
        assert current["graph"]["actions"] == [route("title")["route"]]
        assert nodes[title["object"]]["definition"] == leaf
        with closing(sqlite3.connect(database)) as connection:
            assert connection.execute("SELECT count(*) FROM executions").fetchone() == (2,)
            assert connection.execute("SELECT parent, edge, iteration, child FROM slots").fetchall() == [
                (parent["object"], "produce", 0, child["object"])]
            [(receipt,)] = connection.execute("SELECT body FROM receipts WHERE id='build-1'")
            assert json.loads(receipt) == first

    before = durable_rows(database)
    with serving(tmp_path) as server:
        require_capabilities(server.runtime, RECEIPT_PIN)
        lookup = {"kind": "command_receipt", "workspace": root["workspace"], "command_id": "build-1"}
        recovered = api(server, "POST", "/api/read", lookup)["value"]["value"]["receipt"]
        assert recovered == {"command_id": "build-1", "disposition": "accepted", "refs": {"execution": parent},
                             "cursor": first["cursor"], "error_code": None}
        assert inspect(server, child) == routed
    assert durable_rows(database) == before


class ReportProvider:
    def __init__(self, name, revision):
        self.name = name
        self.revision = revision
        self.invocations = []
        self.inspections = []
        self.cancels = []

    def describe(self, operation_id):
        assert operation_id == "sum"
        return {"provider_id": self.name, "operation_id": "sum", "revision": self.revision,
                "inputs": {"manifest": JSON}, "outputs": {"total": JSON},
                "preconditions": {"type": "object", "additionalProperties": False},
                "execution": {"behavior": "explicit", "effects": ["local_commit"]},
                "capabilities": {"inspect": True, "cancel": True}}

    def invoke(self, request):
        self.invocations.append(deepcopy(request))
        values = request["inputs"]["manifest"]["value"]["value"]["values"]
        return {"provider_id": self.name, "operation_id": "sum", "invocation_id": request["invocation_id"],
                "revision": "result-1", "handle": None, "status": "succeeded", "error": None,
                "outputs": {"total": {"value": {"kind": "json", "value": sum(values)}, "sources": []}}}

    def inspect(self, request):
        self.inspections.append(request)

    def cancel(self, request):
        self.cancels.append(request)


def test_adopt_provider_between_deliberate_builds(tmp_path):
    workspace = tmp_path / "workspace"
    manifest = tmp_path / "manifest.json"
    original = b'{"values":[3,5,11]}\n'
    manifest.write_bytes(original)
    digest = hashlib.sha256(original).hexdigest()
    providers = {"first": ReportProvider("fixture.first", "v1"),
                 "second": ReportProvider("fixture.second", "v2")}
    operations = {key: ExternalOperation(provider, "sum") for key, provider in providers.items()}
    with open_workspace(workspace, capabilities=operations) as runtime:
        root = invoke(runtime, "composition.create", REPORT)["refs"]["composition"]
        file = invoke(runtime, "file.reference", {"owner": root, "path": str(manifest)})["refs"]["file"]
        capture = invoke(runtime, "source.capture", {"file": file})["refs"]["capture"]
        manifest.write_bytes(b'{"values":[999]}')
        reader = put(runtime, capture_nodes.capture_definition(installed_code(runtime, root, capture_nodes), "text"))
        decoder = put(runtime, node_library.node_definition(installed_code(runtime, root, node_library), "decode_json"))
        code = installed_code(runtime, root, external_nodes)
        definitions = {key: put(runtime, external_nodes.external_definition(code, operation, key))
                       for key, operation in operations.items()}
        wires = [binding(("read", "value"), ("decode", "input")),
                 binding(("decode", "value"), ("report", "in.manifest"))]
        refs = edit(runtime, root, [
            add("read", reader, {"capture": {"kind": "capture", "value": capture}}), add("decode", decoder),
            add("report", definitions["first"], {"preconditions": {"kind": "json", "value": {}}}),
            *wires, route("report")])["refs"]
        preview = {"node": refs["decode"], "port": "value"}
        observed = {"value": {"kind": "json", "value": {"values": [3, 5, 11]}}, "sources": [
            {"kind": "capture", "ref": capture, "revision": digest, "sha256": digest, "encoding": "utf-8"},
            {"kind": "definition", **reader}, {"kind": "definition", **decoder}]}
        assert runtime.evaluate(preview) == observed
        assert RunHistory(runtime.workspace).page()["records"] == []
        assert all(not provider.invocations for provider in providers.values())
        database = runtime.workspace.database

    snapshots = []
    with open_workspace(workspace, capabilities=operations) as runtime:
        history = RunHistory(runtime.workspace)
        assert history.page()["records"] == []
        for index, key in enumerate(("first", "second")):
            if key == "second":
                edit(runtime, root, [{"kind": "adopt", "child": "report", "definition": definitions[key]}])
            current = runtime.inspect(root)["body"]
            assert current["children"]["report"] == refs["report"]
            assert runtime.evaluate(preview) == observed
            assert len(history.page()["records"]) == 2 * index
            assert [len(provider.invocations) for provider in providers.values()] == [index, 0]
            receipt = invoke(runtime, "execution.submit", build(root, current["definition"]), "build-" + key)
            parent = receipt["refs"]["execution"]
            execution = runtime.inspect(parent)
            assert execution["body"]["status"] == "succeeded", execution
            assert execution["body"]["dispatch"] == "not_dispatched"
            [record] = history.page(parent=parent)["records"]
            child = runtime.inspect(record["ref"])
            body = child["body"]
            assert body["target"] == {"node": refs["report"], "port": "run"}
            assert body["parent"] == {"execution": parent, "edge": "produce", "iteration": 0}
            assert body["definition"] == definitions[key]
            assert body["dispatch"] == "observed" and body["status"] == "succeeded"
            assert body["closure"] == execution["body"]["closure"]
            closure = runtime.inspect(body["closure"])
            nodes = closure["body"]["nodes"]
            graph = nodes[root["object"]]["definition"]["implementation"]
            assert graph == current["graph"]
            assert graph["actions"] == [route("report")["route"]]
            assert graph["bindings"] == [wire["binding"] for wire in wires]
            assert nodes[root["object"]]["instance"]["definition"] == current["definition"]
            captured = nodes[refs["report"]["object"]]
            assert captured["instance"]["definition"] == definitions[key]
            assert captured["definition"]["implementation"]["code"] == {**code, "entrypoint": "execute_invoke"}
            provider = providers[key]
            selected = {"capability": key, "description": provider.describe("sum")}
            assert body["inputs"] == {"in.manifest": observed,
                "binding": {"value": {"kind": "json", "value": selected}, "sources": []},
                "preconditions": {"value": {"kind": "json", "value": {}}, "sources": []}}
            identity = {"invocation_id": child["ref"]["object"], "provider_id": provider.name, "operation_id": "sum"}
            request = {**identity, "expected_revision": provider.revision, "preconditions": {},
                       "inputs": {"manifest": observed}}
            assert provider.invocations == [request]
            native = {**identity, "status": "succeeded", "revision": "result-1", "handle": None, "error": None,
                      "outputs": {"total": {"value": {"kind": "json", "value": 19}, "sources": []}}}
            evidence = {"contract": "plaina.external-operation/1", "request": request,
                        "dispatch": "observed", "native": native, "error": None}
            assert body["outputs"]["evidence"] == {"value": {"kind": "json", "value": evidence},
                "sources": [*observed["sources"], {"kind": "definition", **definitions[key]}]}
            snapshots.append((execution, child, closure))

    first, second = snapshots
    assert first[0]["body"]["definition"] != second[0]["body"]["definition"]
    assert first[1]["ref"] != second[1]["ref"] and first[2]["ref"] != second[2]["ref"]
    before = durable_rows(database)
    with serving(workspace) as server:
        assert len(api(server, path="/api/telemetry")["executions"]) == 4
        for execution, child, closure in snapshots:
            for snapshot in (execution, child, closure):
                stored(database, snapshot)
                reopened = inspect(server, snapshot["ref"])
                assert reopened["body"] == snapshot["body"] and reopened["revision"] == snapshot["revision"]
            saved = api(server, "POST", "/api/read", {
                "kind": "execution_output", "execution": child["ref"], "port": "evidence"})
            assert saved == child["body"]["outputs"]["evidence"]
    assert durable_rows(database) == before
    for provider in providers.values():
        assert len(provider.invocations) == 1
        assert provider.inspections == provider.cancels == []
