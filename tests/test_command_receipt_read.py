"""Recover a local decision by ID, without replaying the original command."""

from contextlib import closing, contextmanager
import json
import sqlite3
from types import SimpleNamespace

import pytest

from plaina.api import ApiError, INTERFACE_SHA256, require_capabilities
from plaina.external_operations import ExternalOperation
from plaina.run_history import RunHistory
from plaina.runtime import open_workspace
from test_external_nodes import Provider, node, text
from test_host import api, command, serving
from test_run_history import durable_rows
from test_runtime import page


class PendingProvider(Provider):
    def invoke(self, request):
        self.calls.append(request)
        return self.observation(request, "accepted")


@contextmanager
def recovery_host(path):
    posts = []
    with serving(path) as server:
        class ObservedHandler(server.RequestHandlerClass):
            def do_POST(self):
                posts.append(self.path)
                super().do_POST()

        server.RequestHandlerClass = ObservedHandler
        yield server
    assert posts and set(posts) == {"/api/read"}


def lookup(workspace, command_id):
    return {"kind": "command_receipt", "workspace": workspace, "command_id": command_id}


def observation(workspace, command_id, receipt):
    value = {"workspace": workspace, "command_id": command_id, "receipt": receipt}
    return {"value": {"kind": "json", "value": value}, "sources": []}


def test_read_pending_receipt_after_reopen(tmp_path):
    provider = PendingProvider()
    operation = ExternalOperation(provider, "transform")
    command_id = "report-pending-1"
    with open_workspace(tmp_path, capabilities={"tool": operation}) as runtime:
        workspace = runtime.workspace.id
        database = runtime.workspace.database
        placed, definition = node(runtime, page(runtime), operation)
        runtime.invoke({"id": command_id, "op": "execution.submit", "args": {
            "target": {"node": placed, "port": "run"}, "expected_definition": definition["revision"],
            "inputs": {"in.text": text("private report input")}, "parent": None}})
    assert len(provider.calls) == 1 and provider.reads == provider.cancels == []
    before = durable_rows(database)
    for _ in range(2):
        with recovery_host(tmp_path) as server:
            result = api(server, "POST", "/api/read", lookup(workspace, command_id))
            receipt = result["value"]["value"]["receipt"]
            assert receipt["disposition"] == "accepted"
            execution = receipt["refs"]["execution"]
            evidence = api(server, "POST", "/api/read", {
                "kind": "execution_output", "execution": execution, "port": "evidence"})
            native = evidence["value"]["value"]["native"]
            assert native["status"] == "accepted"
            assert native["handle"] == {"job": "job-1"}

        with closing(sqlite3.connect(database)) as connection:
            [(body,)] = connection.execute("SELECT body FROM receipts WHERE id=?", (command_id,))
            [(execution_id,)] = connection.execute("SELECT id FROM executions")
        stored = json.loads(body)
        assert execution == {"workspace": workspace, "object": execution_id}
        assert stored["refs"] == {"execution": execution}
        assert result == observation(workspace, command_id, {
            "command_id": command_id, "disposition": "accepted", "refs": stored["refs"],
            "cursor": stored["cursor"], "error_code": None})
        assert durable_rows(database) == before
        assert len(provider.calls) == 1 and provider.reads == provider.cancels == []


def test_no_receipt_is_not_a_rejection(tmp_path):
    command_id = " declined "
    with serving(tmp_path) as server:
        workspace = api(server, path="/api/snapshot")["workspace"]
        database = server.runtime.workspace.database
        command(server, "object.rename", {
            "target": {"workspace": workspace, "object": "missing"},
            "name": "private name", "expected_revision": "v1"}, command_id, expected=404)
    before = durable_rows(database)
    with closing(sqlite3.connect(database)) as connection:
        [(stored_id, body)] = connection.execute("SELECT id, body FROM receipts")
        assert stored_id == command_id
        assert connection.execute("SELECT count(*) FROM executions").fetchone() == (0,)
    stored = json.loads(body)
    assert stored["error"]["message"]
    with recovery_host(tmp_path) as server:
        request = lookup(workspace, command_id)
        result = api(server, "POST", "/api/read", request)
        assert result == observation(workspace, command_id, {
            "command_id": command_id, "disposition": "rejected", "refs": {},
            "cursor": stored["cursor"], "error_code": "missing_reference"})
        for absent in ("never-issued", command_id.strip()):
            assert api(server, "POST", "/api/read", lookup(workspace, absent)) == observation(
                workspace, absent, None)
        foreign = api(server, "POST", "/api/read", lookup("foreign", command_id), expected=404)
        assert foreign["error"]["code"] == "missing_reference"
        for malformed in (lookup(workspace, ""), lookup(workspace, 7), lookup(None, command_id),
                          {"kind": "command_receipt", "workspace": workspace},
                          {**request, "args": {}}):
            failure = api(server, "POST", "/api/read", malformed, expected=400)
            assert failure["error"]["code"] == "invalid_command"
    assert durable_rows(database) == before


def test_lookup_is_a_single_scoped_read_with_detached_refs(tmp_path, monkeypatch):
    lookups = []
    original = RunHistory.receipt

    def record_lookup(history, command_id):
        lookups.append(command_id)
        return original(history, command_id)

    with open_workspace(tmp_path) as runtime:
        created = runtime.invoke({"id": "setup", "op": "composition.create", "args": {"name": "Page"}})
        monkeypatch.setattr(RunHistory, "receipt", record_lookup)
        request = lookup(runtime.workspace.id, "setup")
        assert runtime.read(lookup("foreign", "setup"))["error"]["code"] == "missing_reference"
        assert lookups == []
        first = runtime.read(request)["value"]["value"]["receipt"]
        assert lookups == ["setup"]
        first["refs"]["composition"]["object"] = "changed"
        assert runtime.read(request)["value"]["value"]["receipt"]["refs"] == created["refs"]
        assert lookups == ["setup", "setup"]


def test_receipt_read_requires_the_new_interface(tmp_path):
    prior = "6bbbc95be96147468da69d84be0cb0e14d5e25c8fa0379177d1a1191753c8df2"
    with open_workspace(tmp_path) as runtime:
        current = require_capabilities(runtime, INTERFACE_SHA256)
        assert require_capabilities(runtime, prior) == current
        old_host = SimpleNamespace(describe=lambda: {**current, "interface_sha256": prior})
        with pytest.raises(ApiError) as error:
            require_capabilities(old_host, INTERFACE_SHA256)
        assert error.value.error["code"] == "invalid_version"
