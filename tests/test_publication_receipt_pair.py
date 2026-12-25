"""Recover a retained File from its command decision, not the writer's outputs."""

from contextlib import contextmanager
from hashlib import sha256
from threading import Event, Thread
from types import SimpleNamespace

import pytest

from plaina import capture_nodes, receipt_selection
from plaina.api import ApiError
from plaina.runtime import open_workspace
from test_capture_nodes import Trace, installed_code
from test_command_receipt_read import lookup
from test_external_nodes import json_value, text
from test_host import api, inspect, serving
from test_receipt_selection import observed, settings
from test_retain_report_file import output, preview
from test_run_history import durable_rows
from test_runtime import add, binding, command, edit, page, put, submit


REPORT = "alpha complete"
NAME = "reports/alpha.txt"


def publish_without_reply(runtime, writer, monkeypatch):
    invoke = runtime.invoke
    publications = []

    def lose_reply(request):
        receipt = invoke(request)
        if request["op"] == "file.create":
            publications.append((request["id"], receipt["disposition"]))
            raise TimeoutError("lost publication reply")
        return receipt

    with monkeypatch.context() as patch:
        patch.setattr(runtime, "invoke", lose_reply)
        execution = submit(runtime, writer, "publish-alpha")["refs"]["execution"]
    command_id = "retain-text:" + execution["object"]
    assert publications == [(command_id, "accepted")]
    return execution, {"workspace": execution["workspace"], "command_id": command_id}


def inventory(store):
    return store.query()["total"], store.query_captures()["total"]


@contextmanager
def readback(workspace, marker, counts, monkeypatch):
    posts, commands = [], []
    with serving(workspace) as server:
        class RecordedHandler(server.RequestHandlerClass):
            def do_POST(self):
                posts.append(self.path)
                super().do_POST()

        server.RequestHandlerClass = RecordedHandler
        runtime = server.runtime
        invoke = runtime.invoke

        def record(request):
            commands.append(request["op"])
            return invoke(request)

        monkeypatch.setattr(runtime, "invoke", record)
        trace = Trace(runtime, monkeypatch)
        before = durable_rows(runtime.workspace.database)
        yield server, trace
        assert posts and posts.count("/api/command") == 0
        assert commands == [] and trace.paths == []
        assert durable_rows(runtime.workspace.database) == before
        assert inventory(runtime.sources) == counts
        assert marker.read_bytes() == b"changed on disk"


