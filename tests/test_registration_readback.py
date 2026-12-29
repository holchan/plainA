"""Recover a registration across installed host restarts, without repeating it."""

from contextlib import closing, contextmanager
import json
import os
import sqlite3

import pytest

from plaina.api import ApiError
from plaina.capture_nodes import capture_definition
from plaina.receipt_selection import execute_registration, registration_readback_definition
from test_capture_nodes import Trace, installed_code, request
from test_file_reference_action import output, path_input, register_node, registrations, submit, traffic
from test_host import api, inspect, serving
from test_run_history import durable_rows
from test_runtime import add, binding, command, edit, put


def interrupted_workflow(directory, monkeypatch, *, rejected=False):
    manifest = directory / "manifest.json"
    manifest.write_bytes(b'"first version"')
    locator = str(directory) + os.sep + "." + os.sep + manifest.name
    with serving(directory / "workspace") as server:
        runtime = server.runtime
        root, register = register_node(server)
        invoke, handle = runtime.invoke, runtime.sources.handle

        def lose_reply(message):
            receipt = invoke(message)
            if message["op"] == "file.reference":
                raise ConnectionError("lost delegated reply after commit")
            return receipt

        def malformed_result(operation, args, *, operation_id):
            result = handle(operation, args, operation_id=operation_id)
            if operation == "file.reference":
                return {"file": {**result["file"], "unexpected": True}}
            return result

        with monkeypatch.context() as fault:
            if rejected:
                fault.setattr(runtime.sources, "handle", malformed_result)
            else:
                fault.setattr(runtime, "invoke", lose_reply)
            submission = request(runtime, register, "register-report", path_input(locator))
            execution = submit(server, submission)["refs"]["execution"]
        action = inspect(server, execution)["body"]
        assert action["inputs"]["path"]["value"] == path_input(locator)["path"]
        assert action["target"] == {"node": register, "port": "run"}
        assert (action["status"], action["dispatch"], action["outputs"]) == ("interrupted", "unknown", None)
        assert action["error"]["code"] == "dispatch_unknown"
        decoy = command(runtime, "file.reference", {"owner": root, "path": str(manifest)})["refs"]
        reader = put(runtime, registration_readback_definition(
            installed_code(runtime, root, "plaina.receipt_selection")))
        capture = put(runtime, capture_definition(installed_code(runtime, root, "plaina.capture_nodes"), "capture"))
        nodes = edit(runtime, root, [
            add("recover", reader, {"execution": {"kind": "json", "value": execution}}),
            add("capture", capture), binding(("recover", "request"), ("capture", "request")),
        ])["refs"]
        with closing(sqlite3.connect(runtime.workspace.database)) as database:
            row = database.execute("SELECT refs FROM source_results WHERE operation_id = ?",
                                   ("reference:" + execution["object"],)).fetchone()
            original = json.loads(row[0])
        assert original != decoy
        assert inspect(server, original["file"])["body"]["owner"] == register
        assert inspect(server, decoy["file"])["body"]["owner"] == root
    return execution, action, nodes, original, decoy


def preview(server, reader, port, expected=200):
    return api(server, "POST", "/api/evaluate", {
        "port": {"node": reader, "port": port}, "frame": None}, expected)


@contextmanager
def recovered(directory, monkeypatch, commands, disposition):
    execution, action, nodes, original, decoy = interrupted_workflow(
        directory, monkeypatch, rejected=disposition == "rejected")
    manifest = directory / "manifest.json"
    manifest.unlink()
    commands.clear()
    with serving(directory / "workspace") as server:
        runtime = server.runtime
        trace = Trace(runtime, monkeypatch)
        before = durable_rows(runtime.workspace.database)
        reader = nodes["recover"]
        command_id = "reference:" + execution["object"]
        report = preview(server, reader, "value")["value"]["value"]
        assert report == {"execution": execution, "target": action["target"], "definition": action["definition"],
                          "status": "interrupted", "dispatch": "unknown", "command_id": command_id,
                          "inner_disposition": disposition, "registration": "registered"}
        decision = preview(server, reader, "decision")["value"]["value"]
        assert decision["command_id"] == command_id and decision["receipt"]["disposition"] == disposition
        if disposition == "rejected":
            assert decision["receipt"]["error_code"] and decision["receipt"]["refs"] == {}
        else:
            assert decision["receipt"]["refs"] == original
        assert preview(server, reader, "ready")["value"] == {"kind": "json", "value": True}
        wire = preview(server, reader, "request")
        assert wire["value"] == {"kind": "json", "value": original}
        assert {"kind": "definition", **action["definition"]} in wire["sources"]
        assert trace.paths == [] and trace.source_reads == [] and commands == []
        assert [query for query, _ in trace.reads] == [
            {"kind": "command_receipt", "workspace": execution["workspace"], "command_id": command_id}] * 4
        assert durable_rows(runtime.workspace.database) == before
        assert dict(registrations(server, manifest)) == {original["file"]["object"]: 0, decoy["file"]["object"]: 0}
        assert inspect(server, execution)["body"] == action
        yield server, trace, nodes, execution, action, original, decoy


