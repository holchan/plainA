"""Register a path and deliberately capture it through an installed loopback host."""

from contextlib import closing
from http.client import HTTPConnection
import json
import sqlite3
from types import SimpleNamespace

import pytest

from plaina.api import DispatchRefused
from plaina.capture_nodes import capture_definition
from plaina.definitions import text_definition
from plaina.runtime import Context
from plaina.saved_outputs import saved_output_definition
from plaina.sources import execute_reference, reference_definition
from test_capture_nodes import installed_code, request
from test_host import api, inspect, serving
from test_runtime import EMPTY_STATE, JSON, TEXT, add, binding, edit, page, port, put


def path_input(path):
    return {"path": {"kind": "text", "value": str(path)}}


def register_node(server):
    runtime = server.runtime
    root = page(runtime)
    code = installed_code(runtime, root, "plaina.sources")
    body = reference_definition(code)
    assert body["ports"] == [port("path", "in", TEXT), port("run", "in", action=True), port("value", schema=JSON)]
    assert body["execution"] == {"behavior": "explicit", "effects": ["local_commit"]}
    assert body["state"] == EMPTY_STATE and body["defaults"] == {}
    node = edit(runtime, root, [add("register", put(runtime, body))])["refs"]["register"]
    return root, node


@pytest.fixture
def traffic(monkeypatch):
    commands = []
    capabilities = []
    send = HTTPConnection.request
    resolve = Context.capability

    def observe(connection, method, url, body=None, *args, **kwargs):
        if url == "/api/command":
            commands.append(json.loads(body))
        return send(connection, method, url, body, *args, **kwargs)

    def capability(context, name):
        capabilities.append(name)
        return resolve(context, name)

    monkeypatch.setattr(HTTPConnection, "request", observe)
    monkeypatch.setattr(Context, "capability", capability)
    yield commands
    assert capabilities == []


def submit(server, command):
    receipt = api(server, "POST", "/api/command", command)
    assert receipt["disposition"] == "accepted"
    return receipt


def output(server, receipt):
    return api(server, "POST", "/api/read", {"kind": "execution_output",
               "execution": receipt["refs"]["execution"], "port": "value"})["value"]


def registrations(server, manifest):
    with closing(sqlite3.connect(server.runtime.workspace.database)) as database:
        return database.execute("""
            SELECT id, (SELECT count(*) FROM source_captures WHERE file_id = source_files.id)
            FROM source_files WHERE owned = 0 AND path = ?
        """, (str(manifest),)).fetchall()


def registered_file(server, receipt, manifest, owner):
    execution = receipt["refs"]["execution"]
    result = output(server, receipt)
    file = result["value"]["file"]
    assert result == {"kind": "json", "value": {"file": file}}
    body = inspect(server, file)["body"]
    assert body["kind"] == "file" and body["owned"] is False
    assert body["owner"] == owner and body["path"] == str(manifest)
    assert registrations(server, manifest) == [(file["object"], 0)]
    with closing(sqlite3.connect(server.runtime.workspace.database)) as database:
        inner = json.loads(database.execute("SELECT body FROM receipts WHERE id = ?",
                                           ("reference:" + execution["object"],)).fetchone()[0])
    assert inner["disposition"] == "accepted" and inner["refs"] == {"file": file}
    return file


