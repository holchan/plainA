"""Real loopback requests, runtime validation, filesystem effects and SQLite reopen."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
import hashlib
from http.client import HTTPConnection, HTTPResponse
from importlib.resources import files
import json
import queue
import socket
import sqlite3
import subprocess
import sys
import threading
import time
import os
from urllib.parse import quote, urlencode
import uuid

import pytest

from plaina import host
from plaina.api import MAX_BYTES
from plaina.run_history import RunHistory
from plaina.runtime import open_workspace
from test_run_history import durable_rows, node as history_node


@contextmanager
def serving(workspace):
    with host.WorkspaceServer(workspace, port=0) as server:
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        try:
            yield server
        finally:
            server.shutdown()
            thread.join(timeout=10)
            assert not thread.is_alive()


@pytest.fixture
def server(tmp_path):
    with serving(tmp_path / "workspace") as server:
        yield server


def request(server, method="GET", path="/api/describe", body=None, headers=None):
    if isinstance(body, dict):
        body = json.dumps(body, ensure_ascii=False).encode("utf-8")
    with closing(HTTPConnection("127.0.0.1", server.server_port, timeout=10)) as connection:
        connection.request(method, path, body, headers or {"Content-Type": "application/json"})
        response = connection.getresponse()
        data = response.read()
        return response.status, dict(response.getheaders()), data


def api(server, method="GET", path="/api/describe", body=None, expected=200):
    status, headers, data = request(server, method, path, body)
    assert status == expected, data
    assert headers["Content-Type"] == "application/json; charset=utf-8"
    return json.loads(data)


def command(server, op, args, command_id=None, expected=200):
    return api(server, "POST", "/api/command",
               {"id": command_id or uuid.uuid4().hex, "op": op, "args": args}, expected)


def inspect(server, ref):
    return api(server, "POST", "/api/inspect", ref)


def telemetry_path(**selection):
    params = {key: json.dumps(value) if isinstance(value, dict) else value
              for key, value in selection.items()}
    return "/api/telemetry?" + urlencode(params)


def play(server, target, command_id):
    return command(server, "execution.submit", {
        "target": {"node": target, "port": "run"}, "inputs": {}, "parent": None,
        "expected_definition": inspect(server, target)["body"]["definition"]["revision"]}, command_id)


def test_telemetry_filters_pages_and_read_only_evidence_survive_host_reopen(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    sentinel = tmp_path / "effects.txt"
    source = f'''
from pathlib import Path
def execute(context, inputs):
    with Path({str(sentinel)!r}).open("a") as stream: stream.write("effect\\n")
    return {{"value":{{"kind":"text","value":"private-execution-output"}}}}
'''
    with serving(workspace) as server:
        assert api(server, path="/api/telemetry") == {
            "executions": [], "next_cursor": None, "through": f"{server.runtime.workspace.id}:0"}
        first = history_node(server.runtime, source, effects=["local_commit"])
        other = history_node(server.runtime)
        broken = history_node(server.runtime, 'def execute(context, inputs): return {"undeclared": None}')
        refs = [play(server, first, f"play-{index}")["refs"]["execution"] for index in range(4)]
        play(server, other, "other-target")
        failed_receipt = play(server, broken, "failed-result")
        canonical = inspect(server, failed_receipt["refs"]["execution"])
        selected = {"limit": 1, "status": "succeeded", "target": first}
        initial = api(server, path=telemetry_path(**selected))
        assert initial["executions"][0]["ref"] == refs[-1]
        continuation = telemetry_path(**selected, cursor=initial["next_cursor"])
        expected = api(server, path=continuation)
        assert expected["executions"][0]["ref"] == refs[-2]
        assert expected["through"] == initial["through"]
        newer = play(server, first, "newer")["refs"]["execution"]
        database = server.runtime.workspace.database
        before = durable_rows(database)
        effects_before = sentinel.read_bytes()

        def forbidden(*args, **kwargs):
            raise AssertionError("Telemetry attempted execution, a write or a new workspace")

        with monkeypatch.context() as guard:
            guard.setattr(server.runtime, "invoke", forbidden)
            guard.setattr(server.runtime, "_run", forbidden)
            guard.setattr(server.runtime.workspace, "write", forbidden)
            guard.setattr(server.runtime.sources, "read", forbidden)
            guard.setattr(host, "open_workspace", forbidden)
            assert api(server, path=continuation) == expected
            found = list(initial["executions"])
            cursor = initial["next_cursor"]
            while cursor is not None:
                page = api(server, path=telemetry_path(**selected, cursor=cursor))
                assert page["through"] == initial["through"]
                assert len(page["executions"]) <= 1
                found.extend(page["executions"])
                cursor = page["next_cursor"]
            assert [row["ref"] for row in found] == refs[::-1]
            assert api(server, path=telemetry_path(limit=1))["executions"][0]["ref"] == newer
            failed = api(server, path=telemetry_path(status="failed"))["executions"]
            assert len(failed) == 1
            row = failed[0]
            assert row["revision"] == canonical["revision"]
            for key in ("status", "dispatch", "target", "command_id"):
                assert row[key] == canonical["body"][key]
            assert row["status"] == "failed" and row["error_code"] == "invalid_result"
            assert row["receipt"]["disposition"] == "accepted"
            for row in found + failed:
                assert row["id"] == row["execution_id"] == row["ref"]["object"]
                assert row["startedAt"] is row["finishedAt"] is row["usage"] is None
                assert set(row["timings"].values()) == {None}
            assert all(row["status"] == "succeeded" and row["dispatch"] == "observed" for row in found)
            assert "private-execution-output" not in json.dumps(found)
            status, headers, data = request(server, "HEAD", continuation)
            assert status == 200 and data == b""
            assert headers["Cache-Control"] == "no-store"
            assert int(headers["Content-Length"]) > 0
            assert durable_rows(database) == before
            assert sentinel.read_bytes() == effects_before == ((b"effect" + os.linesep.encode()) * 5)
    with serving(workspace) as reopened:
        assert api(reopened, path=continuation) == expected
        assert api(reopened, path=telemetry_path(limit=1))["executions"][0]["ref"] == newer
        assert durable_rows(reopened.runtime.workspace.database) == before
        assert sentinel.read_bytes() == effects_before


def test_telemetry_preserves_recovered_unknown_dispatch_without_repeating_effect(tmp_path):
    workspace = tmp_path / "workspace"
    sentinel = tmp_path / "effect.txt"
    with serving(workspace) as server:
        target = history_node(server.runtime, f'''
from pathlib import Path
import os
def execute(context, inputs):
    with Path({str(sentinel)!r}).open("a") as stream:
        stream.write("effect\\n")
        stream.flush()
        os.fsync(stream.fileno())
    os._exit(23)
''', effects=["local_commit"])
        submission = {"id": "crash", "op": "execution.submit", "args": {
            "target": {"node": target, "port": "run"}, "inputs": {}, "parent": None,
            "expected_definition": inspect(server, target)["body"]["definition"]["revision"]}}
    result = subprocess.run([sys.executable, "-c", '''
import json, sys
from plaina.runtime import open_workspace
with open_workspace(sys.argv[1]) as runtime: runtime.invoke(json.loads(sys.argv[2]))
''', str(workspace), json.dumps(submission)], capture_output=True, text=True, timeout=20,
        creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0)
    assert result.returncode == 23, result.stderr
    with serving(workspace) as server:
        before = durable_rows(server.runtime.workspace.database)
        for _ in range(2):
            page = api(server, path=telemetry_path(status="interrupted", target=target))
            assert len(page["executions"]) == 1
            row = page["executions"][0]
            assert row["status"] == "interrupted" and row["dispatch"] == "unknown"
            assert row["error_code"] == "dispatch_unknown"
            assert row["receipt"]["disposition"] == "accepted"
            assert row["usage"] is row["startedAt"] is row["finishedAt"] is None
            assert set(row["timings"].values()) == {None}
        assert durable_rows(server.runtime.workspace.database) == before
        assert sentinel.read_bytes() == b"effect" + os.linesep.encode()


@pytest.mark.parametrize("query", [
    "limit", "limit=", "limit=0", "limit=1001", "limit=-1", "limit=1.5", "limit=true",
    "limit=1&limit=2", "status=failed&status=failed", "target=%7B%7D&target=%7B%7D",
    "cursor=%7B%7D&cursor=%7B%7D", "other=x", "limit=1&status=failed&target=x&cursor=x&other=x",
    "status=%", "status=%GG", "status=%FF", "target=", "target=null", "target=[]", "target={",
    "target=%7B%22object%22%3A%22a%22%2C%22object%22%3A%22b%22%7D",
    "cursor=", "cursor=null", "cursor=true", "cursor={", "cursor=%7B%22x%22%3ANaN%7D",
])
def test_telemetry_rejects_malformed_or_duplicate_queries(server, query):
    result = api(server, path="/api/telemetry?" + query, expected=400)
    assert result["error"]["code"] == "invalid_query"
    assert set(result) == {"error"}
    assert set(result["error"]) == {"code", "message", "refs", "evidence"}


@pytest.mark.parametrize("selection", [{"status": "finished"}, {"status": ""}, {"target": {}}, {"cursor": {}}])
def test_telemetry_keeps_canonical_selection_errors_visible(server, selection):
    assert api(server, path=telemetry_path(**selection), expected=400)["error"]["code"] == "invalid_selection"


def test_telemetry_rejects_changed_foreign_and_future_cursors(server):
    target = history_node(server.runtime)
    for index in range(2):
        play(server, target, f"play-{index}")
    page = api(server, path=telemetry_path(limit=1))
    cursor = page["next_cursor"]
    for selection in [
        {"cursor": cursor, "status": "succeeded"}, {"cursor": cursor, "target": target},
        {"cursor": {**cursor, "workspace": "foreign"}}, {"cursor": {**cursor, "through": 2**63 - 1}},
        {"cursor": {**cursor, "before": -1}}, {"cursor": {**cursor, "version": 2}},
    ]:
        assert api(server, path=telemetry_path(**selection), expected=400)["error"]["code"] == "invalid_selection"
    foreign = {**target, "workspace": "foreign"}
    assert api(server, path=telemetry_path(target=foreign), expected=404)["error"]["code"] == "missing_reference"


def test_telemetry_preserves_query_request_line_and_origin_bounds(server):
    assert api(server, path="/api/telemetry?cursor=" + "x" * 4097, expected=413)["error"]["code"] == "size_limit"
    assert api(server, path="/api/telemetry?cursor=" + "x" * 65536, expected=414)["error"]["code"] == "http_error"
    for headers, error in [
        ({"Host": "remote.example"}, "forbidden_host"),
        ({"Origin": "https://remote.example"}, "forbidden_origin"),
        ({"Sec-Fetch-Site": "cross-site"}, "forbidden_origin"),
    ]:
        status, _, data = request(server, path="/api/telemetry", headers=headers)
        assert status == 403 and json.loads(data)["error"]["code"] == error


def test_packaged_assets_are_exact_bytes_and_head_has_no_body(server):
    for asset, content_type in [("components.js", "text/javascript"), ("components.css", "text/css")]:
        expected = files("plaina").joinpath("web", asset).read_bytes()
        status, headers, data = request(server, path="/" + asset)
        assert status == 200
        assert data == expected
        assert headers["Content-Type"] == content_type + "; charset=utf-8"
        assert headers["X-Content-Type-Options"] == "nosniff"
        assert headers["Cache-Control"] == "no-store"
        status, headers, data = request(server, "HEAD", "/" + asset)
        assert status == 200 and data == b""
        assert int(headers["Content-Length"]) == len(expected)


def test_favicon_has_no_content_and_preserves_request_boundaries(server):
    before = durable_rows(server.runtime.workspace.database)
    for method in ("GET", "HEAD"):
        status, headers, data = request(server, method, "/favicon.ico")
        assert status == 204 and data == b""
        assert "Content-Type" not in headers
        assert "Content-Length" not in headers
        assert "Transfer-Encoding" not in headers
        assert headers["X-Content-Type-Options"] == "nosniff"
        assert headers["Cache-Control"] == "no-store"
    assert api(server, path="/favicon.ico?icon=other", expected=400)["error"]["code"] == "invalid_query"
    for headers, error in [
        ({"Host": "remote.example"}, "forbidden_host"),
        ({"Origin": "https://remote.example"}, "forbidden_origin"),
        ({"Sec-Fetch-Site": "cross-site"}, "forbidden_origin"),
    ]:
        status, _, data = request(server, path="/favicon.ico", headers=headers)
        assert status == 403 and json.loads(data)["error"]["code"] == error
    assert api(server, path="/favicon.ico#fragment", expected=400)["error"]["code"] == "invalid_path"
    for path in ("/favicon.png", "/favicon.ico/", "/%66avicon.ico", "/unknown.ico",
                 "//favicon.ico", "/favicon.ico?", "/favicon.ico#"):
        assert api(server, path=path, expected=404)["error"]["code"] == "not_found"
    assert api(server, "POST", "/favicon.ico", {}, expected=404)["error"]["code"] == "not_found"
    assert durable_rows(server.runtime.workspace.database) == before


def test_asset_allowlist_and_missing_entrypoint_use_explicit_resource_boundary(server, tmp_path, monkeypatch):
    # The browser shell is a separate implementation. Inject only its package
    # resource boundary here; runtime, sockets and SQLite remain real.
    assets = tmp_path / "package" / "web"
    assets.mkdir(parents=True)
    (assets / "index.html").write_bytes(b"<!doctype html><title>Workspace fixture</title>")
    (assets / "private.json").write_bytes(b"private workspace material")
    monkeypatch.setattr(host, "files", lambda package: assets.parent)
    assert request(server, path="/")[2] == (assets / "index.html").read_bytes()
    assert request(server, path="/index.html")[0] == 200
    assert request(server, path="/private.json")[0] == 404
    (assets / "index.html").unlink()
    result = api(server, path="/", expected=503)
    assert result["error"]["code"] == "missing_asset"


@pytest.mark.parametrize("path", [
    "/../runtime.py", "/%2e%2e/runtime.py", "/web/../runtime.py", "/web/%2e%2e/runtime.py",
    "/..%5cruntime.py", "/.plaina/workspace.sqlite3", "/runtime.py", "/%69ndex.html", "/web/",
])
def test_paths_cannot_serve_workspace_or_arbitrary_package_files(server, path):
    status, _, body = request(server, path=path)
    assert status == 404
    assert b"SQLite format" not in body


def test_commands_replay_conflicts_and_snapshot_pages_survive_reopen(tmp_path):
    workspace = tmp_path / "workspace"
    with serving(workspace) as server:
        assert api(server, path="/api/snapshot")["snapshots"] == []
        created = command(server, "composition.create", {"name": "Research \u03b2"}, "create-page")
        ref = created["refs"]["composition"]
        assert command(server, "composition.create", {"name": "Research \u03b2"}, "create-page") == created
        conflict = command(server, "composition.create", {"name": "Other"}, "create-page", 409)
        assert conflict["error"]["code"] == "command_conflict"
        before = inspect(server, ref)
        renamed = command(server, "object.rename", {"target": ref,
            "expected_revision": before["body"]["metadata_revision"], "name": "Selected"})
        assert renamed["disposition"] == "accepted"
        stale = command(server, "object.rename", {"target": ref,
            "expected_revision": before["body"]["metadata_revision"], "name": "Stale"}, expected=409)
        assert stale["disposition"] == "rejected"
        assert inspect(server, ref)["body"]["name"] == "Selected"
        seen = {}
        path = "/api/snapshot?limit=1"
        for _ in range(20):
            page = api(server, path=path)
            assert len(page["changes"]) <= 1
            for snapshot in page["snapshots"]:
                seen[snapshot["ref"]["object"]] = snapshot
            if not page["more"]:
                break
            path = "/api/snapshot?limit=1&cursor=" + quote(page["cursor"])
        else:
            pytest.fail("Snapshot pagination did not terminate")
        assert seen[ref["object"]]["body"]["name"] == "Selected"
        assert page["workspace"] == ref["workspace"]
        reset = api(server, path="/api/snapshot?cursor=foreign%3A123")
        assert reset["reset"] is True and reset["snapshots"] == []

    with closing(sqlite3.connect(workspace / ".plaina" / "workspace.sqlite3")) as db:
        assert db.execute("SELECT count(*) FROM objects WHERE kind='instance'").fetchone() == (1,)
        assert db.execute("SELECT count(*) FROM objects WHERE kind='execution'").fetchone() == (0,)
        assert db.execute("SELECT count(*) FROM receipts WHERE id='create-page'").fetchone() == (1,)
    with serving(workspace) as reopened:
        assert inspect(reopened, ref)["body"]["name"] == "Selected"
        assert command(reopened, "composition.create", {"name": "Research \u03b2"}, "create-page") == created


def test_explicit_runtime_execution_has_one_real_effect_across_http_retry_and_reopen(tmp_path):
    workspace = tmp_path / "workspace"
    effect = workspace / "observed.txt"
    source = ('def execute(context, inputs):\n'
              '    with (context.runtime.workspace.path / "observed.txt").open("ab") as output:\n'
              '        output.write(b"observed\\n")\n'
              '    return {"value": {"kind": "text", "value": "finished"}}\n')
    with serving(workspace) as server:
        root = command(server, "composition.create", {"name": "Local operations"})["refs"]["composition"]
        file = command(server, "file.create", {"owner": root, "relative_path": "operation.py",
            "content": source, "encoding": "utf-8", "immutable": True})["refs"]["file"]
        capture = command(server, "source.capture", {"file": file})["refs"]["capture"]
        observation = api(server, "POST", "/api/read", {"kind": "capture", "capture": capture})
        assert observation["value"] == {"kind": "text", "value": source}
        definition = {"ports": [
            {"id": "run", "direction": "in", "type": {"type": "null"}, "cardinality": "one", "mode": "action"},
            {"id": "value", "direction": "out", "type": {}, "cardinality": "one", "mode": "value"}],
            "defaults": {}, "state": {"schema": {"type": "object", "additionalProperties": False}, "initial": {}},
            "execution": {"behavior": "explicit", "effects": ["local_commit"]},
            "implementation": {"kind": "python", "code": {"source": capture,
                "sha256": hashlib.sha256(source.encode()).hexdigest(), "entrypoint": "execute",
                "artifact_sha256": api(server)["artifact_sha256"] or "a" * 64}}}
        definition_ref = command(server, "definition.put", {"body": definition})["refs"]["definition"]
        published = inspect(server, definition_ref)
        graph = inspect(server, root)["body"]
        command(server, "graph.edit", {"composition": root, "expected_revision": graph["graph_revision"],
            "edits": [{"kind": "add", "child": {"key": "operation", "settings": {},
                "definition": {"ref": definition_ref, "revision": published["revision"]}}}]})
        node = inspect(server, root)["body"]["children"]["operation"]
        snapshot = inspect(server, node)
        command(server, "state.compare_set", {"instance": node,
            "expected_revision": snapshot["body"]["state_revision"], "value": {}})
        preview = api(server, "POST", "/api/evaluate", {
            "port": {"node": node, "port": "value"}, "frame": None}, 400)
        assert preview["error"]["code"] == "activation_required"
        api(server, path="/api/snapshot")
        assert not effect.exists()
        args = {"target": {"node": node, "port": "run"},
            "expected_definition": snapshot["body"]["definition"]["revision"], "inputs": {}, "parent": None}
        receipt = command(server, "execution.submit", args, "run-once")
        assert receipt["disposition"] == "accepted"
        execution = receipt["refs"]["execution"]
        assert inspect(server, execution)["body"]["status"] == "succeeded"
        assert command(server, "execution.submit", args, "run-once") == receipt
        assert effect.read_bytes() == b"observed\n"
    with serving(workspace) as reopened:
        assert effect.read_bytes() == b"observed\n"
        assert command(reopened, "execution.submit", args, "run-once") == receipt
        saved = api(reopened, "POST", "/api/read", {"kind": "execution_output", "execution": execution, "port": "value"})
        assert saved["value"] == {"kind": "text", "value": "finished"}
        assert effect.read_bytes() == b"observed\n"
    with closing(sqlite3.connect(workspace / ".plaina" / "workspace.sqlite3")) as db:
        assert db.execute("SELECT count(*) FROM objects WHERE kind='execution'").fetchone() == (1,)


@pytest.mark.parametrize("body", [b"{", b"[]", b"null", b'{"id":1,"id":2}',
    b'{"x": NaN}', b'{"x": Infinity}', b'{"x":"\xff"}', b'{"x":"\\ud800"}',
    b'{"x":' + b'[' * 70 + b'0' + b']' * 70 + b'}'])
def test_invalid_json_never_creates_runtime_records(server, body):
    assert request(server, "POST", "/api/command", body)[0] in (400, 413)
    assert api(server, path="/api/snapshot")["changes"] == []


@pytest.mark.parametrize("headers,status", [
    ({"Content-Type": "text/plain"}, 415),
    ({"Content-Type": "application/json; charset=latin1"}, 415),
    ({"Content-Type": "application/json", "Content-Length": str(MAX_BYTES + 1)}, 413),
    ({"Content-Type": "application/json", "Content-Length": "-1"}, 400),
    ({"Content-Type": "application/json", "Transfer-Encoding": "chunked"}, 400),
    ({"Content-Type": "application/json", "Origin": "https://remote.example"}, 403),
    ({"Content-Type": "application/json", "Origin": "null"}, 403),
    ({"Content-Type": "application/json", "Host": "rebound.example"}, 403),
    ({"Content-Type": "application/json", "Sec-Fetch-Site": "cross-site"}, 403),
])
def test_bad_framing_content_type_and_browser_origins_are_rejected(server, headers, status):
    assert request(server, "POST", "/api/command", b"{}", headers)[0] == status
    assert api(server, path="/api/snapshot")["changes"] == []


def raw_request(server, payload):
    with closing(socket.create_connection(server.server_address, timeout=10)) as connection:
        connection.sendall(payload)
        connection.shutdown(socket.SHUT_WR)
        response = HTTPResponse(connection)
        response.begin()
        return response.status, response.read()


@pytest.mark.parametrize("authority", ["127.0.0.1", "127.0.0.1:80", "localhost", "localhost:80"])
def test_port_80_accepts_canonical_and_explicit_host(server, monkeypatch, authority):
    # Keep the actual ephemeral socket; only advertise the default HTTP port.
    monkeypatch.setattr(server, "server_port", 80)
    status, body = raw_request(server, (
        f"GET /api/describe HTTP/1.1\r\nHost: {authority}\r\n\r\n").encode())
    assert status == 200, body
    assert json.loads(body)["id"] == "plaina.local/1"


@pytest.mark.parametrize("origin", [
    "http://127.0.0.1", "http://127.0.0.1:80", "http://localhost", "http://localhost:80",
])
def test_port_80_accepts_canonical_and_explicit_origin(server, monkeypatch, origin):
    monkeypatch.setattr(server, "server_port", 80)
    status, body = raw_request(server, (
        "GET /api/describe HTTP/1.1\r\nHost: 127.0.0.1:80\r\n"
        f"Origin: {origin}\r\n\r\n").encode())
    assert status == 200, body
    assert json.loads(body)["id"] == "plaina.local/1"


@pytest.mark.parametrize("hostname", ["127.0.0.1", "localhost"])
def test_port_80_accepts_canonical_host_and_origin_together(server, monkeypatch, hostname):
    monkeypatch.setattr(server, "server_port", 80)
    status, body = raw_request(server, (
        f"GET /api/describe HTTP/1.1\r\nHost: {hostname}\r\n"
        f"Origin: http://{hostname}\r\n\r\n").encode())
    assert status == 200, body
    assert json.loads(body)["id"] == "plaina.local/1"


@pytest.mark.parametrize("hostname", ["127.0.0.1", "localhost"])
def test_nondefault_port_requires_explicit_host_and_origin_ports(server, hostname):
    assert server.server_port != 80
    for headers, error in [
        (f"Host: {hostname}\r\n", "forbidden_host"),
        (f"Host: 127.0.0.1:{server.server_port}\r\nOrigin: http://{hostname}\r\n", "forbidden_origin"),
    ]:
        status, body = raw_request(server, (
            "GET /api/describe HTTP/1.1\r\n" + headers + "\r\n").encode())
        assert status == 403, body
        assert json.loads(body)["error"]["code"] == error


@pytest.mark.parametrize("advertised_port", [80, 8000])
@pytest.mark.parametrize("headers,error", [
    ("", "forbidden_host"),
    ("Host: 127.0.0.1:{port}\r\nHost: 127.0.0.1:{port}\r\n", "forbidden_host"),
    ("Host: 127.0.0.1:{port}\r\nHost: localhost\r\n", "forbidden_host"),
    ("Host: remote.example:{port}\r\n", "forbidden_host"),
    ("Host: 127.0.0.1:81\r\n", "forbidden_host"),
    ("Host: 127.0.0.1:{port}\r\nOrigin: http://127.0.0.1:{port}\r\n"
     "Origin: http://127.0.0.1:{port}\r\n", "forbidden_origin"),
    ("Host: 127.0.0.1:{port}\r\nOrigin: http://remote.example:{port}\r\n", "forbidden_origin"),
    ("Host: 127.0.0.1:{port}\r\nOrigin: https://127.0.0.1:{port}\r\n", "forbidden_origin"),
    ("Host: 127.0.0.1:{port}\r\nOrigin: http://127.0.0.1:81\r\n", "forbidden_origin"),
])
def test_authority_validation_still_rejects_ambiguous_and_foreign_headers(
        server, monkeypatch, advertised_port, headers, error):
    monkeypatch.setattr(server, "server_port", advertised_port)
    status, body = raw_request(server, (
        "GET /api/describe HTTP/1.1\r\n" + headers.format(port=advertised_port) + "\r\n").encode())
    assert status == 403, body
    assert json.loads(body)["error"]["code"] == error


@pytest.mark.parametrize("framing", [
    b"Content-Length: 2\r\nContent-Length: 2\r\n", b"", b"Content-Length: 10\r\n",
    b"Content-Length: 2\r\nContent-Type: application/json\r\n",
])
def test_ambiguous_missing_and_truncated_bodies_are_rejected(server, framing):
    payload = (f"POST /api/command HTTP/1.1\r\nHost: 127.0.0.1:{server.server_port}\r\n".encode()
               + b"Content-Type: application/json\r\n" + framing + b"\r\n{}")
    assert raw_request(server, payload)[0] == 400


@pytest.mark.parametrize("query", ["limit=0", "limit=101", "limit=no", "limit=1&limit=2",
    "other=x", "cursor=x&other=x", "limit", "cursor=" + "x" * 257])
def test_snapshot_query_is_bounded_and_closed(server, query):
    assert api(server, path="/api/snapshot?" + query, expected=400)["error"]["code"] == "invalid_query"


def test_large_snapshot_requires_smaller_pages_without_partial_success(server):
    for _ in range(2):
        command(server, "composition.create", {"name": "x" * 540_000})
    assert api(server, path="/api/snapshot", expected=413)["error"]["code"] == "size_limit"
    page = api(server, path="/api/snapshot?limit=1")
    assert len(page["snapshots"]) == 1 and page["more"] is True
    next_page = api(server, path="/api/snapshot?limit=1&cursor=" + quote(page["cursor"]))
    assert next_page["snapshots"][0]["body"]["name"] == "x" * 540_000


def test_stalled_body_times_out_without_invoking_runtime(tmp_path, monkeypatch):
    monkeypatch.setattr(host, "REQUEST_TIMEOUT", 0.05)
    with serving(tmp_path / "timeout") as server:
        with closing(socket.create_connection(server.server_address, timeout=5)) as connection:
            connection.sendall((f"POST /api/command HTTP/1.1\r\nHost: 127.0.0.1:{server.server_port}\r\n"
                "Content-Type: application/json\r\nContent-Length: 2\r\n\r\n{").encode())
            response = HTTPResponse(connection)
            response.begin()
            assert response.status == 408
            assert json.loads(response.read())["error"]["code"] == "request_timeout"
        assert api(server, path="/api/snapshot")["changes"] == []


@pytest.mark.parametrize("shutdown", [False, True], ids=["restore-capacity", "shutdown"])
def test_body_budget_bounds_continuing_transmission(tmp_path, monkeypatch, shutdown):
    monkeypatch.setattr(host, "MAX_CONNECTIONS", 1)
    monkeypatch.setattr(host, "REQUEST_TIMEOUT", 0.3)
    body_budget = 4 if shutdown else 0.6
    # Keep the behavioral regression runnable against the original reader too.
    monkeypatch.setattr(host, "BODY_TIMEOUT", body_budget, raising=False)
    monkeypatch.setattr(host, "ERROR_CLEANUP_TIMEOUT", 0.25)
    workspace = tmp_path / "workspace"
    server = host.WorkspaceServer(workspace, port=0)
    body_started, transmitting, stop, finished, closed = (threading.Event() for _ in range(5))
    handlers, invocations = [], []
    process, acquire, invoke = server.process_request_thread, host._Handler._body, server.runtime.invoke

    def track_handler(request, address):
        handlers.append(threading.current_thread())
        try:
            process(request, address)
        finally:
            finished.set()  # process_request_thread has released the sole slot.

    def track_body(handler):
        body_started.set()
        return acquire(handler)

    def track_invoke(command):
        invocations.append(command)
        return invoke(command)

    def close():
        server.shutdown()
        server.server_close()
        closed.set()

    serving_thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
    closer = threading.Thread(target=close)
    peer = sender = response = None
    try:
        effect = workspace / "effect.txt"
        effect.write_bytes(b"before\n")
        target = history_node(server.runtime, '''
def execute(context, inputs):
    with (context.runtime.workspace.path / "effect.txt").open("ab") as stream:
        stream.write(b"explicit effect\\n")
    return {"value": {"kind": "text", "value": "done"}}
''', effects=["local_commit"])
        submission = {"id": "unfinished-body", "op": "execution.submit", "args": {
            "target": {"node": target, "port": "run"}, "inputs": {}, "parent": None,
            "expected_definition": server.runtime.inspect(target)["body"]["definition"]["revision"]}}
        body = json.dumps(submission).encode()
        database = server.runtime.workspace.database
        before = durable_rows(database)
        monkeypatch.setattr(server, "process_request_thread", track_handler)
        monkeypatch.setattr(host._Handler, "_body", track_body)
        monkeypatch.setattr(server.runtime, "invoke", track_invoke)
        serving_thread.start()
        peer = socket.create_connection(server.server_address, timeout=3)
        started = time.monotonic()
        peer.sendall((f"POST /api/command HTTP/1.1\r\nHost: 127.0.0.1:{server.server_port}\r\n"
                      f"Content-Type: application/json\r\nContent-Length: {len(body) + 65536}\r\n\r\n"
                      ).encode() + body[:-1])
        assert body_started.wait(1)

        def send_slowly():
            count = 0
            while not stop.wait(0.01):  # Progress is much faster than REQUEST_TIMEOUT.
                try:
                    peer.sendall(b" ")  # Keep JSON incomplete and far below Content-Length.
                except OSError:
                    return
                count += 1
                if count == 3:
                    transmitting.set()

        sender = threading.Thread(target=send_slowly)
        sender.start()
        assert transmitting.wait(1)
        # Shutdown must beat even the shortened total body deadline.
        deadline = time.monotonic() + 1.5 if shutdown else started + body_budget + 0.25 + 1.5
        if shutdown:
            closer.start()
        peer.settimeout(max(0.01, deadline - time.monotonic()))
        response = HTTPResponse(peer)
        response.begin()
        assert response.status == 408
        assert response.getheader("Content-Type") == "application/json; charset=utf-8"
        assert response.getheader("Connection") == "close"
        data = response.read()
        assert len(data) == int(response.getheader("Content-Length"))
        assert json.loads(data) == {"error": {"code": "request_timeout",
            "message": "Request body timed out", "refs": [], "evidence": []}}
        if not shutdown:
            assert time.monotonic() >= started + body_budget
        assert finished.wait(max(0, deadline - time.monotonic())), "Trickling body retained capacity"
        for handler in tuple(handlers):
            handler.join(max(0, deadline - time.monotonic()))
            assert not handler.is_alive()
        if shutdown:
            assert closed.wait(max(0, deadline - time.monotonic())), "Shutdown waited for body completion"
            closer.join(max(0, deadline - time.monotonic()))
            serving_thread.join(max(0, deadline - time.monotonic()))
            assert not closer.is_alive() and not serving_thread.is_alive()
            with open_workspace(workspace):
                assert durable_rows(database) == before
        else:
            with closing(HTTPConnection("127.0.0.1", server.server_port,
                                        timeout=max(0.01, deadline - time.monotonic()))) as fresh:
                fresh.request("GET", "/api/describe")
                admitted = fresh.getresponse()
                assert admitted.status == 200
                assert json.loads(admitted.read())["id"] == "plaina.local/1"
            for handler in tuple(handlers):
                handler.join(max(0, deadline - time.monotonic()))
                assert not handler.is_alive()
        assert time.monotonic() < deadline
        assert not stop.is_set() and peer.fileno() != -1  # No client EOF released the handler.
        assert invocations == []
        assert durable_rows(database) == before
        assert effect.read_bytes() == b"before\n"
        if not shutdown:
            # Only an explicit complete fresh request may dispatch the rejected command.
            receipt = api(server, "POST", "/api/command", submission)
            assert receipt["disposition"] == "accepted" and receipt["error"] is None
            assert invocations == [submission]
            assert effect.read_bytes() == b"before\nexplicit effect\n"
    finally:
        stop.set()
        if peer is not None:
            try:
                peer.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            peer.close()
        if response is not None:
            response.close()
        if sender is not None:
            sender.join(2)
        if serving_thread.ident is not None:
            if closer.ident is None:
                closer.start()
            closer.join(5)
            serving_thread.join(5)
        else:
            server.server_close()
        for handler in handlers:
            handler.join(2)
        assert sender is None or not sender.is_alive()
        assert not closer.is_alive() and not serving_thread.is_alive()
        assert all(not handler.is_alive() for handler in handlers)


def test_multichunk_unicode_body_completes_before_budget_and_leaf_drains_after_it(tmp_path, monkeypatch):
    monkeypatch.setattr(host, "MAX_CONNECTIONS", 1)
    monkeypatch.setattr(host, "REQUEST_TIMEOUT", 0.5)
    body_budget = 1.0
    monkeypatch.setattr(host, "BODY_TIMEOUT", body_budget)
    workspace = tmp_path / "workspace"
    server = host.WorkspaceServer(workspace, port=0)
    body_started, body_complete, closing_started, closed = (threading.Event() for _ in range(4))
    handlers, invocations, receipts, acquired_at = [], [], [], []
    process, acquire, invoke = server.process_request_thread, host._Handler._body, server.runtime.invoke
    release = workspace / "release"

    def track_handler(request, address):
        handlers.append(threading.current_thread())
        process(request, address)

    def track_body(handler):
        body_started.set()
        result = acquire(handler)
        acquired_at.append(time.monotonic())
        body_complete.set()
        return result

    def track_invoke(command):
        invocations.append(command)
        receipt = invoke(command)
        receipts.append(receipt)
        return receipt

    def close():
        server.shutdown()
        closing_started.set()
        server.server_close()
        closed.set()

    serving_thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
    closer = threading.Thread(target=close)
    peer = response = None
    try:
        target = history_node(server.runtime, '''
import time

def execute(context, inputs):
    path = context.runtime.workspace.path
    marker = path / "entering"
    marker.write_bytes(b"running")
    marker.replace(path / "entered")
    watchdog = time.monotonic() + 10
    while not (path / "release").exists():
        if time.monotonic() >= watchdog:
            raise RuntimeError("Test did not release the trusted leaf")
        time.sleep(0.01)
    with (path / "effect.txt").open("ab") as stream:
        stream.write(b"one effect\\n")
    return {"value": {"kind": "text", "value": "caf\u00e9 \U0001f600"}}
''', effects=["local_commit"])
        submission = {"id": "multichunk-\U0001f600", "op": "execution.submit", "args": {
            "target": {"node": target, "port": "run"}, "inputs": {}, "parent": None,
            "expected_definition": server.runtime.inspect(target)["body"]["definition"]["revision"]}}
        body = json.dumps(submission, ensure_ascii=False).encode("utf-8")
        split = body.index("\U0001f600".encode("utf-8"))
        # Split a four-byte codepoint across four separate network writes.
        chunks = [body[:split + 1], body[split + 1:split + 2], body[split + 2:split + 3],
                  body[split + 3:split + 4], body[split + 4:]]
        monkeypatch.setattr(server, "process_request_thread", track_handler)
        monkeypatch.setattr(host._Handler, "_body", track_body)
        monkeypatch.setattr(server.runtime, "invoke", track_invoke)
        serving_thread.start()
        peer = socket.create_connection(server.server_address, timeout=4)
        started = time.monotonic()
        peer.sendall((f"POST /api/command HTTP/1.1\r\nHost: 127.0.0.1:{server.server_port}\r\n"
                      f"Content-Type: application/json\r\nContent-Length: {len(body)}\r\n\r\n"
                      ).encode() + chunks[0])
        assert body_started.wait(1)
        for index, chunk in enumerate(chunks[1:], 1):
            # Finish at 80% of the total budget, below each inactivity interval.
            threading.Event().wait(max(0, started + index * body_budget * 0.2 - time.monotonic()))
            peer.sendall(chunk)
        assert body_complete.wait(1)
        assert acquired_at[0] < started + body_budget
        history = RunHistory(server.runtime.workspace)
        dispatch_deadline = time.monotonic() + 10
        while True:
            records = history.page(target=target)["records"]
            if records and records[0]["dispatch"] != "not_dispatched":
                break
            if not handlers[0].is_alive() or time.monotonic() >= dispatch_deadline:
                break
            handlers[0].join(0.05)
        states = [(record["command_id"], record["status"], record["dispatch"]) for record in records]
        assert states == [(submission["id"], "running", "unknown")], {
            "invocations": invocations, "receipts": receipts, "records": records}
        entered = workspace / "entered"
        watchdog = time.monotonic() + 2
        while not entered.exists() and time.monotonic() < watchdog:
            closed.wait(0.01)
        assert entered.exists(), {"invocations": invocations, "receipts": receipts,
                                  "records": history.page(target=target)["records"]}
        assert entered.read_bytes() == b"running"
        closer.start()
        assert closing_started.wait(1)
        with pytest.raises(ValueError, match="foreground host"):
            open_workspace(workspace)
        # A real trusted leaf stays running past the body budget during shutdown.
        assert not closed.wait(body_budget + 0.1)
        assert invocations == [submission]
        assert not (workspace / "effect.txt").exists()
        release.write_bytes(b"finish")
        response = HTTPResponse(peer)
        response.begin()
        assert response.status == 200
        receipt = json.loads(response.read())
        assert receipt["disposition"] == "accepted" and receipt["error"] is None
        assert closed.wait(2)
        closer.join(2)
        serving_thread.join(2)
        for handler in handlers:
            handler.join(2)
            assert not handler.is_alive()
        assert not closer.is_alive() and not serving_thread.is_alive()
        with open_workspace(workspace) as reopened:
            execution = receipt["refs"]["execution"]
            assert reopened.inspect(execution)["body"]["status"] == "succeeded"
            assert reopened.read({"kind": "execution_output", "execution": execution,
                                  "port": "value"})["value"] == {"kind": "text", "value": "caf\u00e9 \U0001f600"}
            with closing(sqlite3.connect(reopened.workspace.database)) as database:
                assert database.execute("SELECT count(*) FROM objects WHERE kind='execution'").fetchone() == (1,)
        assert (workspace / "effect.txt").read_bytes() == b"one effect\n"
        assert invocations == [submission]
    finally:
        release.write_bytes(b"finish")
        if peer is not None:
            peer.close()
        if response is not None:
            response.close()
        if serving_thread.ident is not None:
            if closer.ident is None:
                closer.start()
            closer.join(5)
            serving_thread.join(5)
        else:
            server.server_close()
        for handler in handlers:
            handler.join(2)
        assert not closer.is_alive() and not serving_thread.is_alive()
        assert all(not handler.is_alive() for handler in handlers)


@pytest.mark.parametrize("shutdown", [False, True], ids=["restore-capacity", "shutdown"])
@pytest.mark.parametrize("refusal,status,code,message", [
    ("Content-Length: 1\r\n", 400, "invalid_body", "One decimal Content-Length is required"),
    ("Origin: https://remote.example\r\n", 403, "forbidden_origin", "Cross-origin access is unavailable"),
], ids=["ambiguous-framing", "foreign-origin"])
def test_admitted_error_cleanup_bounds_trickling_peer(
        tmp_path, monkeypatch, shutdown, refusal, status, code, message):
    monkeypatch.setattr(host, "MAX_CONNECTIONS", 1)
    monkeypatch.setattr(host, "REQUEST_TIMEOUT", 0.2)
    cleanup_budget = 0.4
    monkeypatch.setattr(host, "ERROR_CLEANUP_TIMEOUT", cleanup_budget)
    workspace = tmp_path / "workspace"
    server = host.WorkspaceServer(workspace, port=0)
    finished, sender_started, stop_sending, closed = (threading.Event() for _ in range(4))
    handlers = []
    process = server.process_request_thread

    def track_handler(request, address):
        handlers.append(threading.current_thread())
        process(request, address)
        finished.set()  # The admitted slot has been released.

    def close():
        server.shutdown()
        server.server_close()
        closed.set()

    serving_thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
    closer = threading.Thread(target=close)
    peer = None
    sender = None
    response = None
    try:
        effect = workspace / "effect.txt"
        effect.write_bytes(b"before\n")
        target = history_node(server.runtime, '''
def execute(context, inputs):
    with (context.runtime.workspace.path / "effect.txt").open("ab") as stream:
        stream.write(b"unexpected effect\\n")
    return {"value": {"kind": "text", "value": "done"}}
''', effects=["local_commit"])
        body = json.dumps({"id": "must-not-run", "op": "execution.submit", "args": {
            "target": {"node": target, "port": "run"}, "inputs": {}, "parent": None,
            "expected_definition": server.runtime.inspect(target)["body"]["definition"]["revision"]}
        }).encode()
        database = server.runtime.workspace.database
        before = durable_rows(database)
        monkeypatch.setattr(server, "process_request_thread", track_handler)
        serving_thread.start()
        peer = socket.create_connection(server.server_address, timeout=2)
        peer.sendall((f"POST /api/command HTTP/1.1\r\nHost: 127.0.0.1:{server.server_port}\r\n"
                      f"Content-Type: application/json\r\nContent-Length: {len(body)}\r\n"
                      f"{refusal}\r\n").encode() + body)
        response = HTTPResponse(peer)
        response.begin()
        assert response.status == status
        assert response.getheader("Connection") == "close"
        assert response.getheader("Content-Type") == "application/json; charset=utf-8"
        assert json.loads(response.read()) == {"error": {
            "code": code, "message": message, "refs": [], "evidence": []}}
        assert peer.recv(1) == b""  # Server published EOF; our write side is still open.

        def send_slowly():
            while not stop_sending.is_set():
                try:
                    peer.sendall(b"x")
                except OSError:
                    return
                sender_started.set()
                if stop_sending.wait(0.01):  # Faster than REQUEST_TIMEOUT, far below the byte bound.
                    return

        sender = threading.Thread(target=send_slowly)
        sender.start()
        assert sender_started.wait(1)
        deadline = time.monotonic() + cleanup_budget + 0.75
        if shutdown:
            closer.start()
            assert closed.wait(max(0, deadline - time.monotonic())), "Shutdown waited for trickling input"
            serving_thread.join(max(0, deadline - time.monotonic()))
            assert not serving_thread.is_alive()
            with open_workspace(workspace):
                assert durable_rows(database) == before
        else:
            assert finished.wait(max(0, deadline - time.monotonic())), "Bytes restarted the cleanup timeout"
            # A fresh real request must acquire the sole admitted slot.
            with closing(HTTPConnection("127.0.0.1", server.server_port, timeout=1)) as fresh:
                fresh.request("GET", "/api/describe")
                admitted = fresh.getresponse()
                assert admitted.status == 200
                assert json.loads(admitted.read())["id"] == "plaina.local/1"
        for handler in tuple(handlers):
            handler.join(max(0, deadline - time.monotonic()))
            assert not handler.is_alive()
        # Neither stop nor a client close/half-close released host ownership.
        assert not stop_sending.is_set() and peer.fileno() != -1
        assert durable_rows(database) == before
        assert effect.read_bytes() == b"before\n"
    finally:
        stop_sending.set()
        if peer is not None:
            try:
                peer.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            peer.close()
        if response is not None:
            response.close()
        if sender is not None:
            sender.join(2)
        if serving_thread.ident is not None:
            if closer.ident is None:
                closer.start()
            closer.join(5)
            serving_thread.join(5)
        else:
            server.server_close()
        for handler in handlers:
            handler.join(2)
        assert sender is None or not sender.is_alive()
        assert not closer.is_alive() and not serving_thread.is_alive()
        assert all(not handler.is_alive() for handler in handlers)


@pytest.mark.parametrize("path,body", [
    ("/api/inspect", {"workspace": "foreign", "object": "missing"}),
    ("/api/read", {"kind": "capture", "capture": {"workspace": "foreign", "object": "missing"}}),
])
def test_missing_runtime_references_keep_structured_failures(server, path, body):
    result = api(server, "POST", path, body, 404)
    assert result["error"]["code"] in ("missing_reference", "capture_missing")


@pytest.mark.parametrize("path,body", [
    ("/api/inspect", {"object": "incomplete"}),
    ("/api/read", {"kind": "unsupported"}),
    ("/api/evaluate", {"port": {"node": {}, "port": "value"}, "frame": None}),
    ("/api/evaluate", {"port": {}, "frame": None, "extra": True}),
])
def test_runtime_request_validation_remains_visible_over_http(server, path, body):
    result = api(server, "POST", path, body, 400)
    assert result["error"]["code"] == "invalid_command"


def test_unexpected_failures_do_not_echo_payload_and_outcome_is_explicit(server, monkeypatch, capsys):
    marker = "private-test-request-value"

    def fail(command):
        raise RuntimeError(marker)

    monkeypatch.setattr(server.runtime, "invoke", fail)
    status, _, data = request(server, "POST", "/api/command", {"id": marker})
    assert status == 500 and marker.encode() not in data
    assert b"outcome may be unknown" in data
    assert marker not in capsys.readouterr().err


def test_same_origin_commands_and_concurrent_retry_use_one_sqlite_receipt(server):
    body = {"id": "concurrent-create", "op": "composition.create", "args": {"name": "Shared"}}
    headers = {"Content-Type": "application/json", "Origin": server.url}
    with ThreadPoolExecutor(max_workers=6) as executor:
        results = list(executor.map(lambda _: request(server, "POST", "/api/command", body, headers), range(6)))
    receipts = [json.loads(result[2]) for result in results]
    assert all(result[0] == 200 for result in results)
    assert all(receipt == receipts[0] for receipt in receipts)
    with closing(sqlite3.connect(server.runtime.workspace.database)) as db:
        assert db.execute("SELECT count(*) FROM objects WHERE kind='instance'").fetchone() == (1,)


def test_connection_limit_rejects_excess_and_shutdown_waits_for_accepted_operation(tmp_path, monkeypatch):
    monkeypatch.setattr(host, "MAX_CONNECTIONS", 1)
    workspace = tmp_path / "workspace"
    started, release, closing_started, closed = (threading.Event() for _ in range(4))
    server = host.WorkspaceServer(workspace, port=0)
    invoke = server.runtime.invoke

    def delayed(command):
        started.set()
        assert release.wait(timeout=10)
        return invoke(command)

    monkeypatch.setattr(server.runtime, "invoke", delayed)
    serving_thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
    serving_thread.start()

    def close():
        server.shutdown()
        closing_started.set()
        server.server_close()
        closed.set()

    closer = threading.Thread(target=close)
    with ThreadPoolExecutor(max_workers=1) as client:
        result = client.submit(command, server, "composition.create", {"name": "Durable"})
        try:
            assert started.wait(timeout=5)
            assert request(server)[0] == 503
            closer.start()
            assert closing_started.wait(timeout=5)
            assert not closed.is_set()
            # The handler still owns the real foreground lock during draining.
            with pytest.raises(ValueError, match="foreground host"):
                open_workspace(workspace)
        finally:
            release.set()
            if closer.ident is None:
                closer.start()
            closer.join(timeout=10)
            serving_thread.join(timeout=10)
        assert result.result(timeout=5)["disposition"] == "accepted"
    assert closed.is_set()
    with open_workspace(workspace) as reopened:
        assert reopened.changes()["changes"]


@pytest.mark.parametrize("slow_sender", [False, True], ids=["hold-open", "slow-sender"])
def test_rejected_peer_does_not_stall_admission_or_shutdown(tmp_path, monkeypatch, slow_sender):
    monkeypatch.setattr(host, "MAX_CONNECTIONS", 1)
    started, release, finished, stop_sending, closed = (threading.Event() for _ in range(5))
    server = host.WorkspaceServer(tmp_path / "workspace", port=0)
    invoke = server.runtime.invoke
    process = server.process_request_thread

    def delayed(command):
        started.set()
        assert release.wait(5)
        return invoke(command)

    def tracked(request, address):
        process(request, address)
        finished.set()  # Admission capacity has been released.

    monkeypatch.setattr(server.runtime, "invoke", delayed)
    monkeypatch.setattr(server, "process_request_thread", tracked)
    serving_thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
    serving_thread.start()
    rejected = None
    sender = None

    def close():
        server.shutdown()
        server.server_close()
        closed.set()

    closer = threading.Thread(target=close)
    try:
        with ThreadPoolExecutor(max_workers=1) as client:
            result = client.submit(command, server, "composition.create", {"name": "Saved"})
            try:
                assert started.wait(5)
                rejected = socket.create_connection(server.server_address, timeout=2)
                rejected.sendall((f"GET /api/describe HTTP/1.1\r\n"
                                  f"Host: 127.0.0.1:{server.server_port}\r\n\r\n").encode())
                response = HTTPResponse(rejected)
                response.begin()
                assert response.status == 503
                assert response.read() == b""

                def send_slowly():
                    while not stop_sending.wait(0.02):
                        try:
                            rejected.sendall(b"x")
                        except OSError:
                            return

                if slow_sender:
                    sender = threading.Thread(target=send_slowly)
                    sender.start()
                release.set()
                assert result.result(5)["disposition"] == "accepted"
                assert finished.wait(5)
                with closing(HTTPConnection("127.0.0.1", server.server_port, timeout=1)) as fresh:
                    fresh.request("GET", "/api/describe")
                    admitted = fresh.getresponse()
                    assert admitted.status == 200
                    assert json.loads(admitted.read())["id"] == "plaina.local/1"
                closer.start()
                assert closed.wait(1), "Shutdown waited for the rejected peer"
                # Rejected peer has never closed its write side.
                with open_workspace(tmp_path / "workspace") as reopened:
                    assert reopened.changes()["changes"]
            finally:
                release.set()
    finally:
        stop_sending.set()
        if sender is not None:
            sender.join(2)
        if rejected is not None:
            rejected.close()
        if closer.ident is None:
            closer.start()
        closer.join(10)
        serving_thread.join(10)
        assert not closer.is_alive() and not serving_thread.is_alive()


def test_rejection_cleanup_has_finite_capacity_and_an_overall_deadline(tmp_path, monkeypatch):
    monkeypatch.setattr(host, "MAX_CONNECTIONS", 1)
    monkeypatch.setattr(host, "REJECTION_TIMEOUT", 0.2)
    admitted, cleaned, stop_sending = (threading.Event() for _ in range(3))
    with serving(tmp_path / "workspace") as server:
        finish = server.finish_request
        reject = server._reject_request

        def track_admission(request, address):
            admitted.set()
            finish(request, address)

        def track_cleanup(request):
            reject(request)
            cleaned.set()

        monkeypatch.setattr(server, "finish_request", track_admission)
        monkeypatch.setattr(server, "_reject_request", track_cleanup)
        with closing(socket.create_connection(server.server_address, timeout=2)) as accepted:
            accepted.sendall(b"GET ")  # Occupy the sole handler without completing a request.
            assert admitted.wait(2)
            with closing(socket.create_connection(server.server_address, timeout=2)) as rejected:
                rejected.sendall(b"GET ")
                response = HTTPResponse(rejected)
                response.begin()
                assert response.status == 503
                assert response.read() == b""

                def send_slowly():
                    while not stop_sending.wait(0.01):
                        try:
                            rejected.sendall(b"x")
                        except OSError:
                            return

                sender = threading.Thread(target=send_slowly)
                sender.start()
                try:
                    # Cleanup has one slot too. An extra peer is closed promptly.
                    with closing(socket.create_connection(server.server_address, timeout=0.1)) as excess:
                        assert excess.recv(1) == b""
                    assert cleaned.wait(0.75), "Slow bytes extended the overall drain deadline"
                    # The cleanup slot is reusable even though the original peer
                    # has kept its write side open throughout.
                    with closing(socket.create_connection(server.server_address, timeout=1)) as next_peer:
                        response = HTTPResponse(next_peer)
                        response.begin()
                        assert response.status == 503
                        assert response.read() == b""
                finally:
                    stop_sending.set()
                    sender.join(2)
                    assert not sender.is_alive()


def test_remote_bind_is_refused_before_creating_workspace(tmp_path):
    workspace = tmp_path / "unused"
    for address in ("0.0.0.0", "::", "localhost", "192.0.2.1"):
        with pytest.raises(ValueError, match="loopback"):
            host.WorkspaceServer(workspace, host=address, port=0)
    assert not workspace.exists()


def test_shutdown_releases_socket_and_workspace_lock(tmp_path):
    workspace = tmp_path / "workspace"
    with serving(workspace) as server:
        address = server.server_address
        command(server, "composition.create", {"name": "Saved"})
    with pytest.raises(OSError):
        socket.create_connection(address, timeout=0.5)
    with open_workspace(workspace) as runtime:
        assert runtime.changes()["changes"]
    server.server_close()  # Resource closure is idempotent.


def test_bind_and_workspace_open_failures_release_resources(tmp_path):
    workspace = tmp_path / "workspace"
    with serving(workspace) as server:
        with pytest.raises(OSError):
            host.WorkspaceServer(tmp_path / "unused", port=server.server_port)
        with pytest.raises(ValueError, match="foreground host"):
            host.WorkspaceServer(workspace, port=0)
        assert not (tmp_path / "unused").exists()
        assert request(server)[0] == 200


def test_cli_launch_uses_module_entrypoint_and_ephemeral_loopback(tmp_path):
    process = subprocess.Popen([sys.executable, "-m", "plaina.host", str(tmp_path / "cli"), "--port", "0"],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0)
    try:
        lines = queue.Queue()
        reader = threading.Thread(target=lambda: lines.put(process.stdout.readline()), daemon=True)
        reader.start()
        url = lines.get(timeout=15).strip()
        assert url.startswith("http://127.0.0.1:") and url.endswith("/")
        port = int(url.rsplit(":", 1)[1][:-1])
        with closing(HTTPConnection("127.0.0.1", port, timeout=5)) as connection:
            connection.request("GET", "/api/describe")
            response = connection.getresponse()
            assert response.status == 200
            assert json.loads(response.read())["id"] == "plaina.local/1"
    finally:
        process.terminate()
        process.communicate(timeout=15)
    # Windows terminate is abrupt; OS lock release/recovery is the claim here.
    with open_workspace(tmp_path / "cli"):
        pass


def test_cli_interrupt_drains_and_releases_workspace(tmp_path, monkeypatch, capsys):
    workspace = tmp_path / "interrupted"

    def interrupted(server):
        raise KeyboardInterrupt

    monkeypatch.setattr(host.WorkspaceServer, "serve_forever", interrupted)
    assert host.main([str(workspace), "--port", "0"]) == 0
    assert capsys.readouterr().out.startswith("http://127.0.0.1:")
    with open_workspace(workspace):
        pass
