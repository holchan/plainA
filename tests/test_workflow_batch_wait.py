"""Wait for local submissions, then read native report evidence after reopen."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from copy import deepcopy
import hashlib
import json
from queue import Queue
import sqlite3
from threading import Event, TIMEOUT_MAX
from types import SimpleNamespace

import pytest

from plaina import scheduler as scheduler_module
from plaina.durable_queue import DurableQueue
from plaina.external_operations import ExternalOperation
from plaina.runtime import open_workspace
from plaina.scheduler import DurableQueueAdapter, Observation, Scheduler
from test_external_nodes import Provider, json_value, node, text
from test_host import api, serving
from test_run_history import durable_rows
from test_runtime import TEXT, page
from test_scheduler_workflow_withdraw import installed_code


class Reports(Provider):
    def __init__(self):
        super().__init__()
        self.description["outputs"] = {"report": TEXT}

    def invoke(self, request):
        self.calls.append(deepcopy(request))
        if request["inputs"]["text"]["value"] == text("manifest A"):
            return {**self.observation(request, "running"), "handle": {"job": "J7"}}
        return {**self.observation(request, "succeeded"), "handle": {"job": "J8"},
                "outputs": {"report": {"value": text("ready"), "sources": []}}}


@contextmanager
def report_workspace(root, provider):
    with serving(root) as server:
        artifact = api(server)["artifact_sha256"]
    operation = ExternalOperation(provider, "transform")
    with open_workspace(root, capabilities={"tool": operation}) as runtime:
        code = installed_code(runtime)
        assert artifact == code[1]
        placed, definition = node(runtime, page(runtime), operation)
        target = {"node": placed, "port": "run"}

        def command(name):
            return {"id": name, "op": "execution.submit", "args": {
                "target": target, "expected_definition": definition["revision"],
                "inputs": {"in.text": text("manifest " + name)}, "parent": None}}

        yield runtime, command, definition, code


@contextmanager
def reader(root, expected_requests):
    requests = []
    with serving(root) as server:
        class RecordingHandler(server.RequestHandlerClass):
            def parse_request(self):
                parsed = super().parse_request()
                if parsed:
                    requests.append((self.command, self.path))
                return parsed

        server.RequestHandlerClass = RecordingHandler
        yield server
    assert requests == expected_requests


def expected_report(database, code, definition, result, status, job):
    execution = result.value["refs"]["execution"]
    manifest = "manifest " + result.id
    with closing(sqlite3.connect(database)) as connection:
        assert connection.execute("SELECT sha256,artifact,source FROM code").fetchall() == [code]
        [(capture, digest)] = connection.execute(
            "SELECT id,digest FROM source_captures JOIN source_bodies USING(digest) WHERE body=?",
            (manifest.encode(),))
        [(revision,)] = connection.execute("SELECT revision FROM objects WHERE id=?",
                                           (definition["ref"]["object"],))
        [(stored,)] = connection.execute("SELECT body FROM receipts WHERE id=?", (result.id,))
        [(body,)] = connection.execute(
            "SELECT body FROM objects JOIN executions USING(id) WHERE kind='execution' AND id=?",
            (execution["object"],))
    assert digest == hashlib.sha256(manifest.encode()).hexdigest()
    assert revision == definition["revision"]
    assert json.loads(stored) == result.value == {
        "command_id": result.id, "disposition": "accepted", "refs": {"execution": execution},
        "cursor": result.value["cursor"], "error": None}
    source = {"kind": "capture", "ref": {"workspace": execution["workspace"], "object": capture},
              "revision": digest, "sha256": digest, "encoding": "utf-8"}
    inputs = {"value": text(manifest), "sources": [source]}
    identity = {"provider_id": "fixture.tool", "operation_id": "transform",
                "invocation_id": execution["object"]}
    request = {**identity, "expected_revision": "v1", "preconditions": {"authorized": True},
               "inputs": {"text": inputs}}
    outputs = {"report": {"value": text("ready"), "sources": []}} if status == "succeeded" else None
    native = {**identity, "revision": "native-7", "handle": {"job": job}, "status": status,
              "outputs": outputs, "error": None}
    evidence = {"contract": "plaina.external-operation/1", "request": request,
                "dispatch": "observed", "native": native, "error": None}
    sources = [source, {"kind": "definition", **definition}]
    observation = {"value": json_value(evidence), "sources": sources}
    record = json.loads(body)
    assert record["command_id"] == result.id and record["definition"] == definition
    assert record["inputs"]["in.text"] == inputs
    expected = {"evidence": observation}
    if outputs:
        expected["out.report"] = {"value": text("ready"), "sources": sources}
    assert record["outputs"] == expected
    return request, observation


def test_all_reports_reopen(tmp_path):
    root, store = tmp_path / "workspace", tmp_path / "queue.db"
    provider = Reports()
    held, release = Event(), Event()
    callbacks, receipts = [], {}
    with report_workspace(root, provider) as (runtime, command, definition, code), DurableQueue(store) as queue:
        database = runtime.workspace.database

        def submit(item):
            name = item["id"]
            callbacks.append(name)
            if name == "other":
                return "unrelated"
            if name == "A":
                held.set()
                assert release.wait(15)
            receipts[name] = runtime.invoke(item["payload"])
            return receipts[name]

        def clock():
            return 10

        scheduler = Scheduler(DurableQueueAdapter(queue, clock=clock), submit, concurrency=2, clock=clock)
        scheduler.admit("A", command("A"))
        scheduler.start()
        try:
            assert held.wait(5)
            scheduler.admit("B", command("B"))
            scheduler.admit("other", {})
            assert scheduler.wait("B", 5).status == "completed"
            assert scheduler.wait("other", 5).value == "unrelated"
            before = queue.snapshot()
            with pytest.raises(TimeoutError):
                scheduler.wait_all(["A", "B"], 0)
            assert queue.snapshot() == before and list(receipts) == ["B"]
            assert len(provider.calls) == 1
            release.set()
            batch = scheduler.wait_all(["A", "B"], timeout=10)
        finally:
            release.set()
            scheduler.stop()
        assert scheduler.error is None and callbacks == ["A", "B", "other"]
        snapshot = queue.snapshot()
        assert snapshot.revision == 9
        assert type(batch) is tuple and tuple(item.id for item in batch) == ("A", "B")
        for result, row in zip(batch, snapshot.items[:2], strict=True):
            [attempt] = row["attempts"]
            assert row["state"] == attempt["state"] == "completed"
            assert attempt["evidence"] == {"scheduler": "callback_completed"}
            projected = dict(row, status="completed", lease=None, evidence=attempt["evidence"])
            assert result == Observation(row["id"], "completed", projected, receipts[row["id"]])
            assert result.value is receipts[row["id"]]
            result.item["attempts"][0]["evidence"].clear()
            assert scheduler.inspect(result.id).item == projected

    first, second = batch
    request_a, running = expected_report(database, code, definition, first, "running", "J7")
    request_b, succeeded = expected_report(database, code, definition, second, "succeeded", "J8")
    assert provider.calls == [request_b, request_a]
    saved = durable_rows(database)
    with reader(root, [("POST", "/api/read")] * 2) as server:
        observed = [api(server, "POST", "/api/read", {
            "kind": "execution_output", "execution": result.value["refs"]["execution"],
            "port": "evidence"}) for result in batch]
        assert observed == [running, succeeded]
    assert durable_rows(database) == saved
    with DurableQueue(store) as reopened:
        fresh = Scheduler(DurableQueueAdapter(reopened), lambda item: callbacks.append(item["id"]))
        with pytest.raises(KeyError):
            fresh.wait_all(["A", "B"], 0)
        assert not fresh.started and fresh.history() == ()
        assert reopened.snapshot() == snapshot
    assert callbacks == ["A", "B", "other"] and provider.calls == [request_b, request_a]
    assert provider.reads == provider.cancels == []


def test_unknown_batch_member(tmp_path):
    root, store = tmp_path / "workspace", tmp_path / "queue.db"
    provider, callbacks = Reports(), []
    lost = ConnectionError("lost completion acknowledgement")
    failure = ValueError("invalid local job")

    class LostAck(DurableQueueAdapter):
        def complete(self, item_id, *, lease_id, evidence):
            super().complete(item_id, lease_id=lease_id, evidence=evidence)
            raise lost

    with report_workspace(root, provider) as (runtime, command, definition, code), DurableQueue(store) as queue:
        database = runtime.workspace.database

        def submit(item):
            callbacks.append(item["id"])
            if item["id"] == "invalid":
                raise failure
            return runtime.invoke(item["payload"])

        scheduler = Scheduler(LostAck(queue), submit)
        scheduler.admit("A", command("A"))
        scheduler.admit("invalid", {})
        with scheduler:
            unknown, failed = scheduler.wait_all(("A", "invalid"), 10)
        assert unknown.status == "unknown" and unknown.error is unknown.settlement_error is lost
        assert unknown.callback_error is None and unknown.item["status"] == "leased"
        assert failed.status == "failed" and failed.error is failed.callback_error is failure
        assert failed.settlement_error is None and failed.value is None
        snapshot = queue.snapshot()
        assert snapshot.revision == 6 and [row["state"] for row in snapshot.items] == ["completed", "failed"]
        assert scheduler.wait_all(["invalid", "A"], 0) == (failed, unknown)

    request, _ = expected_report(database, code, definition, unknown, "running", "J7")
    saved = durable_rows(database)
    with reader(root, [("GET", "/api/telemetry")]) as server:
        [report] = api(server, path="/api/telemetry")["executions"]
        assert report["command_id"] == "A" and report["ref"] == unknown.value["refs"]["execution"]
        assert report["definition"] == definition and report["status"] == "succeeded"
    assert durable_rows(database) == saved
    with DurableQueue(store) as reopened:
        assert reopened.snapshot() == snapshot
    assert callbacks == ["A", "invalid"] and provider.calls == [request]
    assert provider.reads == provider.cancels == []


def test_recovery_wakes_waiting_batch_before_start(tmp_path, monkeypatch):
    store = tmp_path / "queue.db"
    callbacks, waiting = [], Event()
    with DurableQueue(store) as queue, ThreadPoolExecutor(max_workers=1) as observer:
        scheduler = Scheduler(DurableQueueAdapter(queue, clock=lambda: 10),
                              lambda item: callbacks.append(item["id"]), clock=lambda: 10)
        scheduler.admit("B", {})
        assert scheduler.withdraw("B")
        scheduler.admit("A", {})
        native_wait = scheduler._condition.wait

        def trace_wait(timeout):
            waiting.set()
            return native_wait(timeout)

        monkeypatch.setattr(scheduler._condition, "wait", trace_wait)
        try:
            batch = observer.submit(scheduler.wait_all, ["A", "B"], 30)
            assert waiting.wait(5)
            with scheduler._condition:
                assert not batch.done()
            with DurableQueue(store) as other:
                claim = other.claim(expected_revision=other.snapshot().revision,
                                    claimant="other", now=10, lease_seconds=60)
                [item] = claim.items
                assert item["id"] == "A"
                other.settle("A", expected_revision=claim.revision, token=item["attempts"][0]["token"],
                             outcome="unknown", evidence={"reply": "lost"}, now=10)
            before = queue.snapshot()
            [recovered] = scheduler.recover()
            unknown, cancelled = batch.result(timeout=5)
            assert unknown == recovered and unknown.status == "unknown"
            assert unknown.id == "A" and unknown.item["evidence"] == {"reply": "lost"}
            assert (cancelled.id, cancelled.status) == ("B", "cancelled")
            assert queue.snapshot() == before and callbacks == [] and not scheduler.started
        finally:
            scheduler.stop()


def test_forget_then_readback_invalidates_only_the_original_wait(tmp_path, monkeypatch):
    waiting, held, release = Event(), Event(), Event()
    callbacks = []
    receipt = {"disposition": "accepted"}

    def submit(item):
        callbacks.append(item["id"])
        if item["id"] == "B":
            held.set()
            assert release.wait(15)
        return receipt

    with DurableQueue(tmp_path / "queue.db") as queue, ThreadPoolExecutor(max_workers=1) as observer:
        scheduler = Scheduler(DurableQueueAdapter(queue), submit)
        scheduler.admit("A", {})
        scheduler.admit("B", {})
        with scheduler:
            try:
                assert held.wait(5)
                assert scheduler.inspect("A").value is receipt
                before = queue.snapshot()
                native_wait = scheduler._condition.wait

                def trace_wait(timeout):
                    waiting.set()
                    return native_wait(timeout)

                monkeypatch.setattr(scheduler._condition, "wait", trace_wait)
                batch = observer.submit(scheduler.wait_all, ["A", "B"], 10)
                assert waiting.wait(5)
                with scheduler._condition:
                    assert scheduler.forget("A").value is receipt
                    with pytest.raises(KeyError):
                        scheduler.inspect("A")
                    restored = scheduler.reconcile("A", outcome="completed")
                    assert restored.value is None and queue.snapshot() == before
                release.set()
                error = batch.exception(timeout=5)
                assert isinstance(error, KeyError) and error.args == ("A",)
                first, second = scheduler.wait_all(["A", "B"], 5)
                assert first == restored and second.value is receipt
            finally:
                release.set()
        assert callbacks == ["A", "B"]
        assert all(len(row["attempts"]) == 1 for row in queue.snapshot().items)


def test_one_budget_and_recheck_entire_frozen_selection(tmp_path, monkeypatch):
    with DurableQueue(tmp_path / "queue.db") as queue:
        scheduler = Scheduler(DurableQueueAdapter(queue), lambda item: pytest.fail("unexpected dispatch"))
        selection = ["first", "last"]
        for name in selection:
            scheduler.admit(name, {})
        waits = Queue()
        native_wait = scheduler._condition.wait
        clock = SimpleNamespace(now=0)
        monkeypatch.setattr(scheduler_module, "time", SimpleNamespace(monotonic=lambda: clock.now))

        def trace_wait(timeout):
            waits.put(timeout)
            return native_wait(timeout)

        monkeypatch.setattr(scheduler._condition, "wait", trace_wait)
        with ThreadPoolExecutor(max_workers=1) as observer:
            try:
                batch = observer.submit(scheduler.wait_all, selection, 8)
                assert waits.get(timeout=5) == 8
                with scheduler._condition:
                    selection.clear()
                    clock.now = 3
                    assert scheduler.cancel("first")
                assert waits.get(timeout=5) == 5
                with scheduler._condition:
                    clock.now = 8
                    scheduler._condition.notify_all()
                assert type(batch.exception(timeout=5)) is TimeoutError
                assert scheduler.inspect("last").status == "accepted" and not scheduler.started

                batch = observer.submit(scheduler.wait_all, ("first", "last"), 10**1000)
                assert waits.get(timeout=5) == TIMEOUT_MAX
                with scheduler._condition:
                    scheduler.forget("first")
                    assert scheduler.cancel("last")
                error = batch.exception(timeout=5)
                assert isinstance(error, KeyError) and error.args == ("first",)
            finally:
                scheduler.stop(cancel_pending=True)
        assert all(len(row["attempts"]) == 1 for row in queue.snapshot().items)


def test_batch_admission_and_callback_restriction(tmp_path):
    def callback(item):
        with pytest.raises(RuntimeError, match="cannot wait"):
            scheduler.wait_all(["cancelled", item["id"]], 0)
        return scheduler.wait_all(("cancelled",))

    with DurableQueue(tmp_path / "queue.db") as queue:
        scheduler = Scheduler(DurableQueueAdapter(queue), callback, max_history=2)
        scheduler.admit("cancelled", {})
        assert scheduler.cancel("cancelled")
        scheduler.admit("pending", {})
        before = queue.snapshot()
        for invalid in ([], "pending", [""], ["\ud800"], ["pending", "pending"], ["a", "b", "c"]):
            with pytest.raises(ValueError):
                scheduler.wait_all(invalid, 0)
        for timeout in (True, -1, float("inf"), float("nan")):
            with pytest.raises(ValueError):
                scheduler.wait_all(["cancelled"], timeout)
        with pytest.raises(KeyError):
            scheduler.wait_all(["pending", "absent"], 0)
        assert queue.snapshot() == before and not scheduler.started
        with scheduler:
            cancelled, completed = scheduler.wait_all(["cancelled", "pending"], 5)
        assert cancelled.status == "cancelled" and completed.status == "completed", completed.error
        assert completed.value == (cancelled,)