def test_reference_then_deliberate_capture(tmp_path, traffic):
    workspace = tmp_path / "workspace"
    manifest = tmp_path / "manifest.json"
    with serving(workspace) as server:
        runtime = server.runtime
        root, register = register_node(server)
        reader = put(runtime, saved_output_definition(installed_code(runtime, root, "plaina.saved_outputs"), "json"))
        capture = put(runtime, capture_definition(installed_code(runtime, root, "plaina.capture_nodes"), "capture"))
        register_command = request(runtime, register, "register", path_input(manifest))
        assert not manifest.exists()
        traffic.clear()
        registration = submit(server, register_command)
        file = registered_file(server, registration, manifest, register)
        assert traffic == [register_command]
        assert not manifest.exists()

        selection = {"execution": registration["refs"]["execution"], "port": "value"}
        nodes = edit(runtime, root, [
            add("saved", reader, {"request": {"kind": "json", "value": selection}}),
            add("capture", capture), binding(("saved", "value"), ("capture", "request")),
        ])["refs"]
        manifest.write_bytes(b"version 2")
        assert registrations(server, manifest) == [(file["object"], 0)]
        captured = submit(server, request(runtime, nodes["capture"], "capture"))
        assert captured["refs"]["execution"] != registration["refs"]["execution"]
        passage = {"kind": "capture", "capture": output(server, captured)["value"]}
        assert registrations(server, manifest) == [(file["object"], 1)]
        assert api(server, "POST", "/api/read", passage)["value"] == {"kind": "text", "value": "version 2"}
        manifest.unlink()

    with serving(workspace) as reopened:
        assert api(reopened, "POST", "/api/read", passage)["value"] == {"kind": "text", "value": "version 2"}
        assert registrations(reopened, manifest) == [(file["object"], 1)]


def test_reference_refusal_and_receipt_recovery(tmp_path, traffic):
    workspace = tmp_path / "workspace"
    manifest = tmp_path / "manifest.json"
    with serving(workspace) as server:
        runtime = server.runtime
        _, register = register_node(server)
        preview = api(server, "POST", "/api/evaluate", {
            "port": {"node": register, "port": "value"}, "frame": None}, expected=400)
        assert preview["error"]["code"] == "activation_required"
        before = runtime.sources.query(owner=register)
        failed = submit(server, request(runtime, register, "relative", path_input("manifest.json")))
        failure = inspect(server, failed["refs"]["execution"])["body"]
        assert failure["status"] == "failed" and failure["dispatch"] == "not_dispatched"
        assert failure["error"]["code"] == "invalid_selection"
        assert runtime.sources.query(owner=register) == before
        corrected = request(runtime, register, "corrected", path_input(manifest))
        traffic.clear()
        receipt = submit(server, corrected)
        file = registered_file(server, receipt, manifest, register)
        assert traffic == [corrected]

    with serving(workspace) as reopened:
        traffic.clear()
        replay = submit(reopened, corrected)
        assert replay == receipt
        assert registered_file(reopened, replay, manifest, register) == file
        assert traffic == [corrected]


def test_workspace_locator_refused_by_file_owner(tmp_path):
    workspace = tmp_path / "workspace"
    with serving(workspace) as server:
        _, register = register_node(server)
        path = workspace / ".plaina" / "files" / "manifest.json"
        receipt = submit(server, request(server.runtime, register, "internal", path_input(path)))
        execution = receipt["refs"]["execution"]
        failure = inspect(server, execution)["body"]
        assert failure["dispatch"] == "not_dispatched" and failure["error"]["code"] == "invalid_command"
        with closing(sqlite3.connect(server.runtime.workspace.database)) as database:
            inner = json.loads(database.execute("SELECT body FROM receipts WHERE id = ?",
                                               ("reference:" + execution["object"],)).fetchone()[0])
        assert inner["disposition"] == "rejected" and registrations(server, path) == []


