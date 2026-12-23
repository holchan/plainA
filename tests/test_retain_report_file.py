"""Publish a saved external result through the installed host, without replaying it."""

from copy import deepcopy
from hashlib import sha256
from http.client import HTTPConnection
from types import SimpleNamespace

import pytest

from plaina import capture_nodes
from plaina.api import ApiError, DispatchRefused
from plaina.external_nodes import external_definition
from plaina.external_operations import ExternalOperation
from plaina.run_history import RunHistory
from plaina.runtime import open_workspace
from plaina.saved_outputs import saved_output_definition
from test_capture_nodes import installed_code, observation
from test_command_receipt_read import lookup
from test_external_nodes import Provider, json_value, text
from test_host import api, command, inspect, serving
from test_runtime import EMPTY_STATE, add, binding, edit, page, port, put, saved, submit


REPORT = "ready β\r\n"
BODY = b"ready \xce\xb2\r\n"
NAME = "reports/answer.txt"


class ReportProvider(Provider):
    def invoke(self, request):
        response = super().invoke(request)
        response["outputs"]["text"]["value"] = text(REPORT)
        return response


def graph_edit(server, root, edits):
    return command(server, "graph.edit", {"composition": root, "edits": edits,
        "expected_revision": inspect(server, root)["body"]["graph_revision"]})["refs"]


def preview(server, node, key="value", expected=200):
    return api(server, "POST", "/api/evaluate", {
        "port": {"node": node, "port": key}, "frame": None}, expected)


def publish(server, report, identity, **inputs):
    return command(server, "execution.submit", {
        "target": {"node": report.writer, "port": "run"}, "parent": None,
        "expected_definition": report.definition["revision"], "inputs": inputs}, identity)


def output(server, execution, key):
    return api(server, "POST", "/api/read", {
        "kind": "execution_output", "execution": execution, "port": key})["value"]


