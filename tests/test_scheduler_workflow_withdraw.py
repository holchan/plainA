"""Withdraw waiting submissions; inspect the one retained report without replay."""

from contextlib import closing
import hashlib
from importlib import metadata
import json
from pathlib import Path
import sqlite3
from threading import Event
from urllib.parse import urlsplit
from urllib.request import url2pathname
from zipfile import ZipFile

import pytest

from plaina import external_nodes, scheduler as scheduler_module
from plaina.durable_queue import DurableQueue, QueueError, Record
from plaina.external_operations import ExternalOperation
from plaina.runtime import open_workspace
from plaina.scheduler import (DurableQueueAdapter, Scheduler, SchedulerCapacityError,
                              SchedulerClosed, SchedulerError, SchedulerUnknown)
from test_external_nodes import Provider, node, text
from test_host import api, serving
from test_run_history import durable_rows
from test_runtime import page
from test_scheduler import QueueDouble


def installed_code(runtime):
    artifact = runtime.describe()["artifact_sha256"]
    assert artifact is not None, "Install the candidate wheel into a scratch target"
    distribution = metadata.distribution("plaina")
    location = urlsplit(json.loads(distribution.read_text("direct_url.json"))["url"])
    assert location.scheme == "file" and location.netloc in {"", "localhost"}
    wheel = Path(url2pathname(location.path))
    assert hashlib.sha256(wheel.read_bytes()).hexdigest() == artifact
    with ZipFile(wheel) as archive:
        for module in (scheduler_module, external_nodes):
            path = Path(module.__file__).resolve()
            member = "plaina/" + path.name
            assert path == Path(distribution.locate_file(member)).resolve()
            assert path.read_bytes() == archive.read(member)
        source = archive.read("plaina/external_nodes.py")
    return hashlib.sha256(source).hexdigest(), artifact, source


def read_report(database, workspace, code, definition, target, receipt):
    with closing(sqlite3.connect(database)) as connection:
        assert connection.execute("SELECT count(*) FROM executions").fetchone() == (1,)
        [(identity, revision, body)] = connection.execute(
            "SELECT id,revision,body FROM objects JOIN executions USING(id) WHERE kind='execution'")
        [(stored,)] = connection.execute(
            "SELECT body FROM receipts WHERE id IN ('report-obsolete','report-current')")
        assert connection.execute("SELECT sha256,artifact,source FROM code").fetchall() == [code]
        [(capture, digest)] = connection.execute(
            "SELECT id,digest FROM source_captures JOIN source_bodies USING(digest) WHERE body=?",
            (b"report-current",))
        [(definition_revision,)] = connection.execute(
            "SELECT revision FROM objects WHERE id=?", (definition["ref"]["object"],))
    execution = {"workspace": workspace, "object": identity}
    assert json.loads(stored) == receipt
    assert receipt == {"command_id": "report-current", "disposition": "accepted",
                       "refs": {"execution": execution}, "cursor": receipt["cursor"], "error": None}
    assert definition["revision"] == definition_revision
    record = json.loads(body)
    assert record["command_id"] == "report-current" and record["target"] == target
    assert record["definition"] == definition and record["parent"] is None
    assert record["status"] == "succeeded" and record["dispatch"] == "observed"
    assert digest == hashlib.sha256(b"report-current").hexdigest()
    source = {"kind": "capture", "ref": {"workspace": workspace, "object": capture},
              "revision": digest, "sha256": digest, "encoding": "utf-8"}
    inputs = {"value": text("report-current"), "sources": [source]}
    assert record["inputs"]["in.text"] == inputs
    operation = {"provider_id": "fixture.tool", "operation_id": "transform", "invocation_id": identity}
    request = {**operation, "expected_revision": "v1", "preconditions": {"authorized": True},
               "inputs": {"text": inputs}}
    native = {**operation, "revision": "native-7", "handle": {"job": "job-1"}, "status": "succeeded",
              "outputs": {"text": {"value": text("REPORT-CURRENT"), "sources": []}}, "error": None}
    evidence = {"contract": "plaina.external-operation/1", "request": request,
                "dispatch": "observed", "native": native, "error": None}
    sources = [source, {"kind": "definition", **definition}]
    assert record["outputs"] == {
        "evidence": {"value": {"kind": "json", "value": evidence}, "sources": sources},
        "out.text": {"value": text("REPORT-CURRENT"), "sources": sources}}
    return request, execution, revision