def test_recover_committed_registration(tmp_path, monkeypatch, traffic):
    with recovered(tmp_path, monkeypatch, traffic, "accepted") as recovery:
        server, trace, nodes, execution, action, original, decoy = recovery
        manifest = tmp_path / "manifest.json"
        manifest.write_bytes(b'"deliberately captured"')
        capture = request(server.runtime, nodes["capture"], "capture-report")
        result = submit(server, capture)
        assert traffic == [capture] and trace.paths == [manifest.resolve()]
        assert trace.source_reads == [{"kind": "file_current", **original}]
        saved = output(server, result)["value"]
        assert inspect(server, saved)["body"]["file"] == original["file"]
        assert dict(registrations(server, manifest)) == {original["file"]["object"]: 1, decoy["file"]["object"]: 0}
        assert inspect(server, execution)["body"] == action
        manifest.unlink()
        retained = api(server, "POST", "/api/read", {"kind": "capture", "capture": saved})
        assert retained["value"] == {"kind": "text", "value": '"deliberately captured"'}


def test_rejected_receipt_with_verified_file(tmp_path, monkeypatch, traffic):
    with recovered(tmp_path, monkeypatch, traffic, "rejected"):
        assert traffic == []


def test_receipt_alone_never_releases_a_request(tmp_path, monkeypatch, traffic):
    execution, _, nodes, _, _ = interrupted_workflow(tmp_path, monkeypatch)
    traffic.clear()
    with serving(tmp_path / "workspace") as server:
        reader = nodes["recover"]
        trace = Trace(server.runtime, monkeypatch)
        with closing(sqlite3.connect(server.runtime.workspace.database)) as database, database:
            database.execute("DELETE FROM source_results WHERE operation_id = ?",
                             ("reference:" + execution["object"],))
        before = durable_rows(server.runtime.workspace.database)
        report = preview(server, reader, "value")["value"]["value"]
        assert report["inner_disposition"] == "accepted" and report["registration"] == "unknown"
        assert preview(server, reader, "ready")["value"]["value"] is False
        assert preview(server, reader, "request", 400)["error"]["code"] == "missing_port"
        assert durable_rows(server.runtime.workspace.database) == before
        assert traffic == [] and trace.paths == []


@pytest.mark.parametrize("damage, status, code", [
    ("fingerprint", 409, "command_conflict"), ("owner", 400, "integrity_error"),
    ("locator", 400, "integrity_error"), ("pin", 400, "integrity_error"),
    ("target", 400, "integrity_error"), ("observation", 400, "invalid_selection"),
])
def test_inconsistent_registration_has_no_wire(tmp_path, monkeypatch, traffic, damage, status, code):
    execution, action, nodes, original, _ = interrupted_workflow(tmp_path, monkeypatch)
    traffic.clear()
    with serving(tmp_path / "workspace") as server:
        trace = Trace(server.runtime, monkeypatch)
        file_id = original["file"]["object"]
        with closing(sqlite3.connect(server.runtime.workspace.database)) as database, database:
            if damage == "fingerprint":
                database.execute("UPDATE source_results SET fingerprint = ? WHERE operation_id = ?",
                                 ("0" * 64, "reference:" + execution["object"]))
            elif damage == "owner":
                database.execute("UPDATE source_files SET owner = ? WHERE id = ?",
                                 (json.dumps(nodes["capture"]), file_id))
            elif damage == "locator":
                database.execute("UPDATE source_files SET path = ? WHERE id = ?",
                                 (str(tmp_path / "another.json"), file_id))
            else:
                if damage == "pin":
                    action["definition"]["revision"] = "another-revision"
                elif damage == "target":
                    action["target"]["node"] = nodes["capture"]
                else:
                    action["inputs"]["path"]["sources"] = [{"kind": "capture"}]
                database.execute("UPDATE objects SET body = ? WHERE id = ?",
                                 (json.dumps(action).encode(), execution["object"]))
        before = durable_rows(server.runtime.workspace.database)
        assert preview(server, nodes["recover"], "request", status)["error"]["code"] == code
        assert durable_rows(server.runtime.workspace.database) == before
        assert traffic == [] and trace.paths == []


def test_no_path_override_before_lookup():
    payload = {"workspace": "workspace", "object": "execution", "path": "override"}
    with pytest.raises(ApiError) as failure:
        execute_registration(None, {"execution": {"value": {"kind": "json", "value": payload}, "sources": []}})
    assert failure.value.error["code"] == "invalid_selection"