def test_read_report_after_lost_file_reply(tmp_path, monkeypatch):
    marker = tmp_path / ".plaina" / "files" / NAME
    digest = sha256(b"alpha complete").hexdigest()
    with open_workspace(tmp_path) as runtime:
        root = page(runtime)
        code = installed_code(runtime, root, "plaina.capture_nodes")
        writer_def = put(runtime, capture_nodes.retain_text_definition(code))
        reader_def = put(runtime, capture_nodes.capture_definition(code, "text"))
        selector_def = put(runtime, receipt_selection.publication_receipt_definition(
            installed_code(runtime, root, "plaina.receipt_selection")))
        writer = edit(runtime, root, [add("writer", writer_def, {
            "content": text(REPORT), "relative_path": text(NAME)})])["refs"]["writer"]
        execution, request = publish_without_reply(runtime, writer, monkeypatch)
        nodes = edit(runtime, root, [add("selector", selector_def, settings(request)),
            add("reader", reader_def), binding(("selector", "capture"), ("reader", "capture"))])["refs"]
        assert marker.read_bytes() == b"alpha complete"
        counts = inventory(runtime.sources)
        [published] = runtime.sources.query(owned=True)["entries"]
        file = published["ref"]
        [initial] = runtime.sources.query_captures(file=file)["entries"]
        capture = initial["ref"]
        pair = {"file": file, "capture": capture}
        assert published["body"]["sha256"] == initial["revision"] == digest
        assert initial["body"] == {"kind": "capture", "file": file, "encoding": "utf-8",
            "sha256": digest, "selection": None, "parent": None, "derived_from": []}
    marker.write_bytes(b"changed on disk")

    selector = nodes["selector"]
    with readback(tmp_path, marker, counts, monkeypatch) as (server, trace):
        result = preview(server, nodes["reader"])
        assert result["value"] == text(REPORT)
        assert result["sources"] == [
            {"kind": "capture", "ref": capture, "revision": digest, "sha256": digest, "encoding": "utf-8"},
            {"kind": "definition", **selector_def}, {"kind": "definition", **reader_def}]
        assert [call for call, reply in trace.reads] == [
            {"kind": "command_receipt", **request}, {"kind": "capture", "capture": capture}]
        decision = api(server, "POST", "/api/read", {"kind": "command_receipt", **request})["value"]
        receipt = decision["value"]["receipt"]
        assert receipt["disposition"] == "accepted" and receipt["refs"] == pair
        expected = {"decision": decision, "ready": json_value(True), "pair": json_value(pair),
                    "file": {"kind": "ref", "value": file}, "capture": {"kind": "capture", "value": capture}}
        for port, value in expected.items():
            assert preview(server, selector, port)["value"] == value
        outer = inspect(server, execution)["body"]
        assert (outer["status"], outer["dispatch"], outer["outputs"]) == ("interrupted", "unknown", None)

    with open_workspace(tmp_path) as runtime:
        retained = submit(runtime, selector, "keep-lookup")["refs"]["execution"]
        edit(runtime, root, [{"kind": "settings", "child": "selector",
            "settings": settings({**request, "command_id": "publish-alpha"})}])
    with readback(tmp_path, marker, counts, monkeypatch) as (server, trace):
        assert preview(server, selector, "ready")["value"] == json_value(False)
        assert preview(server, selector, "pair")["value"] == json_value(None)
        assert preview(server, nodes["reader"], expected=400)["error"]["code"] == "missing_port"
        saved = inspect(server, retained)["body"]
        assert saved["definition"] == selector_def and saved["inputs"] == {"request": observed(request)}
        for port, value in expected.items():
            assert output(server, retained, port) == value
        assert inspect(server, execution)["body"] == outer


def test_only_the_explicit_publication_decision_selects_refs(tmp_path):
    with open_workspace(tmp_path) as runtime:
        owner = page(runtime)
        workspace = owner["workspace"]
        context = SimpleNamespace(runtime=runtime)
        args = {"owner": owner, "relative_path": NAME, "content": REPORT, "encoding": "utf-8", "immutable": True}
        refs = command(runtime, "file.create", args, "literal id ")["refs"]
        rejected = runtime.invoke({"id": "retain-text:collision", "op": "file.create", "args": args})
        assert rejected["error"]["code"] == "path_collision"
        command(runtime, "composition.create", {"name": "Other"}, "retain-text:other")
        for identity, disposition in [("literal id", None), ("retain-text:collision", "rejected"),
                                      ("retain-text:other", "accepted"), ("literal id ", "accepted")]:
            request = {"workspace": workspace, "command_id": identity}
            decision = runtime.read(lookup(workspace, identity))
            receipt = decision["value"]["value"]["receipt"]
            assert (receipt and receipt["disposition"]) == disposition
            result = receipt_selection.execute_publication(context, {"request": observed(request)})
            if identity == "literal id ":
                assert result["pair"] == observed(refs)
            else:
                assert result == {"decision": decision, "ready": observed(False), "pair": observed(None)}
        with pytest.raises(ApiError) as error:
            receipt_selection.execute_publication(context, {"request": observed({**request, "workspace": "other"})})
        assert error.value.error["code"] == "missing_reference"