def test_withdraw_obsolete_run_behind_current_report(tmp_path):
    root, store = tmp_path / "workspace", tmp_path / "queue.db"
    provider = Provider()
    operation = ExternalOperation(provider, "transform")
    callbacks = []
    with open_workspace(root, capabilities={"tool": operation}) as runtime, DurableQueue(store) as queue:
        workspace, database = runtime.workspace.id, runtime.workspace.database
        code = installed_code(runtime)
        placed, definition = node(runtime, page(runtime), operation)
        target = {"node": placed, "port": "run"}

        def submit(item):
            callbacks.append(item["id"])
            return runtime.invoke(item["payload"])

        scheduler = Scheduler(DurableQueueAdapter(queue), submit, max_history=2)
        for name, priority in (("report-obsolete", 0), ("report-current", 10)):
            command = {"id": name, "op": "execution.submit", "args": {
                "target": target, "expected_definition": definition["revision"],
                "inputs": {"in.text": text(name)}, "parent": None}}
            scheduler.admit(name, command, priority=priority, queued_at=0)
        before = queue.snapshot()
        assert before.revision == 2
        assert scheduler.withdraw("report-obsolete") is True
        obsolete = dict(before.items[0], state="cancelled")
        assert queue.snapshot().items == (obsolete, before.items[1])
        assert queue.snapshot().revision == 3 and obsolete["attempts"] == []
        withdrawn = scheduler.wait_any(["report-current", "report-obsolete"], timeout=0)
        assert withdrawn.status == "cancelled" and withdrawn.id == "report-obsolete"
        assert withdrawn.item == dict(obsolete, status="cancelled", lease=None, evidence=None)
        assert scheduler.withdraw("report-obsolete") is False
        with pytest.raises(SchedulerCapacityError):
            scheduler.admit("extra", {})
        assert callbacks == provider.calls == provider.reads == provider.cancels == []
        scheduler.start()
        try:
            result = scheduler.wait("report-current", timeout=10)
        finally:
            scheduler.stop()
        assert scheduler.error is None and result.status == "completed", result.error
        assert callbacks == ["report-current"]

    with DurableQueue(store) as reopened:
        snapshot = reopened.snapshot()
        assert snapshot.revision == 5
        cancelled, completed = snapshot.items
        assert cancelled == obsolete and cancelled["attempts"] == []
        assert completed["id"] == "report-current" and completed["state"] == "completed"
        [attempt] = completed["attempts"]
        assert attempt["state"] == "completed" and attempt["evidence"] == {"scheduler": "callback_completed"}

    request, execution, revision = read_report(database, workspace, code, definition, target, result.value)
    assert provider.calls == [request] and provider.reads == provider.cancels == []
    before_read = durable_rows(database)
    trace = []
    with serving(root) as server:
        class TraceHandler(server.RequestHandlerClass):
            def parse_request(self):
                parsed = super().parse_request()
                if parsed:
                    trace.append((self.command, self.path))
                return parsed

        server.RequestHandlerClass = TraceHandler
        telemetry = api(server, path="/api/telemetry")
    assert trace == [("GET", "/api/telemetry")]
    [report] = telemetry["executions"]
    assert telemetry["next_cursor"] is None
    assert report["command_id"] == "report-current" and report["ref"] == execution
    assert report["revision"] == revision and report["definition"] == definition
    assert report["target"] == target and report["status"] == "succeeded"
    assert report["dispatch"] == "observed"
    assert report["receipt"] == {"command_id": "report-current", "disposition": "accepted",
                                 "refs": {"execution": execution}, "cursor": result.value["cursor"],
                                 "error_code": None}
    assert durable_rows(database) == before_read
    assert provider.calls == [request] and provider.reads == provider.cancels == []


def test_competing_claim_and_stale_revision_do_not_invent_withdrawal(tmp_path):
    store = tmp_path / "queue.db"

    class RacingQueue(DurableQueue):
        def cancel(self, item_id, *, expected_revision):
            if item_id == "waiting":
                other.enqueue([Record("extra", {}, queued_at=0)], expected_revision=expected_revision)
            return super().cancel(item_id, expected_revision=expected_revision)

    with RacingQueue(store) as queue, DurableQueue(store) as other:
        scheduler = Scheduler(DurableQueueAdapter(queue), lambda item: pytest.fail("unexpected dispatch"))
        scheduler.admit("claimed", {}, queued_at=0)
        scheduler.admit("waiting", {}, queued_at=0)
        claim = other.claim(expected_revision=2, claimant="elsewhere", now=0, lease_seconds=10)
        assert claim.items[0]["id"] == "claimed"
        for name, code in (("claimed", "item_not_editable"), ("waiting", "stale_revision")):
            prior = scheduler.inspect(name)
            with pytest.raises(QueueError, match=code):
                scheduler.withdraw(name)
            assert scheduler.inspect(name) == prior and prior.status == "accepted"
        scheduler.stop()
        assert queue.snapshot().revision == 4
        assert queue.inspect("claimed").item == claim.items[0]
        waiting = queue.inspect("waiting").item
        assert waiting["state"] == "queued" and waiting["attempts"] == []
        with pytest.raises(SchedulerClosed):
            scheduler.withdraw("waiting")