def test_direct_text_and_capture_wires_in_one_frame(tmp_path):
    manifest = tmp_path / "manifest.json"
    manifest.write_bytes(b"direct")
    with serving(tmp_path / "workspace") as server:
        runtime = server.runtime
        root = page(runtime)
        text = put(runtime, text_definition(installed_code(runtime, root, "plaina.text")))
        register = put(runtime, reference_definition(installed_code(runtime, root, "plaina.sources")))
        capture = capture_definition(installed_code(runtime, root, "plaina.capture_nodes"), "capture")
        children = [add("path", text, initial={"text": str(manifest)}),
                    add("register", register), add("capture", put(runtime, capture))]
        links = [binding(("path", "value"), ("register", "path")),
                 binding(("register", "value"), ("capture", "request"), read="result")]
        frame = put(runtime, {
            "ports": [port("run", "in", action=True), port("value", schema=capture["ports"][-1]["type"])],
            "execution": {"behavior": "explicit", "effects": ["local_read", "local_commit"]},
            "state": EMPTY_STATE, "defaults": {}, "implementation": {
                "kind": "composition", "children": [entry["child"] for entry in children],
                "bindings": [link["binding"] for link in links], "actions": [
                    {"edge": "register", "source": {"child": "$entry", "port": "run"},
                     "target": {"child": "register", "port": "run"}, "gate": None},
                    {"edge": "capture", "source": {"child": "register", "port": "$succeeded"},
                     "target": {"child": "capture", "port": "run"}, "gate": None}],
                "exposed": {"value": [{"source": {"child": "capture", "port": "value"},
                                       "read": "result", "gate": None}]}}})
        node = edit(runtime, root, [add("frame", frame)])["refs"]["frame"]
        assert registrations(server, manifest) == []
        receipt = submit(server, request(runtime, node, "frame"))
        retained = output(server, receipt)["value"]
        file = inspect(server, retained)["body"]["file"]
        assert inspect(server, file)["body"]["owner"] == inspect(server, node)["body"]["children"]["register"]
        assert registrations(server, manifest) == [(file["object"], 1)]
        assert api(server, "POST", "/api/read", {"kind": "capture", "capture": retained})["value"] == {
            "kind": "text", "value": "direct"}