@pytest.fixture
def report(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    provider = ReportProvider()
    operation = ExternalOperation(provider, "transform")
    with open_workspace(workspace, capabilities={"tool": operation}) as runtime:
        root = page(runtime)
        external = installed_code(runtime, root, "plaina.external_nodes")
        tool = put(runtime, external_definition(external, operation, "tool"))
        producer = edit(runtime, root, [add("tool", tool, {
            "preconditions": json_value({"authorized": True})})])["refs"]["tool"]
        receipt = submit(runtime, producer, "generate", {"in.text": text("input, not the report")})
        assert saved(runtime, receipt, "out.text")["value"] == text(REPORT)
        execution = receipt["refs"]["execution"]
        code = installed_code(runtime, root, "plaina.capture_nodes")
        readers = installed_code(runtime, root, "plaina.saved_outputs")
        definition = put(runtime, capture_nodes.retain_text_definition(code))
        reader = put(runtime, saved_output_definition(readers, "text"))
        capture = put(runtime, saved_output_definition(readers, "capture"))
        consumer = put(runtime, capture_nodes.capture_definition(code, "text"))

    files = workspace / ".plaina" / "files"
    with serving(workspace) as server:
        refs = graph_edit(server, root, [
            add("saved", reader, {"request": json_value({"execution": execution, "port": "out.text"})}),
            add("publish", definition, {"relative_path": text("draft")}),
            binding(("saved", "value"), ("publish", "content"))])
        assert preview(server, refs["saved"])["value"] == text(REPORT)
        graph_edit(server, root, [{"kind": "settings", "child": "publish",
                                  "settings": {"relative_path": text(NAME)}}])
        blocked = preview(server, refs["publish"], "file", 400)
        assert blocked["error"]["code"] == "activation_required"
        assert server.runtime.sources.query(owned=True)["total"] == 0
        assert not list(files.rglob("*"))
    requests = []
    original = HTTPConnection.request

    def observe(connection, method, url, *args, **kwargs):
        if url == "/api/command":
            requests.append(method)
        return original(connection, method, url, *args, **kwargs)

    monkeypatch.setattr(HTTPConnection, "request", observe)
    yield SimpleNamespace(workspace=workspace, files=files, commands=requests, writer=refs["publish"],
                          definition=definition, capture=capture, consumer=consumer)
    assert len(provider.calls) == 1


def test_publish_saved_report_once(report):
    digest = sha256(BODY).hexdigest()
    with serving(report.workspace) as server:
        assert not list(report.files.rglob("*"))
        assert server.runtime.sources.query(owned=True)["total"] == 0
        receipt = publish(server, report, "publish")
        execution = receipt["refs"]["execution"]
        body = inspect(server, execution)["body"]
        assert body["status"] == "succeeded", body["error"]
        assert body["inputs"]["content"]["value"] == text(REPORT)
        file = output(server, execution, "file")
        capture = output(server, execution, "capture")
        assert file["kind"] == "ref" and capture["kind"] == "capture"
        assert inspect(server, file["value"])["body"] == {
            "kind": "file", "owner": report.writer, "owned": True, "immutable": True,
            "path": NAME, "sha256": digest, "encoding": "utf-8"}
        assert (report.files / NAME).read_bytes() == BODY
        assert report.commands == ["POST"]
        other = command(server, "composition.create", {"name": "Read report"})["refs"]["composition"]
        refs = graph_edit(server, other, [
            add("published", report.capture, {"request": json_value({"execution": execution, "port": "capture"})}),
            add("read", report.consumer), binding(("published", "value"), ("read", "capture"))])

    with serving(report.workspace) as server:
        request = lookup(execution["workspace"], "retain-text:" + execution["object"])
        inner = api(server, "POST", "/api/read", request)["value"]["value"]["receipt"]
        assert inner["disposition"] == "accepted"
        assert inner["refs"] == {"file": file["value"], "capture": capture["value"]}
        result = preview(server, refs["read"])
        assert result["value"] == text(REPORT)
        assert result["sources"][0] == {"kind": "capture", "ref": capture["value"],
            "revision": digest, "sha256": digest, "encoding": "utf-8"}
        retained = api(server, "POST", "/api/read", {"kind": "capture", "capture": capture["value"]})
        assert retained == {"value": text(REPORT), "sources": [result["sources"][0]]}
        assert publish(server, report, "publish") == receipt
        assert output(server, execution, "file") == file
        assert output(server, execution, "capture") == capture
        assert inspect(server, execution)["body"] == body
        assert server.runtime.sources.query(owned=True)["total"] == 1
        captures = server.runtime.sources.query_captures(file=file["value"])
        assert captures["total"] == 1 and captures["entries"][0]["ref"] == capture["value"]
        assert [path for path in report.files.rglob("*") if path.is_file()] == [report.files / NAME]
        assert (report.files / NAME).read_bytes() == BODY


def test_interleaved_selection_preserves_initial_capture(report):
    selections = []
    with serving(report.workspace) as server:
        def select_prefix(stage):
            if stage == "committed":
                file = server.runtime.sources.query(owner=report.writer)["entries"][0]["ref"]
                selections.append(api(server, "POST", "/api/read", {"kind": "file_current",
                    "file": file, "selection": {"start": 0, "end": 5}})["value"])

        server.runtime.sources.checkpoint = select_prefix
        execution = publish(server, report, "concurrent")["refs"]["execution"]
    with serving(report.workspace) as server:
        inner = RunHistory(server.runtime.workspace).receipt("retain-text:" + execution["object"])
        assert inner["disposition"] == "accepted" and len(selections) == 1
        assert output(server, execution, "file")["value"] == inner["refs"]["file"]
        capture = output(server, execution, "capture")
        assert capture["value"] == inner["refs"]["capture"] != selections[0]["value"]
        for ref, expected in [(selections[0], "ready"), (capture, REPORT)]:
            assert api(server, "POST", "/api/read", {"kind": "capture", "capture": ref["value"]})["value"] == text(expected)


def test_report_name_collision_and_correction(report):
    corrected = "reports/answer-2.txt"
    with serving(report.workspace) as server:
        first = publish(server, report, "first")["refs"]["execution"]
        original = inspect(server, first)
        assert original["body"]["status"] == "succeeded"
        report.commands.clear()
        collision = publish(server, report, "occupied")["refs"]["execution"]
        failed = inspect(server, collision)["body"]
        assert (failed["status"], failed["dispatch"]) == ("failed", "not_dispatched")
        assert failed["error"]["code"] == "path_collision" and failed["outputs"] is None
        assert (report.files / NAME).read_bytes() == BODY
        assert server.runtime.sources.query(owned=True)["total"] == 1
        second = publish(server, report, "corrected", relative_path=text(corrected))["refs"]["execution"]
        result = inspect(server, second)["body"]
        assert result["status"] == "succeeded", result["error"]
        assert result["inputs"]["content"]["value"] == text(REPORT)
        assert inspect(server, output(server, second, "file")["value"])["body"]["path"] == corrected
        assert inspect(server, report.writer)["body"]["settings"]["relative_path"] == text(NAME)
        assert (report.files / corrected).read_bytes() == (report.files / NAME).read_bytes() == BODY
        assert server.runtime.sources.query(owned=True)["total"] == 2
        assert report.commands == ["POST", "POST"]
    with serving(report.workspace) as server:
        reopened = inspect(server, first)
        assert reopened["cursor"] != original["cursor"]
        assert reopened == {**original, "cursor": reopened["cursor"]}
        assert inspect(server, collision)["body"] == failed
        assert inspect(server, second)["body"] == result


def obstruct_publication(target):
    def obstruct(stage):
        if stage == "journaled":
            target.parent.mkdir(parents=True, exist_ok=True)
            with target.open("xb") as stream:
                stream.write(b"obstruction")
    return obstruct


@pytest.mark.parametrize("block", ["peer", "sqlite", "disabled"])
def test_blocked_preflight_before_dispatch(report, monkeypatch, block):
    peer = report.files / "peer.txt"
    with serving(report.workspace) as server:
        sources = server.runtime.sources
        query = sources.query

        def interleave(**filters):
            if block == "sqlite":
                sources.database = report.workspace
            else:
                command(server, "file.create", {"owner": report.writer, "relative_path": peer.name,
                    "content": "peer", "immutable": True, "encoding": "utf-8"}, "peer", expected=409)
            return query(**filters)

        if block == "disabled":
            server.runtime.sources = None
            assert api(server)["capabilities"]["immutable_files"] is False
        else:
            sources.checkpoint = obstruct_publication(peer)
            monkeypatch.setattr(sources, "query", interleave)
        execution = publish(server, report, "blocked", content=text(REPORT))["refs"]["execution"]
        if block == "peer":
            assert RunHistory(server.runtime.workspace).receipt("peer")["error_code"] == "path_collision"
            peer.rename(report.workspace / "obstruction")
    with serving(report.workspace) as server:
        body = inspect(server, execution)["body"]
        with server.runtime.workspace.read() as db:
            assert not db.execute("SELECT id FROM commands WHERE id LIKE 'retain-text:%'").fetchall()
        assert RunHistory(server.runtime.workspace).receipt("retain-text:" + execution["object"]) is None
        assert server.runtime.sources.query(owned=True)["total"] == int(block == "peer")
        assert not (report.files / NAME).exists()
        if block == "peer":
            assert peer.read_bytes() == b"peer"
        code = "unsupported_operation" if block == "disabled" else "conflict"
        assert (body["status"], body["dispatch"]) == ("failed", "not_dispatched")
        assert body["error"]["code"] == code and body["outputs"] is None
        assert body["error"]["message"] == "Capture adapter rejected: " + code


@pytest.mark.parametrize("recover_before_reply", [False, True])
def test_journaled_collision_requires_reconciliation(report, monkeypatch, recover_before_reply):
    target = report.files / NAME
    obstruction = report.workspace / "obstruction"

    with serving(report.workspace) as server:
        server.runtime.sources.checkpoint = obstruct_publication(target)
        invoke = server.runtime.invoke

        def reply(command):
            response = invoke(command)
            if command["op"] == "file.create" and recover_before_reply:
                target.rename(obstruction)
                server.runtime.sources.recover()
            return response

        monkeypatch.setattr(server.runtime, "invoke", reply)
        receipt = publish(server, report, "journaled")
        execution = receipt["refs"]["execution"]
        body = inspect(server, execution)["body"]
        assert target.read_bytes() == (BODY if recover_before_reply else b"obstruction")
    if not recover_before_reply:
        target.rename(obstruction)
    assert obstruction.read_bytes() == b"obstruction"
    with serving(report.workspace) as server:
        assert target.read_bytes() == BODY
        catalog = server.runtime.sources.query(owned=True)
        assert catalog["total"] == 1
        file = catalog["entries"][0]
        assert file["body"]["owner"] == report.writer and file["body"]["path"] == NAME
        captures = server.runtime.sources.query_captures(file=file["ref"])
        assert captures["total"] == 1
        assert captures["entries"][0]["revision"] == sha256(BODY).hexdigest()
        assert publish(server, report, "journaled") == receipt
        assert inspect(server, execution)["body"] == body
        assert (body["status"], body["dispatch"]) == ("interrupted", "unknown")
        assert body["outputs"] is None and body["error"]["code"] == "dispatch_unknown"


@pytest.mark.parametrize("fault", ["lost", "wrong_id", "missing_capture", "bad_ref", "swapped",
                                   "unrelated_capture", "stale_pair", "blocked_count"])
def test_publication_without_valid_acknowledgement_stays_unknown(report, monkeypatch, fault):
    calls = []
    collision = fault in ("stale_pair", "blocked_count")
    with serving(report.workspace) as server:
        invoke = server.runtime.invoke
        if collision:
            first = publish(server, report, "first")["refs"]["execution"]
            prior = {key: output(server, first, key)["value"] for key in ("file", "capture")}
        if fault == "unrelated_capture":
            unrelated = server.runtime.sources.retain(BODY)
            snapshot = inspect(server, unrelated)
            assert snapshot["body"]["file"] is None and snapshot["revision"] == sha256(BODY).hexdigest()

        def interrupt(command):
            receipt = invoke(command)
            if command["op"] != "file.create":
                return receipt
            calls.append((deepcopy(command), deepcopy(receipt)))
            if fault == "lost":
                raise TimeoutError("private diagnostic")
            if fault == "blocked_count":
                server.runtime.sources.database = report.workspace
            elif fault == "stale_pair":
                return {**receipt, "disposition": "accepted", "error": None, "refs": prior}
            elif fault == "wrong_id":
                receipt["command_id"] = "unrelated"
            elif fault == "missing_capture":
                del receipt["refs"]["capture"]
            elif fault == "swapped":
                refs = receipt["refs"]
                refs["file"], refs["capture"] = refs["capture"], refs["file"]
            elif fault == "unrelated_capture":
                receipt["refs"]["capture"] = unrelated
            else:
                receipt["refs"]["file"]["object"] = ""
            return receipt

        monkeypatch.setattr(server.runtime, "invoke", interrupt)
        receipt = publish(server, report, "unacknowledged")
        execution = receipt["refs"]["execution"]
        body = inspect(server, execution)["body"]
        assert (body["status"], body["dispatch"]) == ("interrupted", "unknown")
        assert body["outputs"] is None and body["error"]["code"] == "dispatch_unknown"
        assert "private" not in repr(body)
        assert len(calls) == 1
        inner, actual = calls[0]
        assert inner == {"id": "retain-text:" + execution["object"], "op": "file.create", "args": {
            "owner": report.writer, "relative_path": NAME, "content": REPORT,
            "encoding": "utf-8", "immutable": True}}
        if collision:
            assert actual["disposition"] == "rejected" and actual["error"]["code"] == "path_collision"
            assert RunHistory(server.runtime.workspace).receipt(inner["id"])["refs"] == {}
        else:
            assert actual["disposition"] == "accepted"
    with serving(report.workspace) as server:
        assert publish(server, report, "unacknowledged") == receipt
        assert inspect(server, execution)["body"] == body
        assert (report.files / NAME).read_bytes() == BODY
        refs = prior if collision else actual["refs"]
        captures = server.runtime.sources.query_captures(file=refs["file"])
        assert captures["total"] == 1 and captures["entries"][0]["ref"] == refs["capture"]
        assert api(server, "POST", "/api/read", {"kind": "capture", "capture": refs["capture"]})[
            "value"] == text(REPORT)


def test_declaration_matches_existing_readers_and_is_detached():
    code = {"source": {"workspace": "workspace", "object": "code"}, "entrypoint": "original"}
    declaration = capture_nodes.retain_text_definition(code)
    assert declaration["state"] == EMPTY_STATE and declaration["defaults"] == {}
    assert declaration["execution"] == {"behavior": "explicit", "effects": ["local_commit"]}
    assert declaration["implementation"]["code"]["entrypoint"] == "execute_retain_text"
    assert declaration["ports"] == [port("run", "in", action=True), port("content", "in"),
        port("relative_path", "in"), port("file", schema=saved_output_definition(code, "ref")["ports"][-1]["type"]),
        port("capture", schema=capture_nodes.capture_definition(code, "text")["ports"][0]["type"])]
    declaration["implementation"]["code"]["source"].clear()
    declaration["ports"][1]["type"].clear()
    assert code["source"]["object"] == "code" and code["entrypoint"] == "original"
    assert capture_nodes.retain_text_definition(code)["ports"][1] == port("content", "in")
    with pytest.raises(ApiError, match="Unsupported capture operation"):
        capture_nodes.capture_definition(code, "retain_text")


def test_invalid_envelopes_and_unsafe_name_refuse_before_delegation():
    inputs = {"content": observation(text(REPORT)), "relative_path": observation(text(NAME))}
    context = SimpleNamespace(runtime=SimpleNamespace(invoke=pytest.fail),
                              instance={"workspace": "local", "object": "writer"},
                              execution={"workspace": "local", "object": "run"})
    for invalid, code in [
        ({"content": inputs["content"]}, "invalid_selection"),
        ({**inputs, "relative_path": observation(text("../escape"))}, "invalid_command"),
        ({**inputs, "content": observation(json_value(REPORT))}, "invalid_selection"),
        ({**inputs, "content": {"value": text(REPORT), "sources": [{}]}}, "invalid_selection"),
        ({**inputs, "content": {"value": text(REPORT), "sources": [{"kind": "definition",
            "ref": context.instance, "revision": "r" * 65536}]}}, "size_limit"),
    ]:
        with pytest.raises(DispatchRefused) as failure:
            capture_nodes.execute_retain_text(context, invalid)
        assert failure.value.error["code"] == code


def test_complete_output_map_is_bounded_and_detached(tmp_path, monkeypatch):
    inputs = {"content": observation(text("")), "relative_path": observation(text("no-extension"))}
    with open_workspace(tmp_path) as runtime:
        owner = page(runtime)
        context = SimpleNamespace(runtime=runtime, instance=owner, execution={**owner, "object": "run"})
        invoke, receipt = runtime.invoke, {}

        def acknowledge(command):
            receipt.update(invoke(command))
            return receipt

        monkeypatch.setattr(runtime, "invoke", acknowledge)
        outputs = capture_nodes.execute_retain_text(context, inputs)
        original = deepcopy(receipt["refs"])
        receipt["refs"]["file"]["object"] = "f" * 33000
        receipt["refs"]["capture"]["object"] = "c" * 33000
        assert {key: value["value"] for key, value in outputs.items()} == original
        monkeypatch.setattr(runtime, "invoke", lambda command: receipt)
        with pytest.raises(ApiError) as failure:
            capture_nodes.execute_retain_text(context, inputs)
        assert not isinstance(failure.value, DispatchRefused)
        assert failure.value.error["code"] == "size_limit"