def test_lost_ack_requires_matching_attempt_free_readback(tmp_path):
    lost = ConnectionError("withdrawal acknowledgement lost")

    class LostAck(DurableQueue):
        def cancel(self, item_id, **kwargs):
            super().cancel(item_id, **kwargs)
            raise lost

    class UncertainReadback(DurableQueueAdapter):
        mismatch = None

        def inspect(self, item_id):
            row = super().inspect(item_id)
            return dict(row, **self.mismatch) if self.mismatch else row

    with LostAck(tmp_path / "queue.db") as queue:
        adapter = UncertainReadback(queue)
        scheduler = Scheduler(adapter, lambda item: pytest.fail("unexpected callback"))
        scheduler.admit("report", {"name": "draft"})
        with pytest.raises(SchedulerUnknown) as failure:
            scheduler.withdraw("report")
        assert failure.value.cause is lost
        committed = queue.inspect("report")
        assert committed.revision == 2 and committed.item["state"] == "cancelled"
        assert committed.item["attempts"] == []
        assert scheduler.withdraw("report") is False
        for mismatch in ({"sequence": 99}, {"attempts": [{"state": "failed"}]}, {"status": "queued"}):
            adapter.mismatch = mismatch
            with pytest.raises(SchedulerError, match="does not confirm"):
                scheduler.reconcile("report", outcome="cancelled")
            assert scheduler.wait("report", 0).status == "unknown"
        adapter.mismatch = None
        result = scheduler.reconcile("report", outcome="cancelled")
        assert result.status == "cancelled" and result.error is lost
        assert result.item == dict(committed.item, status="cancelled", lease=None, evidence=None)
        scheduler.stop()
        assert queue.inspect("report") == committed


def test_withdrawal_requires_complete_original_fields_in_ack_and_readback(tmp_path):
    missing_fields = {"payload", "sequence", "queued_at"}

    class IncompleteWithdrawal(DurableQueueAdapter):
        omit = set(missing_fields)

        def withdraw(self, item_id):
            row = super().withdraw(item_id)
            return {key: value for key, value in row.items() if key not in self.omit}

        def inspect(self, item_id):
            row = super().inspect(item_id)
            if row["status"] == "cancelled":
                return {key: value for key, value in row.items() if key not in self.omit}
            return row

    with DurableQueue(tmp_path / "withdrawal.db") as queue:
        adapter = IncompleteWithdrawal(queue)
        scheduler = Scheduler(adapter, lambda item: pytest.fail("unexpected callback"))
        scheduler.admit("report", {"name": "draft"})
        with pytest.raises(SchedulerUnknown):
            scheduler.withdraw("report")
        assert scheduler.inspect("report").status == "unknown"
        with pytest.raises(SchedulerError, match="original unclaimed withdrawal"):
            scheduler.reconcile("report", outcome="cancelled")
        assert scheduler.inspect("report").status == "unknown"
        adapter.omit = set()
        result = scheduler.reconcile("report", outcome="cancelled")
        assert result.status == "cancelled"
        assert result.item["payload"] == {"name": "draft"}
        assert result.item["attempts"] == []
        scheduler.stop()


def test_withdraw_waiting_respects_running_callback_and_unsupported_adapter(tmp_path):
    unsupported = Scheduler(QueueDouble(), lambda item: None)
    unsupported.admit("waiting", {})
    with pytest.raises(SchedulerError, match="does not support durable withdrawal"):
        unsupported.withdraw("waiting")
    assert unsupported.inspect("waiting").status == "accepted"
    unsupported.stop()

    entered, release = Event(), Event()
    calls = []

    def callback(item):
        calls.append(item["id"])
        entered.set()
        assert release.wait(10)
        return "original result"

    with DurableQueue(tmp_path / "queue.db") as queue:
        scheduler = Scheduler(DurableQueueAdapter(queue), callback, concurrency=1)
        scheduler.admit("running", {}, priority=10)
        scheduler.admit("waiting", {})
        scheduler.start()
        try:
            assert entered.wait(5)
            running = queue.inspect("running").item
            assert scheduler.withdraw("running") is False
            assert scheduler.withdraw("waiting") is True
            assert queue.inspect("running").item == running
        finally:
            release.set()
            scheduler.stop()
        assert calls == ["running"] and scheduler.error is None
        assert scheduler.wait("running", 0).value == "original result"
        assert scheduler.wait("waiting", 0).status == "cancelled"


def test_withdraw_selected_head_does_not_end_drain_before_next_submission(tmp_path):
    selected, release = Event(), Event()
    calls = []

    class PausedSelection(DurableQueueAdapter):
        def ordered(self, **kwargs):
            order = super().ordered(**kwargs)
            if not selected.is_set():
                selected.set()
                assert release.wait(10)
            return order

    with DurableQueue(tmp_path / "queue.db") as queue:
        scheduler = Scheduler(PausedSelection(queue), lambda item: calls.append(item["id"]),
                              concurrency=1)
        scheduler.admit("old", {}, priority=10)
        scheduler.admit("retained", {})
        scheduler.start()
        try:
            assert selected.wait(5)
            assert scheduler.withdraw("old")
            scheduler.stop(wait=False)
        finally:
            release.set()
            scheduler.stop()
        assert scheduler.error is None
        assert calls == ["retained"]
        assert queue.inspect("old").item["attempts"] == []
        assert queue.inspect("retained").item["state"] == "completed"