def test_rejected_reply_after_commit_requires_reconciliation(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    manifest = tmp_path / "manifest.json"
    with serving(workspace) as server:
        _, register = register_node(server)
        store = server.runtime.sources
        handle = store.handle
        committed = []

        def damaged_reply(operation, args, *, operation_id):
            refs = handle(operation, args, operation_id=operation_id)
            if operation == "file.reference":
                committed.append((operation_id, refs["file"]))
                return {"file": {**refs["file"], "unexpected": True}}
            return refs

        monkeypatch.setattr(store, "handle", damaged_reply)
        submission = request(server.runtime, register, "damaged", path_input(manifest))
        receipt = submit(server, submission)
        execution = receipt["refs"]["execution"]
        [(operation_id, selected)] = committed
        assert operation_id == "reference:" + execution["object"]
        with closing(sqlite3.connect(server.runtime.workspace.database)) as database:
            row = database.execute("SELECT refs, body FROM source_results JOIN receipts ON operation_id = id "
                                   "WHERE operation_id = ?", (operation_id,)).fetchone()
        assert json.loads(row[0]) == {"file": selected}
        inner = json.loads(row[1])
        assert inner["disposition"] == "rejected" and inner["error"]["code"] == "invalid_command"
        outcome = inspect(server, execution)["body"]
        assert (outcome["status"], outcome["dispatch"]) == ("interrupted", "unknown")
        assert outcome["error"]["code"] == "dispatch_unknown" and outcome["outputs"] is None

    with serving(workspace) as reopened:
        assert submit(reopened, submission) == receipt
        assert inspect(reopened, execution)["body"] == outcome
        assert registrations(reopened, manifest) == [(selected["object"], 0)]


@pytest.mark.parametrize("damage", ["locator", "fingerprint"])
def test_matching_receipt_requires_verifiable_registration(tmp_path, monkeypatch, damage):
    manifest = tmp_path / "manifest.json"
    with serving(tmp_path / "workspace") as server:
        _, register = register_node(server)
        runtime = server.runtime
        invoke = runtime.invoke
        commits = []

        def damage_evidence(command):
            receipt = invoke(command)
            if command["op"] == "file.reference":
                identity = receipt["refs"]["file"]["object"]
                commits.append(identity)
                with closing(sqlite3.connect(runtime.workspace.database)) as database, database:
                    if damage == "locator":
                        database.execute("UPDATE source_files SET path = ? WHERE id = ?",
                                         (str(tmp_path / "other.json"), identity))
                    else:
                        database.execute("UPDATE source_results SET fingerprint = ? WHERE operation_id = ?",
                                         ("0" * 64, command["id"]))
            return receipt

        monkeypatch.setattr(runtime, "invoke", damage_evidence)
        submission = request(runtime, register, "inconsistent", path_input(manifest))
        receipt = submit(server, submission)
        outcome = inspect(server, receipt["refs"]["execution"])["body"]
        assert (outcome["status"], outcome["dispatch"]) == ("interrupted", "unknown")
        assert outcome["error"]["code"] == "dispatch_unknown" and outcome["outputs"] is None
        assert submit(server, submission) == receipt and len(commits) == 1
        path = tmp_path / "other.json" if damage == "locator" else manifest
        assert registrations(server, path) == [(commits[0], 0)]


@pytest.mark.parametrize("damage", ["lost", "wrong_id", "foreign_ref", "oversized", "substituted_file"])
def test_lost_delegated_reply_requires_reconciliation(tmp_path, monkeypatch, damage):
    manifest = tmp_path / "manifest.json"
    with serving(tmp_path / "workspace") as server:
        root, register = register_node(server)
        invoke = server.runtime.invoke
        committed = []
        if damage == "substituted_file":
            other = tmp_path / "other.json"
            other.write_bytes(b"OTHER manifest")
            decoy = invoke({"id": "decoy", "op": "file.reference", "args": {"owner": root, "path": str(other)}})
            assert decoy["disposition"] == "accepted"

        def lose_reply(command):
            receipt = invoke(command)
            if command["op"] == "file.reference":
                committed.append(receipt)
                if damage == "lost":
                    raise ConnectionError("lost after commit")
                if damage == "wrong_id":
                    return {**receipt, "command_id": "unrelated"}
                if damage == "substituted_file":
                    return {**receipt, "refs": decoy["refs"]}
                file = receipt["refs"]["file"]
                change = {"workspace": "other"} if damage == "foreign_ref" else {"object": "x" * 65536}
                return {**receipt, "refs": {"file": {**file, **change}}}
            return receipt

        monkeypatch.setattr(server.runtime, "invoke", lose_reply)
        command = request(server.runtime, register, "lost", path_input(manifest))
        receipt = submit(server, command)
        execution = inspect(server, receipt["refs"]["execution"])["body"]
        assert execution["status"] == "interrupted" and execution["dispatch"] == "unknown"
        assert execution["error"]["code"] == "dispatch_unknown" and execution["outputs"] is None
        assert submit(server, command) == receipt
        assert len(committed) == 1 and committed[0]["disposition"] == "accepted"
        assert registrations(server, manifest) == [(committed[0]["refs"]["file"]["object"], 0)]
        if damage == "substituted_file":
            assert registrations(server, other) == [(decoy["refs"]["file"]["object"], 0)]


def test_full_observation_checked_before_delegation(tmp_path):
    path = str(tmp_path / "manifest.json")
    source = {"kind": "state", "ref": {"workspace": "here", "object": "text"}, "revision": "1"}
    observation = {"value": path_input(path)["path"], "sources": [source]}
    deep = []
    for _ in range(16):
        deep = [deep]
    malformed = [
        ({"path": observation, "owner": source["ref"]}, "invalid_selection"),
        ({"path": {**observation, "sources": [{}]}}, "invalid_selection"),
        ({"path": {**observation, "sources": [{**source, "revision": "x" * 65536}]}}, "size_limit"),
        ({"path": {**observation, "sources": [0] * 16384}}, "size_limit"),
        ({"path": {**observation, "sources": deep}}, "size_limit"),
    ]
    for suffix, code in (("\ud800", "invalid_utf8"), ("\0", "invalid_selection"), ("x" * 4096, "size_limit")):
        malformed.append(({"path": {**observation, "value": path_input(path + suffix)["path"]}}, code))
    calls = []
    context = SimpleNamespace(runtime=SimpleNamespace(invoke=calls.append), instance=source["ref"],
                              execution={"object": "register"})
    for inputs, code in malformed:
        with pytest.raises(DispatchRefused) as failure:
            execute_reference(context, inputs)
        assert failure.value.error["code"] == code
    assert not calls