def test_mismatched_publication_evidence_never_releases_a_typed_ref(tmp_path):
    with open_workspace(tmp_path) as runtime:
        owner = page(runtime)
        args = {"owner": owner, "content": "private report", "encoding": "utf-8", "immutable": True}
        refs = command(runtime, "file.create", {**args, "relative_path": NAME}, "alpha")["refs"]
        other = command(runtime, "file.create", {**args, "relative_path": "beta.txt"})["refs"]
        partial = command(runtime, "source.capture", {
            "file": refs["file"], "selection": {"start": 0, "end": 1}})["refs"]["capture"]
        request = {"workspace": owner["workspace"], "command_id": "alpha"}
        actual = runtime.read({"kind": "command_receipt", **request})["value"]["value"]["receipt"]

        def refused(receipt, inspect_ref=runtime.inspect):
            decision = observed({**request, "receipt": receipt})
            adapter = SimpleNamespace(read=lambda query: decision, inspect=inspect_ref)
            result = receipt_selection.execute_publication(SimpleNamespace(runtime=adapter),
                                                           {"request": observed(request)})
            assert result == {"decision": decision, "ready": observed(False), "pair": observed(None)}
            assert "private report" not in repr(result)

        for invalid in [{"file": refs["capture"], "capture": refs["file"]},
                        {**refs, "capture": other["capture"]}, {**refs, "capture": partial},
                        {**refs, "file": {**refs["file"], "workspace": "other"}}, {**refs, "extra": owner}]:
            refused({**actual, "refs": invalid})
        refused({**actual, "error_code": "conflict"})
        refused(actual, lambda ref: {**runtime.inspect(ref), "ref": owner})
        refused(actual, lambda ref: {**runtime.inspect(ref), "revision": "0" * 64})


def test_pending_peer_publication_conflict_is_preserved_and_pair_recovers(tmp_path, monkeypatch):
    with open_workspace(tmp_path) as runtime:
        root = page(runtime)
        args = {"owner": root, "relative_path": NAME, "content": REPORT,
                "encoding": "utf-8", "immutable": True}
        refs = command(runtime, "file.create", args, "publication")["refs"]
        request = {"workspace": root["workspace"], "command_id": "publication"}
        marker = tmp_path / ".plaina" / "files" / NAME
        counts = inventory(runtime.sources)
        entered, release = Event(), Event()
        sources = runtime.sources
        checkpoint = sources.checkpoint

        def hold_peer(stage):
            if checkpoint is not None:
                checkpoint(stage)
            if stage == "journaled":
                entered.set()
                assert release.wait(10)

        sources.checkpoint = hold_peer
        peer_result = []
        peer = Thread(target=lambda: peer_result.append(runtime.invoke({
            "id": "peer-publication", "op": "file.create", "args": {
                "owner": root, "relative_path": "reports/peer.txt", "content": "peer",
                "encoding": "utf-8", "immutable": True}})))
        peer.start()
        try:
            assert entered.wait(10)
            before = durable_rows(runtime.workspace.database)
            original_inspect = runtime.inspect
            inspected = []

            def record_inspect(ref):
                inspected.append(ref)
                return original_inspect(ref)

            monkeypatch.setattr(runtime, "inspect", record_inspect)
            with pytest.raises(ApiError) as error:
                receipt_selection.execute_publication(
                    SimpleNamespace(runtime=runtime), {"request": observed(request)})
            assert error.value.error["code"] == "conflict"
            assert error.value.error["message"] == "Pending File publication; call recover before using Files"
            assert inspected == [refs["file"]]
            assert durable_rows(runtime.workspace.database) == before
            assert marker.read_bytes() == REPORT.encode()
        finally:
            release.set()
            peer.join(timeout=10)
            assert not peer.is_alive()
        assert peer_result[0]["disposition"] == "accepted"
        sources.checkpoint = checkpoint
        recovered = receipt_selection.execute_publication(
            SimpleNamespace(runtime=runtime), {"request": observed(request)})
        assert recovered["ready"] == observed(True)
        assert recovered["pair"] == observed(refs)
        assert inventory(sources) == (counts[0] + 1, counts[1] + 1)
        assert runtime.inspect(refs["file"])["ref"] == refs["file"]
        assert runtime.inspect(refs["capture"])["ref"] == refs["capture"]
        assert marker.read_bytes() == REPORT.encode()


def test_invalid_publication_requests_fail_before_lookup():
    request = {"workspace": "w", "command_id": "alpha"}
    for invalid, code in [(observed({**request, "port": "file"}), "invalid_selection"),
                          (observed({"workspace": "w"}), "invalid_selection"),
                          (observed({**request, "command_id": ""}), "invalid_selection"),
                          ({"value": text("alpha"), "sources": []}, "invalid_selection"),
                          (observed({**request, "command_id": "a" * 65536}), "size_limit")]:
        with pytest.raises(ApiError) as error:
            receipt_selection.execute_publication(None, {"request": invalid})
        assert error.value.error["code"] == code
