"""Behavioral boundaries for the explicit durable-queue scheduler."""

from __future__ import annotations

from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from copy import deepcopy
from fractions import Fraction
import os
from pathlib import Path
from queue import Queue
import sqlite3
import subprocess
import sys
import textwrap
from threading import Event, Lock
import threading
import time
from types import SimpleNamespace

import pytest

from plaina.execution import OutcomeUnknown
from plaina.queue_policy import Item, Policy, order
from plaina.scheduler import (
    DurableQueueAdapter,
    Scheduler,
    SchedulerCapacityError,
    SchedulerClosed,
    SchedulerError,
    SchedulerUnknown,
)


class QueueRefusal(RuntimeError):
    def __init__(self, code, message):
        self.code = code
        super().__init__(message)


class QueueDouble:
    """Thread-safe adapter double; it provides no persistence evidence."""

    def __init__(self, *, max_items=32, interrupted=()):
        self.max_items = max_items
        self.items = OrderedDict()
        self.lock = Lock()
        for item_id in interrupted:
            self.items[item_id] = {
                "id": item_id, "priority": 0, "queued_at": 0, "sequence": 0,
                "payload": {"value": item_id}, "status": "unknown",
                "lease": None, "evidence": {"recovered": True},
            }

    def enqueue(self, record):
        with self.lock:
            if len(self.items) >= self.max_items:
                raise QueueRefusal("capacity", "queue item budget is exhausted")
            if record["id"] in self.items:
                raise QueueRefusal("duplicate_identity", "item identity already exists")
            item = dict(record, status="queued", lease=None, evidence=None)
            self.items[item["id"]] = item
            return dict(item)

    def ordered(self, *, now, aging_seconds=30, max_items=None):
        with self.lock:
            rows = [dict(item) for item in self.items.values() if item["status"] == "queued"]
        return order(
            (Item(row["id"], row["priority"], row["queued_at"], row["sequence"])
             for row in rows),
            Fraction(str(now)),
            Policy(Fraction(str(aging_seconds)), max_items=max(1, len(rows) or 1)),
        )

    def claim(self, item_id, *, claimant, lease_seconds, now, lease_id):
        with self.lock:
            item = self.items[item_id]
            if item["status"] != "queued":
                raise QueueRefusal("not_eligible", "item is not available")
            item["status"] = "leased"
            item["lease"] = {"id": lease_id, "claimant": claimant,
                             "expires_at": now + lease_seconds}
            return dict(item)

    def _settle(self, item_id, *, status, lease_id, evidence):
        with self.lock:
            item = self.items[item_id]
            if item["status"] != "leased" or item["lease"]["id"] != lease_id:
                raise QueueRefusal("conflict", "lease does not match")
            item["status"] = status
            item["evidence"] = evidence
            item["lease"] = None
            return dict(item)

    def complete(self, item_id, *, lease_id, evidence=None):
        return self._settle(item_id, status="completed", lease_id=lease_id, evidence=evidence)

    def fail(self, item_id, *, lease_id, evidence=None):
        return self._settle(item_id, status="failed", lease_id=lease_id, evidence=evidence)

    def mark_unknown(self, item_id, *, lease_id, evidence=None):
        return self._settle(item_id, status="unknown", lease_id=lease_id, evidence=evidence)

    def cancel(self, item_id):
        with self.lock:
            item = self.items[item_id]
            if item["status"] != "queued":
                raise QueueRefusal("not_eligible", "item is already claimed")
            item["status"] = "cancelled"
            return dict(item)

    def snapshot(self, *, status=None):
        with self.lock:
            return tuple(dict(item) for item in self.items.values()
                         if status is None or item["status"] == status)

    def recover(self):
        return self.snapshot(status="unknown")

    def reconcile(self, item_id, *, outcome, evidence=None):
        with self.lock:
            item = self.items[item_id]
            if item["status"] != "unknown":
                raise QueueRefusal("not_reconcilable", "item is not unknown")
            item["status"] = outcome
            item["evidence"] = evidence
            return dict(item)


def test_concurrency_order_and_admission_bounds_are_visible(tmp_path):
    queue = QueueDouble(max_items=8)
    entered, release = Event(), Event()
    lock = Lock()
    active = maximum = 0

    def callback(item):
        nonlocal active, maximum
        with lock:
            active += 1
            maximum = max(maximum, active)
            if active == 2:
                entered.set()
        assert release.wait(5)
        (tmp_path / f'{item["id"]}.txt').write_text(str(item["payload"]["index"]), encoding="utf-8")
        with lock:
            active -= 1
        return item["id"]

    scheduler = Scheduler(queue, callback, concurrency=2, max_history=5,
                          poll_interval=0.001)
    ids = [scheduler.admit(f"job-{index}", {"index": index}, sequence=index)
           for index in range(5)]
    with pytest.raises(SchedulerCapacityError):
        scheduler.admit("history-full", {})
    scheduler.start()
    try:
        assert entered.wait(5)
        assert maximum == 2
        assert sum(item["status"] == "queued" for item in queue.snapshot()) == 3
        release.set()
        results = [scheduler.wait(item_id, 5) for item_id in ids]
    finally:
        release.set()
        scheduler.stop()
    assert [result.status for result in results] == ["completed"] * 5
    assert [result.id for result in scheduler.history()] == ids
    assert maximum == 2
    assert {path.name: path.read_text(encoding="utf-8") for path in tmp_path.iterdir()} == {
        f"job-{index}.txt": str(index) for index in range(5)
    }


def test_queue_capacity_refusal_is_distinct_from_history_capacity():
    queue = QueueDouble(max_items=1)
    scheduler = Scheduler(queue, lambda item: None, max_history=4)
    scheduler.admit("one", {})
    with pytest.raises(QueueRefusal) as caught:
        scheduler.admit("two", {})
    assert caught.value.code == "capacity"
    assert [observation.id for observation in scheduler.history()] == ["one"]


@pytest.mark.parametrize(
    ("error", "status"),
    [(ValueError("bad callback"), "failed"),
     (OutcomeUnknown("lost acknowledgement"), "unknown"),
     (TimeoutError("transport timeout"), "unknown"),
     (KeyboardInterrupt(), "unknown")],
)
def test_terminal_outcomes_are_stable_and_unknown_is_not_retried(error, status):
    queue = QueueDouble()
    calls = []

    def callback(item):
        calls.append(item["id"])
        raise error

    scheduler = Scheduler(queue, callback, poll_interval=0.001)
    item_id = scheduler.admit("once", {})
    scheduler.start()
    try:
        result = scheduler.wait(item_id, 5)
        time.sleep(0.02)
    finally:
        scheduler.stop()
    assert result.status == status
    assert result.id == item_id
    assert result.error is error
    assert calls == [item_id]
    assert queue.items[item_id]["status"] == status


def test_lost_settlement_ack_is_unknown_even_when_queue_mutated():
    class LostSettlementQueue(QueueDouble):
        def complete(self, item_id, *, lease_id, evidence=None):
            super().complete(item_id, lease_id=lease_id, evidence=evidence)
            return None

    queue = LostSettlementQueue()
    calls = []
    scheduler = Scheduler(queue, lambda item: calls.append(item["id"]), poll_interval=0.001)
    item_id = scheduler.admit("lost-settlement", {})
    scheduler.start()
    try:
        result = scheduler.wait(item_id, 5)
    finally:
        scheduler.stop()
    assert calls == [item_id]
    assert result.status == "unknown"
    assert isinstance(result.error, SchedulerError)
    assert queue.items[item_id]["status"] == "completed"


def test_malformed_claim_is_fenced_without_dispatching_the_wrong_item():
    class WrongClaimQueue(QueueDouble):
        def claim(self, item_id, **kwargs):
            claimed = super().claim(item_id, **kwargs)
            claimed["id"] = "different"
            return claimed

    queue = WrongClaimQueue()
    calls = []
    scheduler = Scheduler(queue, lambda item: calls.append(item["id"]), poll_interval=0.001)
    item_id = scheduler.admit("wrong-claim", {})
    scheduler.start()
    try:
        result = scheduler.wait(item_id, 5)
    finally:
        scheduler.stop()
    assert calls == []
    assert result.status == "unknown"
    assert "different item" in str(result.error)


def test_stop_cancels_pending_but_joins_running_callback_without_interrupting_it():
    queue = QueueDouble()
    entered, release = Event(), Event()
    effects = []

    def callback(item):
        entered.set()
        assert release.wait(5)
        effects.append(item["id"])

    scheduler = Scheduler(queue, callback, concurrency=1, poll_interval=0.001)
    first = scheduler.admit("first", {})
    second = scheduler.admit("second", {})
    third = scheduler.admit("third", {})
    scheduler.start()
    assert entered.wait(5)
    scheduler.stop(wait=False, cancel_pending=True)
    assert scheduler.inspect(second).status == "cancelled"
    assert scheduler.inspect(third).status == "cancelled"
    assert scheduler.inspect(first).status == "running"
    release.set()
    scheduler.stop()
    assert scheduler.inspect(first).status == "completed"
    assert effects == [first]
    with pytest.raises(SchedulerClosed):
        scheduler.admit("after-stop", {})


def test_restart_recovery_requires_reconciliation_before_callback():
    queue = QueueDouble(interrupted=("old",))
    calls = []
    scheduler = Scheduler(queue, lambda item: calls.append(item["id"]) or "ok",
                          poll_interval=0.001)
    recovered = scheduler.recover()
    assert [observation.id for observation in recovered] == ["old"]
    assert scheduler.inspect("old").status == "unknown"
    assert calls == []
    scheduler.reconcile("old", outcome="queued", evidence={"checked": True})
    scheduler.start()
    try:
        assert scheduler.wait("old", 5).status == "completed"
    finally:
        scheduler.stop()
    assert calls == ["old"]


def test_construction_and_import_are_explicit_and_side_effect_free():
    before = {thread.ident for thread in threading.enumerate()}
    queue = QueueDouble()
    scheduler = Scheduler(queue, lambda item: None)
    after = {thread.ident for thread in threading.enumerate()}
    assert before == after
    assert not scheduler.started
    assert queue.snapshot() == ()
    scheduler.stop()


def test_forgetting_terminal_observation_releases_history_capacity():
    queue = QueueDouble()
    scheduler = Scheduler(queue, lambda item: None, max_history=1, poll_interval=0.001)
    item_id = scheduler.admit("first", {})
    scheduler.start()
    try:
        assert scheduler.wait(item_id, 5).status == "completed"
        scheduler.forget(item_id)
        second = scheduler.admit("second", {})
        assert scheduler.wait(second, 5).status == "completed"
    finally:
        scheduler.stop()


def test_admission_finishing_after_cancel_stop_is_cancelled_and_not_claimed():
    queue = QueueDouble()
    entered, release = Event(), Event()
    original_enqueue = queue.enqueue

    def blocked_enqueue(record):
        entered.set()
        assert release.wait(5)
        return original_enqueue(record)

    queue.enqueue = blocked_enqueue
    scheduler = Scheduler(queue, lambda item: pytest.fail("cancelled admission was claimed"))
    result = {}
    thread = threading.Thread(target=lambda: result.setdefault("id", scheduler.admit("racy", {})))
    thread.start()
    assert entered.wait(5)
    scheduler.stop(wait=False, cancel_pending=True)
    release.set()
    thread.join(5)
    assert not thread.is_alive()
    assert scheduler.inspect(result["id"]).status == "cancelled"


def test_malformed_admission_acknowledgement_is_unknown():
    class MalformedAdmissionQueue(QueueDouble):
        def enqueue(self, record):
            super().enqueue(record)
            return None

    scheduler = Scheduler(MalformedAdmissionQueue(), lambda item: None)
    with pytest.raises(SchedulerUnknown):
        scheduler.admit("ambiguous-admission", {})
    assert scheduler.inspect("ambiguous-admission").status == "unknown"


def test_malformed_claim_becomes_unknown_instead_of_spinning_on_stop():
    class MalformedClaimQueue(QueueDouble):
        def claim(self, *args, **kwargs):
            raise ValueError("adapter contract is malformed")

    scheduler = Scheduler(MalformedClaimQueue(), lambda item: None, poll_interval=0.001)
    item_id = scheduler.admit("bad-claim", {})
    scheduler.start()
    try:
        assert scheduler.wait(item_id, 5).status == "unknown"
        assert scheduler.error is None
    finally:
        scheduler.stop()


def test_reconciliation_refusal_code_remains_a_visible_queue_refusal():
    queue = QueueDouble()
    scheduler = Scheduler(queue, lambda item: None)
    item_id = scheduler.admit("not-reconcilable", {})
    with pytest.raises(QueueRefusal) as raised:
        scheduler.reconcile(item_id, outcome="queued")
    assert raised.value.code == "not_reconcilable"


def test_ordering_uses_aging_then_sequence_then_identity():
    queue = QueueDouble()
    calls = []
    scheduler = Scheduler(queue, lambda item: calls.append(item["id"]), clock=lambda: 100)
    records = [("new-high", 2, 100, 1), ("old", 0, 0, 0),
               ("z", 2, 100, 0), ("a", 2, 100, 0)]
    for item_id, priority, queued_at, sequence in records:
        scheduler.admit(item_id, {}, priority=priority, queued_at=queued_at, sequence=sequence)
    scheduler.start()
    scheduler.stop()
    # Independent calculation: old's age gives 100/30 > 2; the
    # remaining equal scores sort by sequence, then ID.
    assert calls == ["old", "a", "z", "new-high"]
    assert all(row.status == "completed" for row in scheduler.history())
    assert not scheduler.started


@pytest.mark.parametrize("cancel_pending", [False, True])
def test_stop_captures_preexisting_queue_work_but_excludes_later_external_admission(cancel_pending):
    entered, release = Event(), Event()
    queue = QueueDouble()
    calls = []

    def callback(item):
        calls.append(item["id"])
        if item["id"] == "running":
            entered.set()
            assert release.wait(5)

    scheduler = Scheduler(queue, callback, poll_interval=0.001)
    scheduler.admit("running", {})
    scheduler.start()
    try:
        assert entered.wait(5)
        # Admission through another host is visible in the durable adapter but
        # has not yet been selected into this scheduler's local observations.
        record = {"id": "preexisting", "priority": 0, "queued_at": 0,
                  "sequence": 1, "payload": {}}
        queue.enqueue(record)
        scheduler.stop(wait=False, cancel_pending=cancel_pending)
        queue.enqueue(dict(record, id="later"))
        release.set()
        scheduler.stop()
    finally:
        release.set()
        scheduler.stop()
    assert calls == (["running"] if cancel_pending else ["running", "preexisting"])
    assert queue.items["preexisting"]["status"] == ("cancelled" if cancel_pending else "completed")
    assert queue.items["later"]["status"] == "queued"


def test_stop_reports_insufficient_history_for_pending_queue_snapshot():
    queue = QueueDouble()
    scheduler = Scheduler(queue, lambda item: None, max_history=1)
    scheduler.admit("local", {})
    queue.enqueue({"id": "external", "priority": 0, "queued_at": 0,
                   "sequence": 1, "payload": {}})
    with pytest.raises(SchedulerCapacityError):
        scheduler.stop()
    assert scheduler.stopping
    assert not scheduler.started
    assert len(scheduler.history()) == 1


def test_admission_reservation_cannot_be_claimed_or_consume_history_twice():
    published, release, polled, called = Event(), Event(), Event(), Event()

    class PublishedQueue(QueueDouble):
        def enqueue(self, record):
            row = super().enqueue(record)
            published.set()
            assert release.wait(5)
            return row

        def ordered(self, **kwargs):
            rows = super().ordered(**kwargs)
            if published.is_set():
                polled.set()
            return rows

    queue = PublishedQueue()
    scheduler = Scheduler(queue, lambda item: called.set(), max_history=1, poll_interval=0.001)
    errors = []

    def admit():
        try:
            scheduler.admit("reserved", {})
        except BaseException as error:
            errors.append(error)

    scheduler.start()
    admission = threading.Thread(target=admit)
    admission.start()
    try:
        assert published.wait(5)
        assert polled.wait(5)
        assert not called.is_set()
        assert scheduler.history() == ()
        with pytest.raises(SchedulerCapacityError):
            scheduler.admit("over-budget", {})
        release.set()
        admission.join(5)
        assert not admission.is_alive()
        assert errors == []
        assert scheduler.wait("reserved", 5).status == "completed"
        assert len(scheduler.history()) == 1
    finally:
        release.set()
        admission.join(5)
        scheduler.stop()


@pytest.mark.parametrize("cancel_pending", [False, True])
def test_stop_waits_for_admission_already_in_progress(cancel_pending):
    published, release, stopped = Event(), Event(), Event()
    calls, errors = [], []

    class PublishedQueue(QueueDouble):
        def enqueue(self, record):
            row = super().enqueue(record)
            published.set()
            assert release.wait(5)
            return row

    scheduler = Scheduler(PublishedQueue(), lambda item: calls.append(item["id"]),
                          poll_interval=0.001)

    def admit():
        try:
            scheduler.admit("late", {})
        except BaseException as error:
            errors.append(error)

    def stop():
        scheduler.stop(cancel_pending=cancel_pending)
        stopped.set()

    scheduler.start()
    admission = threading.Thread(target=admit)
    admission.start()
    assert published.wait(5)
    # Establish the fence synchronously; the joining call must then wait for
    # the admission acknowledgement and any resulting callback/cancellation.
    scheduler.stop(wait=False, cancel_pending=cancel_pending)
    stopper = threading.Thread(target=stop)
    stopper.start()
    try:
        assert not stopped.wait(0.05)
        release.set()
        admission.join(5)
        stopper.join(5)
        assert not admission.is_alive() and not stopper.is_alive()
        assert errors == []
        assert stopped.is_set()
        assert calls == ([] if cancel_pending else ["late"])
        assert scheduler.inspect("late").status == ("cancelled" if cancel_pending else "completed")
    finally:
        release.set()
        admission.join(5)
        stopper.join(5)
        scheduler.stop()


def test_cancel_stop_fences_selection_before_the_durable_claim():
    selected, release = Event(), Event()

    class GatedScheduler(Scheduler):
        def _execute(self, item_id):
            selected.set()
            assert release.wait(5)
            super()._execute(item_id)

    queue = QueueDouble()
    calls = []
    scheduler = GatedScheduler(queue, lambda item: calls.append(item["id"]))
    scheduler.admit("selected", {})
    scheduler.start()
    try:
        assert selected.wait(5)
        scheduler.stop(wait=False, cancel_pending=True)
        assert queue.items["selected"]["status"] == "cancelled"
        scheduler.forget("selected")
    finally:
        release.set()
        scheduler.stop()
    assert calls == []


def test_cancellation_ack_loss_is_unknown_and_cannot_be_forgotten():
    class LostCancelQueue(QueueDouble):
        def cancel(self, item_id):
            super().cancel(item_id)
            raise ConnectionError("acknowledgement lost")

    queue = LostCancelQueue()
    scheduler = Scheduler(queue, lambda item: pytest.fail("unknown work dispatched"))
    scheduler.admit("cancel", {})
    with pytest.raises(SchedulerUnknown):
        scheduler.stop(cancel_pending=True)
    assert not scheduler.started
    assert queue.items["cancel"]["status"] == "cancelled"
    assert scheduler.inspect("cancel").status == "unknown"
    with pytest.raises(ValueError, match="reconciliation"):
        scheduler.forget("cancel")


def test_missing_cancellation_capability_is_visible_and_never_claims_after_stop():
    queue = QueueDouble()
    queue.cancel = None
    scheduler = Scheduler(queue, lambda item: pytest.fail("stopped work dispatched"))
    scheduler.admit("pending", {})
    with pytest.raises(SchedulerError, match="durable cancellation"):
        scheduler.stop(cancel_pending=True)
    assert scheduler.inspect("pending").status == "accepted"
    assert queue.items["pending"]["status"] == "queued"


def test_reconciliation_reserves_history_before_mutating_queue():
    queue = QueueDouble(interrupted=("unknown",))
    scheduler = Scheduler(queue, lambda item: None, max_history=1)
    scheduler.admit("fills-history", {})
    with pytest.raises(SchedulerCapacityError):
        scheduler.reconcile("unknown", outcome="queued")
    assert queue.items["unknown"]["status"] == "unknown"
    scheduler.stop(cancel_pending=True)


def test_lost_reconciliation_ack_preserves_unknown_fence():
    class LostReconcileQueue(QueueDouble):
        def reconcile(self, *args, **kwargs):
            super().reconcile(*args, **kwargs)
            raise ConnectionError("acknowledgement lost")

    queue = LostReconcileQueue(interrupted=("unknown",))
    scheduler = Scheduler(queue, lambda item: pytest.fail("unknown work dispatched"))
    scheduler.recover()
    with pytest.raises(SchedulerUnknown):
        scheduler.reconcile("unknown", outcome="queued")
    assert scheduler.inspect("unknown").status == "unknown"
    assert queue.items["unknown"]["status"] == "queued"
    scheduler.start()
    scheduler.stop()
    assert scheduler.inspect("unknown").status == "unknown"


def test_partial_thread_start_failure_joins_every_started_worker(monkeypatch):
    import plaina.scheduler as module

    workers = []

    def thread_factory(**kwargs):
        thread = threading.Thread(**kwargs)
        if workers:
            def fail_start():
                raise RuntimeError("thread creation failed")
            thread.start = fail_start
        workers.append(thread)
        return thread

    monkeypatch.setattr(module, "Thread", thread_factory)
    scheduler = Scheduler(QueueDouble(), lambda item: None, concurrency=2)
    with pytest.raises(RuntimeError, match="thread creation"):
        scheduler.start()
    assert len(workers) == 2
    assert not any(thread.is_alive() for thread in workers)
    assert not scheduler.started


def test_stop_during_start_joins_threads_published_after_request(monkeypatch):
    import plaina.scheduler as module

    starting, release, stop_requested, stopped = Event(), Event(), Event(), Event()
    workers, errors = [], []

    def thread_factory(**kwargs):
        thread = threading.Thread(**kwargs)
        original_start = thread.start
        if workers:
            def gated_start():
                starting.set()
                assert release.wait(5)
                original_start()
            thread.start = gated_start
        workers.append(thread)
        return thread

    monkeypatch.setattr(module, "Thread", thread_factory)
    scheduler = Scheduler(QueueDouble(), lambda item: None, concurrency=2)

    def start():
        try:
            scheduler.start()
        except BaseException as error:
            errors.append(error)

    def stop():
        stop_requested.set()
        try:
            scheduler.stop()
        except BaseException as error:
            errors.append(error)
        finally:
            stopped.set()

    starter = threading.Thread(target=start)
    stopper = threading.Thread(target=stop)
    starter.start()
    try:
        assert starting.wait(5)
        stopper.start()
        assert stop_requested.wait(5)
        assert not stopped.wait(0.05)
    finally:
        release.set()
        starter.join(5)
        if stopper.ident is not None:
            stopper.join(5)
        scheduler.stop()
    assert not starter.is_alive() and not stopper.is_alive()
    assert errors == []
    assert len(workers) == 2
    assert not any(thread.is_alive() for thread in workers)
    assert not scheduler.started


def test_callback_cannot_wait_for_its_own_bounded_scheduler():
    queue = QueueDouble()

    def callback(item):
        if item["id"] == "first":
            with pytest.raises(RuntimeError, match="cannot wait"):
                scheduler.wait("second")
            with pytest.raises(RuntimeError, match="cannot join"):
                scheduler.stop()

    scheduler = Scheduler(queue, callback)
    scheduler.admit("first", {}, sequence=0)
    scheduler.admit("second", {}, sequence=1)
    scheduler.start()
    scheduler.stop()
    assert [row.status for row in scheduler.history()] == ["completed", "completed"]


@pytest.mark.parametrize("option", ["lease_seconds", "aging_seconds", "poll_interval"])
@pytest.mark.parametrize("value", [float("nan"), float("inf")])
def test_nonfinite_configuration_is_refused_before_start(option, value):
    with pytest.raises(ValueError):
        Scheduler(QueueDouble(), lambda item: None, **{option: value})


def test_cold_import_and_workspace_open_do_not_activate_scheduler(tmp_path):
    script = textwrap.dedent('''
        import os
        import sys
        import threading
        def forbidden(*args, **kwargs):
            raise AssertionError("implicit thread or scheduler start")
        threading.Thread.start = forbidden
        phase = "import"
        def audit(event, args):
            if event in {"subprocess.Popen", "os.system", "socket.__new__", "socket.connect"}:
                raise AssertionError(event)
            if phase == "import" and event == "open":
                path, mode, flags = args
                if flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC):
                    raise AssertionError("import wrote a file")
        sys.addaudithook(audit)
        import plaina
        import plaina.scheduler
        plaina.scheduler.Scheduler.start = forbidden
        from plaina.runtime import open_workspace
        phase = "workspace"
        with open_workspace(sys.argv[1]):
            assert len(threading.enumerate()) == 1
    ''')
    env = dict(os.environ, PYTHONPATH=str(Path(__file__).resolve().parents[1] / "src"))
    completed = subprocess.run(
        [sys.executable, "-B", "-c", script, str(tmp_path / "workspace")],
        cwd=tmp_path, env=env, capture_output=True, text=True, timeout=30,
    )
    assert completed.returncode == 0, completed.stdout + completed.stderr


@pytest.mark.parametrize("pause_at", ["queue_snapshot", "selection_return"])
def test_drain_rescans_when_inflight_admission_acknowledges_after_empty_scan(pause_at):
    admitting, publish, captured, resume, armed = (Event() for _ in range(5))
    calls, errors = [], []

    def pause():
        if armed.is_set() and not captured.is_set():
            captured.set()
            assert resume.wait(5)

    class GatedQueue(QueueDouble):
        def enqueue(self, record):
            admitting.set()
            assert publish.wait(5)
            return super().enqueue(record)

        def ordered(self, **kwargs):
            rows = super().ordered(**kwargs)
            if pause_at == "queue_snapshot" and threading.current_thread().name.startswith("plaina-scheduler-"):
                pause()
            return rows

    class GatedScheduler(Scheduler):
        def _next_candidate(self):
            item_id = super()._next_candidate()
            if pause_at == "selection_return" and item_id is None:
                pause()
            return item_id

    queue = GatedQueue()
    scheduler = GatedScheduler(queue, lambda item: calls.append(item["id"]), poll_interval=0.001)

    def admit():
        try:
            scheduler.admit("inflight", {})
        except BaseException as error:
            errors.append(error)

    scheduler.start()
    admission = threading.Thread(target=admit)
    admission.start()
    try:
        assert admitting.wait(5)
        scheduler.stop(wait=False)
        armed.set()
        assert captured.wait(5)
        publish.set()
        admission.join(5)
        assert not admission.is_alive()
        assert errors == []
        assert scheduler.inspect("inflight").status == "accepted"
        resume.set()
        scheduler.stop()
        assert calls == ["inflight"]
        assert queue.items["inflight"]["status"] == "completed"
        assert scheduler.inspect("inflight").status == "completed"
        assert not scheduler.started
    finally:
        publish.set()
        resume.set()
        admission.join(5)
        scheduler.stop()


def test_reconciled_retry_rejects_delayed_settlement_from_previous_attempt():
    queue = QueueDouble()
    retrying, release = Event(), Event()
    leases = []

    def callback(item):
        leases.append(item["lease"]["id"])
        if len(leases) == 1:
            raise OutcomeUnknown("inspect external invocation before retry")
        retrying.set()
        assert release.wait(5)
        return "retry receipt"

    scheduler = Scheduler(queue, callback, poll_interval=0.001)
    scheduler.admit("same-item", {})
    scheduler.start()
    try:
        assert scheduler.wait("same-item", 5).status == "unknown"
        scheduler.reconcile("same-item", outcome="queued", evidence={"effect_absent": True})
        assert retrying.wait(5)
        with pytest.raises(QueueRefusal) as raised:
            queue.complete("same-item", lease_id=leases[0], evidence={"late": True})
        assert raised.value.code == "conflict"
        assert len(set(leases)) == 2
        assert queue.items["same-item"]["status"] == "leased"
        assert scheduler.inspect("same-item").status == "running"
        release.set()
        assert scheduler.wait("same-item", 5).value == "retry receipt"
    finally:
        release.set()
        scheduler.stop()


@pytest.mark.parametrize("callback_outcome", ["returned", "ambiguous", "failed"])
def test_callback_evidence_survives_queue_settlement_failure(callback_outcome):
    settlement_error = ConnectionError("queue acknowledgement lost")
    callback_error = (OutcomeUnknown("external invocation remote-902")
                      if callback_outcome == "ambiguous" else ValueError("callback failed"))
    receipt = {"external_receipt": "remote-902"}
    calls = []

    class UnavailableSettlementQueue(QueueDouble):
        def _settle(self, *args, **kwargs):
            raise settlement_error

    def callback(item):
        calls.append(item["id"])
        if callback_outcome != "returned":
            raise callback_error
        return receipt

    queue = UnavailableSettlementQueue()
    scheduler = Scheduler(queue, callback, poll_interval=0.001)
    scheduler.admit("effect", {})
    scheduler.start()
    try:
        result = scheduler.wait("effect", 5)
    finally:
        scheduler.stop()
    assert result.status == "unknown"
    assert result.settlement_error is settlement_error
    if callback_outcome == "returned":
        assert result.value is receipt
        assert result.callback_error is None
        assert result.error is settlement_error
    else:
        assert result.callback_error is callback_error
        assert result.error is callback_error
    assert calls == ["effect"]
    assert queue.items["effect"]["status"] == "leased"


@pytest.mark.parametrize("readback", ["inspect", "snapshot"])
@pytest.mark.parametrize("outcome", ["completed", "failed"])
def test_terminal_readback_releases_history_after_lost_settlement_ack(readback, outcome):
    settlement_error = ConnectionError("acknowledgement lost after commit")
    callback_error = ValueError("callback failure receipt")
    receipt = {"external_receipt": "remote-902"}
    calls, mutations = [], []

    class LostAckQueue(QueueDouble):
        def _settle(self, item_id, **kwargs):
            row = super()._settle(item_id, **kwargs)
            if item_id == "first":
                raise settlement_error
            return row

        def reconcile(self, *args, **kwargs):
            mutations.append(args[0])
            return super().reconcile(*args, **kwargs)

    queue = LostAckQueue()
    if readback == "inspect":
        def inspect(item_id):
            with queue.lock:
                return dict(queue.items[item_id])
        queue.inspect = inspect

    def callback(item):
        calls.append(item["id"])
        if item["id"] == "first" and outcome == "failed":
            raise callback_error
        return receipt

    scheduler = Scheduler(queue, callback, max_history=1, poll_interval=0.001)
    scheduler.admit("first", {})
    scheduler.start()
    try:
        assert scheduler.wait("first", 5).status == "unknown"
        assert queue.items["first"]["status"] == outcome
        with pytest.raises(SchedulerCapacityError):
            scheduler.admit("blocked", {})
        result = scheduler.reconcile("first", outcome=outcome)
        assert result.status == outcome
        assert result.item["status"] == outcome
        assert result.settlement_error is settlement_error
        if outcome == "completed":
            assert result.value is receipt
        else:
            assert result.callback_error is callback_error
        scheduler.forget("first")
        scheduler.admit("second", {})
        assert scheduler.wait("second", 5).status == "completed"
    finally:
        scheduler.stop()
    assert calls == ["first", "second"]
    assert mutations == []


@pytest.mark.parametrize("readback", ["inspect", "snapshot", "missing", "malformed"])
def test_failed_terminal_readback_keeps_unknown_and_exposes_failure(readback):
    queue = QueueDouble(interrupted=("unknown",))
    mutations = []
    scheduler = Scheduler(queue, lambda item: pytest.fail("unknown work dispatched"))
    scheduler.recover()

    def unavailable(*args, **kwargs):
        raise ConnectionError("readback unavailable")

    if readback == "inspect":
        queue.inspect = unavailable
    elif readback == "snapshot":
        queue.snapshot = unavailable
    elif readback == "missing":
        queue.snapshot = None
    else:
        queue.inspect = lambda item_id: {"id": "different", "status": "completed"}
    queue.reconcile = lambda *args, **kwargs: mutations.append(args[0])
    with pytest.raises(SchedulerError):
        scheduler.reconcile("unknown", outcome="completed")
    assert scheduler.inspect("unknown").status == "unknown"
    with pytest.raises(ValueError, match="reconciliation"):
        scheduler.forget("unknown")
    assert mutations == []
    scheduler.stop()


@pytest.mark.parametrize("failure", ["iteration", "noniterable"])
def test_terminal_snapshot_consumption_failure_preserves_unknown(failure):
    queue = QueueDouble(interrupted=("unknown",))
    scheduler = Scheduler(queue, lambda item: pytest.fail("unknown work dispatched"), max_history=1)
    scheduler.recover()
    mutations = []
    read_error = ConnectionError("snapshot interrupted during read")

    def interrupted_snapshot(**kwargs):
        yield {"id": "other", "status": "completed"}
        raise read_error

    queue.snapshot = (interrupted_snapshot if failure == "iteration"
                      else lambda **kwargs: 42)
    queue.reconcile = lambda *args, **kwargs: mutations.append(args[0])
    try:
        with pytest.raises(SchedulerError) as raised:
            scheduler.reconcile("unknown", outcome="completed")
        if failure == "iteration":
            assert raised.value.__cause__ is read_error
        else:
            assert isinstance(raised.value.__cause__, TypeError)
        assert scheduler.inspect("unknown").status == "unknown"
        with pytest.raises(SchedulerCapacityError):
            scheduler.admit("blocked", {})
        with pytest.raises(ValueError, match="reconciliation"):
            scheduler.forget("unknown")
        assert mutations == []
    finally:
        scheduler.stop()


@pytest.mark.parametrize("row", [
    {"id": "", "status": "completed"},
    {"id": "unknown", "status": "queued"},
    {"id": "unknown", "status": "invalid"},
    None,
])
def test_terminal_snapshot_rejects_malformed_or_unfiltered_records(row):
    queue = QueueDouble(interrupted=("unknown",))
    scheduler = Scheduler(queue, lambda item: pytest.fail("unknown work dispatched"))
    scheduler.recover()
    mutations = []
    queue.snapshot = lambda **kwargs: iter((row,))
    queue.reconcile = lambda *args, **kwargs: mutations.append(args[0])
    try:
        with pytest.raises(SchedulerError, match="malformed"):
            scheduler.reconcile("unknown", outcome="completed")
        assert scheduler.inspect("unknown").status == "unknown"
        assert mutations == []
    finally:
        scheduler.stop()


def test_cancelled_readback_recovers_lost_ack_and_releases_history():
    acknowledgement_error = ConnectionError("cancellation committed")
    mutations = []

    class LostCancelQueue(QueueDouble):
        def cancel(self, item_id):
            mutations.append(item_id)
            super().cancel(item_id)
            raise acknowledgement_error

    queue = LostCancelQueue()
    scheduler = Scheduler(queue, lambda item: None, max_history=1)
    scheduler.admit("first", {})
    with pytest.raises(SchedulerUnknown):
        scheduler.cancel("first")
    result = scheduler.reconcile("first", outcome="cancelled")
    assert result.status == "cancelled"
    assert result.error is acknowledgement_error
    scheduler.forget("first")
    scheduler.admit("second", {})
    scheduler.start()
    scheduler.stop()
    assert scheduler.inspect("second").status == "completed"
    assert mutations == ["first"]


def test_queued_retry_readback_recovers_lost_ack_without_repeating_mutation():
    mutations, calls = [], []
    evidence = {"readback": "effect absent", "prior_worker": "stopped"}

    class LostRetryQueue(QueueDouble):
        def reconcile(self, item_id, **kwargs):
            mutations.append(item_id)
            super().reconcile(item_id, **kwargs)
            raise ConnectionError("retry authorization committed")

    queue = LostRetryQueue(interrupted=("first",))
    scheduler = Scheduler(queue, lambda item: calls.append(item["id"]))
    scheduler.recover()
    with pytest.raises(SchedulerUnknown):
        scheduler.reconcile("first", outcome="queued", evidence=evidence)
    result = scheduler.reconcile("first", outcome="queued", evidence=evidence)
    assert result.status == "accepted"
    assert isinstance(result.settlement_error, ConnectionError)
    scheduler.start()
    scheduler.stop()
    assert calls == ["first"]
    assert mutations == ["first"]


def test_cancelled_reconciliation_requires_confirmed_cancellation():
    queue = QueueDouble(interrupted=("uncertain",))
    scheduler = Scheduler(queue, lambda item: pytest.fail("unknown dispatched"))
    scheduler.recover()
    mutations = []
    queue.reconcile = lambda *args, **kwargs: mutations.append(args)
    with pytest.raises(SchedulerError, match="confirm cancellation"):
        scheduler.reconcile("uncertain", outcome="cancelled")
    assert mutations == []
    assert scheduler.inspect("uncertain").status == "unknown"
    scheduler.stop()


@pytest.fixture
def durable_types():
    # This is the real prerequisite, never a substitute queue. A missing module
    # fails the check; qualification must supply the combined dependency tree.
    from plaina.durable_queue import DurableQueue, Limits, QueueError, Record
    return DurableQueue, Limits, QueueError, Record


def _queue_sql_preimage(path):
    """Read raw rows and revision independently of queue projection code."""
    with closing(sqlite3.connect(path)) as database:
        database.execute("BEGIN")
        return (database.execute("SELECT * FROM meta ORDER BY singleton").fetchall(),
                database.execute("SELECT * FROM items ORDER BY sequence").fetchall())


@contextmanager
def _wait_harness(queue, callback, *, releases=(), **options):
    """Own real workers and observers, including bounded cleanup on failure."""
    scheduler = Scheduler(DurableQueueAdapter(queue, clock=lambda: 10), callback,
                          clock=lambda: 10, **options)
    observers = {}
    native_wait = scheduler._condition.wait

    def traced_wait(timeout=None):
        entries = observers.get(threading.current_thread())
        if entries is not None:
            entries.put(timeout)
        return native_wait(timeout)

    scheduler._condition.wait = traced_wait

    def observe(item_id, timeout):
        entries, results, errors = Queue(), [], []

        def run():
            try:
                results.append(scheduler.wait(item_id, timeout))
            except BaseException as error:
                errors.append(error)

        thread = threading.Thread(target=run, daemon=True)
        observers[thread] = entries
        thread.start()
        return thread, entries, results, errors

    try:
        yield scheduler, observe
    finally:
        for event in releases:
            event.set()
        scheduler.stop(wait=False, cancel_pending=True)
        for thread in (*scheduler._threads, *observers):
            thread.join(5)
        assert not any(thread.is_alive() for thread in (*scheduler._threads, *observers)), (
            "scheduler wait test leaked a worker or observer")
        scheduler.stop()


@pytest.mark.parametrize("timeout", [None, 30, threading.TIMEOUT_MAX * 2, 1e100, 10**1000],
                         ids=["unbounded", "seconds", "native-limit", "huge-float", "huge-int"])
@pytest.mark.parametrize("status", ["completed", "failed", "unknown"])
def test_real_wait_observes_one_effect_with_platform_safe_budget(
        tmp_path, durable_types, timeout, status):
    DurableQueue, _, _, _ = durable_types
    entered, release = Event(), Event()
    effect = tmp_path / "effect.bin"
    effect.write_bytes(b"before\n")
    value = {"receipt": ["original"]}
    error = (ValueError("callback failed") if status == "failed" else
             OutcomeUnknown("effect needs readback") if status == "unknown" else None)
    calls = []

    def callback(item):
        calls.append(item["id"])
        entered.set()
        assert release.wait(5)
        with effect.open("ab") as stream:
            stream.write(b"one effect\n")
        if error is not None:
            raise error
        return value

    with DurableQueue(tmp_path / "queue.db") as queue, _wait_harness(
            queue, callback, releases=[release]) as (scheduler, observe):
        scheduler.admit("selected", {"parts": ["original"]})
        scheduler.start()
        assert entered.wait(5)
        running = scheduler.history()
        claimed = queue.snapshot()
        stored = _queue_sql_preimage(queue.path)
        thread, entries, results, errors = observe("selected", timeout)
        native_budget = entries.get(timeout=5)
        assert 0 < native_budget <= threading.TIMEOUT_MAX
        with scheduler._condition:
            assert thread.is_alive() and results == [] and errors == []
            assert scheduler.history() == running
            assert _queue_sql_preimage(queue.path) == stored
            assert effect.read_bytes() == b"before\n"
        release.set()
        thread.join(5)
        assert not thread.is_alive() and errors == []
        result, = results
        assert result.status == status
        assert result.value is (value if error is None else None)
        assert result.error is error and result.callback_error is error
        assert result.settlement_error is None
        assert calls == ["selected"]
        assert effect.read_bytes() == b"before\none effect\n"

        # Independently derive the entire expected row from the actual claim.
        expected = deepcopy(claimed.items[0])
        expected["state"] = status
        expected["attempts"][0].update(
            state=status, updated_at=10,
            evidence={"scheduler": {"completed": "callback_completed",
                                    "failed": "callback_failed",
                                    "unknown": "callback_unknown"}[status]})
        settled = queue.snapshot()
        assert settled.revision == claimed.revision + 1
        assert settled.items == (expected,)
        stored = _queue_sql_preimage(queue.path)
        result.item["payload"]["parts"].append("detached edit")
        result.item["attempts"][0]["evidence"]["scheduler"] = "detached edit"
        again = scheduler.wait("selected", 0)
        assert again.item["payload"] == {"parts": ["original"]}
        assert again.item["attempts"] == expected["attempts"]
        assert again.value is result.value and again.callback_error is error
        assert _queue_sql_preimage(queue.path) == stored


class _TimeoutInt(int):
    def __float__(self):
        raise AssertionError("timeout subclass was coerced")


class _TimeoutFloat(float):
    pass


class _MalformedTimeout:
    def __repr__(self):
        raise AssertionError("malformed timeout was rendered")

    def __float__(self):
        raise AssertionError("malformed timeout was coerced")


@pytest.mark.parametrize("timeout", [True, False, -1, -0.5, -(10**1000), float("nan"),
                         float("inf"), -float("inf"), "private timeout text", b"1",
                         [], {}, Fraction(1), _TimeoutInt(1), _TimeoutFloat(1),
                         _MalformedTimeout()],
                         ids=["true", "false", "negative-int", "negative-float",
                              "negative-huge-int", "nan", "inf", "negative-inf", "text",
                              "bytes", "list", "dict", "fraction", "int-subclass",
                              "float-subclass", "malformed"])
@pytest.mark.parametrize("state", ["running", "terminal"])
def test_real_wait_rejects_invalid_budget_before_any_observation_io(
        tmp_path, durable_types, monkeypatch, timeout, state):
    DurableQueue, _, _, _ = durable_types
    entered, release = Event(), Event()
    effect = tmp_path / "effect.bin"
    effect.write_bytes(b"before\n")
    value = object()

    def callback(item):
        entered.set()
        assert release.wait(5)
        with effect.open("ab") as stream:
            stream.write(b"one effect\n")
        return value

    with DurableQueue(tmp_path / "queue.db") as queue, _wait_harness(
            queue, callback, releases=[release]) as (scheduler, _):
        scheduler.admit("selected", {"parts": ["original"]})
        scheduler.start()
        assert entered.wait(5)
        if state == "terminal":
            release.set()
            assert scheduler.wait("selected", 5).value is value
            scheduler.stop()
        local, stored, effect_bytes = (scheduler.history(), _queue_sql_preimage(queue.path),
                                       effect.read_bytes())
        governing = (scheduler.started, scheduler.stopping, scheduler.error)

        def forbidden(*args, **kwargs):
            pytest.fail("invalid wait accessed the queue")

        with monkeypatch.context() as patch:
            for name in ("enqueue", "ordered", "claim", "complete", "fail", "mark_unknown",
                         "recover", "snapshot", "inspect", "cancel", "reconcile"):
                patch.setattr(scheduler._queue, name, forbidden)
            # Validation precedes terminal lookup and missing-ID handling alike.
            for item_id in ("selected", "missing"):
                with pytest.raises(ValueError) as raised:
                    scheduler.wait(item_id, timeout)
                assert str(raised.value) == "timeout must be None or a finite nonnegative number"
        assert scheduler.history() == local
        for before, after in zip(local, scheduler.history(), strict=True):
            assert after.value is before.value and after.error is before.error
            assert after.callback_error is before.callback_error
            assert after.settlement_error is before.settlement_error
        assert (scheduler.started, scheduler.stopping, scheduler.error) == governing
        assert _queue_sql_preimage(queue.path) == stored
        assert effect.read_bytes() == effect_bytes
        release.set()
        assert scheduler.wait("selected", 5).value is value
        assert effect.read_bytes() == b"before\none effect\n"


@pytest.mark.parametrize("timeout", [0, 0.0, -0.0])
def test_real_wait_zero_polls_without_stopping_the_callback(tmp_path, durable_types, timeout):
    DurableQueue, _, _, _ = durable_types
    entered, release = Event(), Event()
    effect = tmp_path / "effect.bin"
    effect.write_bytes(b"before\n")
    receipt, calls = object(), []

    def callback(item):
        calls.append(item["id"])
        entered.set()
        assert release.wait(5)
        with effect.open("ab") as stream:
            stream.write(b"one effect\n")
        return receipt

    with DurableQueue(tmp_path / "queue.db") as queue, _wait_harness(
            queue, callback, releases=[release]) as (scheduler, _):
        scheduler.admit("selected", {})
        local, stored = scheduler.history(), _queue_sql_preimage(queue.path)
        with pytest.raises(TimeoutError):
            scheduler.wait("selected", timeout)
        assert scheduler.history() == local
        assert _queue_sql_preimage(queue.path) == stored
        scheduler.start()
        assert entered.wait(5)
        local, stored = scheduler.history(), _queue_sql_preimage(queue.path)
        with pytest.raises(TimeoutError):
            scheduler.wait("selected", timeout)
        assert scheduler.history() == local
        assert _queue_sql_preimage(queue.path) == stored
        assert effect.read_bytes() == b"before\n"
        release.set()
        assert scheduler.wait("selected", 5).value is receipt
        assert scheduler.wait("selected", timeout).value is receipt
        assert calls == ["selected"]
        assert effect.read_bytes() == b"before\none effect\n"


def test_real_wait_keeps_one_budget_across_wakes_and_unselected_completion(
        tmp_path, durable_types, monkeypatch):
    import plaina.scheduler as module

    DurableQueue, _, _, _ = durable_types
    elapsed = [0.0]
    monkeypatch.setattr(module, "time", SimpleNamespace(monotonic=lambda: elapsed[0]))
    entered, release = Event(), Event()
    selected_effect, other_effect = tmp_path / "selected.bin", tmp_path / "other.bin"
    selected_effect.write_bytes(b"before\n")
    receipt, calls = object(), []

    def callback(item):
        calls.append(item["id"])
        if item["id"] == "selected":
            entered.set()
            assert release.wait(5)
            with selected_effect.open("ab") as stream:
                stream.write(b"one effect\n")
            return receipt
        other_effect.write_bytes(b"other effect\n")

    with DurableQueue(tmp_path / "queue.db") as queue, _wait_harness(
            queue, callback, releases=[release], concurrency=2) as (scheduler, observe):
        scheduler.admit("selected", {})
        scheduler.start()
        assert entered.wait(5)
        local, selected_row = scheduler.inspect("selected"), queue.snapshot().items[0]
        thread, entries, results, errors = observe("selected", 0.5)
        assert entries.get(timeout=5) == pytest.approx(0.5)
        with scheduler._condition:
            elapsed[0] = 0.1
            scheduler._condition.notify_all()  # A wake without a state change.
        assert entries.get(timeout=5) == pytest.approx(0.4)
        with scheduler._condition:
            elapsed[0] = 0.2
            scheduler.admit("other", {})
        assert scheduler.wait("other", 5).status == "completed"
        assert other_effect.read_bytes() == b"other effect\n"
        with scheduler._condition:
            # Discard notifications already accounted for before this wake.
            while not entries.empty():
                entries.get_nowait()
            assert results == [] and errors == [] and thread.is_alive()
            assert scheduler.inspect("selected") == local
            elapsed[0] = 0.4
            scheduler._condition.notify_all()
        assert entries.get(timeout=5) == pytest.approx(0.1)
        stored, history = _queue_sql_preimage(queue.path), scheduler.history()
        with scheduler._condition:
            elapsed[0] = 0.6
            scheduler._condition.notify_all()
        thread.join(5)
        assert not thread.is_alive() and results == []
        assert len(errors) == 1 and type(errors[0]) is TimeoutError
        assert scheduler.history() == history
        assert _queue_sql_preimage(queue.path) == stored
        assert queue.snapshot().items[0] == selected_row
        assert selected_effect.read_bytes() == b"before\n"
        release.set()
        assert scheduler.wait("selected", 5).value is receipt
        assert selected_effect.read_bytes() == b"before\none effect\n"
        assert calls == ["selected", "other"]


def test_real_wait_large_integer_uses_the_final_budget_remainder(
        tmp_path, durable_types, monkeypatch):
    import plaina.scheduler as module

    DurableQueue, _, _, _ = durable_types
    elapsed = [0.0]
    monkeypatch.setattr(module, "time", SimpleNamespace(monotonic=lambda: elapsed[0]))
    timeout = int(threading.TIMEOUT_MAX) + 20
    with DurableQueue(tmp_path / "queue.db") as queue, _wait_harness(
            queue, lambda item: pytest.fail("observation dispatched work")) as (scheduler, observe):
        scheduler.admit("selected", {})
        local, stored = scheduler.history(), _queue_sql_preimage(queue.path)
        thread, entries, results, errors = observe("selected", timeout)
        assert entries.get(timeout=5) == threading.TIMEOUT_MAX
        with scheduler._condition:
            elapsed[0] = timeout - 0.125
            scheduler._condition.notify_all()
        assert entries.get(timeout=5) == pytest.approx(0.125)
        with scheduler._condition:
            elapsed[0] = timeout + 1
            scheduler._condition.notify_all()
        thread.join(5)
        assert not thread.is_alive() and results == []
        assert len(errors) == 1 and type(errors[0]) is TimeoutError
        assert scheduler.history() == local
        assert _queue_sql_preimage(queue.path) == stored


def test_real_wait_forgetting_before_reacquisition_keeps_key_error(tmp_path, durable_types):
    DurableQueue, _, _, _ = durable_types
    effect = tmp_path / "effect.bin"
    effect.write_bytes(b"no dispatch\n")
    with DurableQueue(tmp_path / "queue.db") as queue, _wait_harness(
            queue, lambda item: effect.write_bytes(b"unexpected dispatch\n")) as (scheduler, observe):
        scheduler.admit("selected", {"parts": ["original"]})
        thread, entries, results, errors = observe("selected", None)
        assert entries.get(timeout=5) <= threading.TIMEOUT_MAX
        with scheduler._condition:
            assert scheduler.cancel("selected")
            cancelled = scheduler.wait("selected", 10**1000)
            assert cancelled.status == "cancelled" and cancelled.value is None
            assert cancelled.error is None
            stored = _queue_sql_preimage(queue.path)
            assert scheduler.forget("selected") == cancelled
        thread.join(5)
        assert not thread.is_alive() and results == []
        assert len(errors) == 1 and type(errors[0]) is KeyError
        assert errors[0].args == ("selected",)
        for timeout in (None, 0, 1e100, 10**1000):
            for item_id in ("selected", "never-known"):
                with pytest.raises(KeyError) as raised:
                    scheduler.wait(item_id, timeout)
                assert raised.value.args == (item_id,)
        assert scheduler.history() == ()
        assert _queue_sql_preimage(queue.path) == stored
        assert effect.read_bytes() == b"no dispatch\n"


def test_real_wait_from_callback_refuses_unfinished_but_observes_terminal(
        tmp_path, durable_types):
    DurableQueue, _, _, _ = durable_types
    receipt, checks = object(), []
    effect = tmp_path / "effect.bin"
    effect.write_bytes(b"before\n")

    def callback(item):
        if item["id"] != "selected":
            return
        local, stored = scheduler.history(), _queue_sql_preimage(queue.path)
        for timeout in (None, 0, 1e100, 10**1000):
            for item_id in ("selected", "later"):
                with pytest.raises(RuntimeError, match="cannot wait"):
                    scheduler.wait(item_id, timeout)
            assert scheduler.wait("terminal", timeout) == cancelled
        with pytest.raises(ValueError, match="timeout must be"):
            scheduler.wait("selected", True)
        with pytest.raises(KeyError):
            scheduler.wait("missing", 0)
        assert scheduler.history() == local
        assert _queue_sql_preimage(queue.path) == stored
        assert effect.read_bytes() == b"before\n"
        effect.write_bytes(b"before\none effect\n")
        checks.append("validated")
        return receipt

    with DurableQueue(tmp_path / "queue.db") as queue, _wait_harness(
            queue, callback) as (scheduler, _):
        scheduler.admit("terminal", {})
        scheduler.cancel("terminal")
        cancelled = scheduler.wait("terminal", 0)
        scheduler.admit("selected", {})
        scheduler.admit("later", {})
        scheduler.start()
        assert scheduler.wait("selected", 5).value is receipt
        assert checks == ["validated"]
        assert effect.read_bytes() == b"before\none effect\n"


def _persist_unknown_attempt(queue, item_id):
    claim = queue.claim(expected_revision=queue.snapshot().revision,
                        claimant="prior-host", now=0, lease_seconds=1)
    assert [row["id"] for row in claim.items] == [item_id]
    queue.settle(item_id, expected_revision=claim.revision,
                 token=claim.items[0]["attempts"][-1]["token"], outcome="unknown",
                 evidence={"effect": {"receipt": item_id, "outcome": "uncertain"}}, now=0)


@pytest.mark.parametrize("operation", ["recover", "start"])
@pytest.mark.parametrize("retained", [False, True])
def test_real_recovery_capacity_preserves_complete_history(
        tmp_path, durable_types, monkeypatch, operation, retained):
    import plaina.scheduler as module

    DurableQueue, _, _, Record = durable_types
    calls, threads = [], []
    effect = tmp_path / "effect.txt"
    effect.write_bytes(b"original effect\n")

    def callback(item):
        calls.append(item["id"])
        effect.write_bytes(b"replayed effect\n")

    def thread_factory(**kwargs):
        thread = threading.Thread(**kwargs)
        threads.append(thread)
        return thread

    monkeypatch.setattr(module, "Thread", thread_factory)
    with DurableQueue(tmp_path / "queue.db") as queue:
        queue.enqueue([Record(item_id, {"body": {"parts": [item_id]}})
                       for item_id in ("first", "second")], expected_revision=0)
        for item_id in ("first", "second"):
            _persist_unknown_attempt(queue, item_id)
        adapter = DurableQueueAdapter(queue, clock=lambda: 1)
        scheduler = Scheduler(adapter, callback, max_history=2 if retained else 1,
                              clock=lambda: 1)
        if retained:
            scheduler.admit("retained", {"body": {"parts": ["keep"]}})
        before = scheduler.history()
        stored = _queue_sql_preimage(queue.path)
        with pytest.raises(SchedulerCapacityError) as raised:
            getattr(scheduler, operation)()
        assert raised.value.code == "history_limit"
        assert scheduler.history() == before
        assert _queue_sql_preimage(queue.path) == stored
        assert scheduler.error is None
        assert calls == [] and effect.read_bytes() == b"original effect\n"
        assert threads == [] and not scheduler.started

        # A larger host can observe the entire original store without a claim.
        larger = Scheduler(adapter, callback, max_history=2, clock=lambda: 1)
        observed = larger.recover()
        assert [(row.id, row.status) for row in observed] == [
            ("first", "unknown"), ("second", "unknown")]
        assert _queue_sql_preimage(queue.path) == stored

        if operation == "start":
            assert scheduler.stopping
            with pytest.raises(SchedulerClosed):
                scheduler.start()
            with pytest.raises(SchedulerClosed):
                scheduler.admit("later", {})
            assert scheduler.history() == before
            assert threads == []
        else:
            assert not scheduler.stopping
            # The host verifies the effect and resolves enough real attempts;
            # recovery itself must neither reconcile nor change the budget.
            queue.reconcile("first", expected_revision=queue.snapshot().revision,
                            resolution="completed", evidence={"effect_readback": "present"}, now=1)
            if retained:
                assert scheduler.cancel("retained")
            corrected = _queue_sql_preimage(queue.path)
            recovered = scheduler.recover()
            assert [(row.id, row.status) for row in recovered] == [("second", "unknown")]
            assert [row.id for row in scheduler.history()] == (
                ["retained", "second"] if retained else ["second"])
            assert _queue_sql_preimage(queue.path) == corrected
            scheduler.start()
            scheduler.stop()
            assert scheduler.error is None
            assert scheduler.inspect("second").status == "unknown"
            assert _queue_sql_preimage(queue.path) == corrected
        assert calls == [] and effect.read_bytes() == b"original effect\n"


@pytest.mark.parametrize("operation", ["recover", "start"])
@pytest.mark.parametrize("source", ["recover", "snapshot"])
@pytest.mark.parametrize("fault", ["read", "interrupt", "malformed", "missing_id"])
def test_real_recovery_read_failure_preserves_prior_identities(
        tmp_path, durable_types, monkeypatch, operation, source, fault):
    import plaina.scheduler as module

    DurableQueue, _, _, _ = durable_types
    ack_error = ConnectionError("admission committed before acknowledgement loss")
    read_error = KeyboardInterrupt("recovery interrupted") if fault == "interrupt" else ConnectionError(
        "recovery stream interrupted")
    calls, threads = [], []
    effect = tmp_path / "effect.txt"
    effect.write_bytes(b"original effect\n")

    class LostAdmissionQueue(DurableQueue):
        def enqueue(self, records, **kwargs):
            super().enqueue(records, **kwargs)
            raise ack_error

    class FaultingAdapter(DurableQueueAdapter):
        broken = True

        def __init__(self, queue):
            super().__init__(queue, clock=lambda: 1)
            self.reads = []
            self.rows = []

        def _read(self, rows, name):
            for index, row in enumerate(rows):
                self.reads.append((name, row["id"]))
                self.rows.append(row)
                if self.broken and source == name and index == 1:
                    if fault in {"read", "interrupt"}:
                        raise read_error
                    yield None if fault == "malformed" else {"payload": row["payload"]}
                else:
                    yield row

        def recover(self):
            return self._read(super().recover(), "recover")

        def snapshot(self, *, status=None):
            rows = super().snapshot(status=status)
            return self._read(rows, "snapshot") if status == "unknown" else rows

    def callback(item):
        calls.append(item["id"])
        effect.write_bytes(b"replayed effect\n")

    def thread_factory(**kwargs):
        thread = threading.Thread(**kwargs)
        threads.append(thread)
        return thread

    monkeypatch.setattr(module, "Thread", thread_factory)
    with LostAdmissionQueue(tmp_path / "queue.db") as queue:
        adapter = FaultingAdapter(queue)
        scheduler = Scheduler(adapter, callback, max_history=3, clock=lambda: 1)
        payload = {"body": {"parts": ["original"]}}
        with pytest.raises(SchedulerUnknown):
            scheduler.admit("accepted", payload, queued_at=0)
        scheduler.reconcile("accepted", outcome="queued")
        with pytest.raises(SchedulerUnknown):
            scheduler.admit("retained", {"body": {"parts": ["retained"]}}, queued_at=0)
        with pytest.raises(ConnectionError):
            adapter.enqueue({"id": "new", "payload": {"body": {"parts": ["new"]}},
                             "priority": 0, "queued_at": 0})
        for item_id in ("accepted", "retained", "new"):
            _persist_unknown_attempt(queue, item_id)
        payload["body"]["parts"].append("caller mutation")
        before = scheduler.history()
        assert [(row.id, row.status) for row in before] == [
            ("accepted", "accepted"), ("retained", "unknown")]
        assert before[0].item["payload"]["body"]["parts"] == ["original"]
        assert all(row.error is ack_error for row in before)
        stored = _queue_sql_preimage(queue.path)
        expected = type(read_error) if fault in {"read", "interrupt"} else SchedulerError
        with pytest.raises(expected) as raised:
            getattr(scheduler, operation)()
        if fault in {"read", "interrupt"}:
            assert raised.value is read_error
        assert scheduler.history() == before
        assert scheduler.error is None
        assert _queue_sql_preimage(queue.path) == stored
        assert threads == [] and not scheduler.started
        assert calls == [] and effect.read_bytes() == b"original effect\n"
        assert adapter.reads[:2] == [("recover", "accepted"), ("recover", "retained")]
        if source == "snapshot":
            assert adapter.reads == [("recover", item_id) for item_id in ("accepted", "retained", "new")] + [
                ("snapshot", "accepted"), ("snapshot", "retained")]

        adapter.broken = False
        if operation == "start":
            assert scheduler.stopping
            with pytest.raises(SchedulerClosed):
                scheduler.start()
            assert scheduler.history() == before
            assert threads == []
        else:
            recovered = scheduler.recover()
            assert [(row.id, row.status) for row in recovered] == [
                ("accepted", "unknown"), ("retained", "unknown"), ("new", "unknown")]
            assert recovered[0].error is ack_error and recovered[1].error is ack_error
            assert recovered[1] == before[1]
            assert _queue_sql_preimage(queue.path) == stored
            published = scheduler.history()
            # Adapter/caller-owned and returned nested records cannot rewrite
            # either local history or durable evidence after publication.
            for row in adapter.rows:
                row["payload"]["body"]["parts"].append("adapter mutation")
            for row in recovered:
                row.item["payload"]["body"]["parts"].append("returned mutation")
            snapshot = scheduler.history()
            snapshot[0].item["payload"]["body"]["parts"].append("history mutation")
            assert scheduler.history() == published
            scheduler.start()
            scheduler.stop()
            assert scheduler.history() == published
            assert scheduler.error is None
        assert _queue_sql_preimage(queue.path) == stored
        assert calls == [] and effect.read_bytes() == b"original effect\n"


def test_real_recovery_refuses_during_admission_and_while_started(tmp_path, durable_types):
    DurableQueue, _, _, _ = durable_types
    admitting, publish, entered, release = (Event() for _ in range(4))
    errors, calls = [], []
    effect = tmp_path / "report.txt"

    class GatedAdapter(DurableQueueAdapter):
        def enqueue(self, record):
            admitting.set()
            assert publish.wait(5)
            return super().enqueue(record)

    def callback(item):
        calls.append(item["id"])
        entered.set()
        assert release.wait(5)
        effect.write_bytes(b"new report\n")
        return {"receipt": "report.txt"}

    with DurableQueue(tmp_path / "queue.db") as queue:
        scheduler = Scheduler(GatedAdapter(queue), callback)

        def admit():
            try:
                scheduler.admit("report", {"body": ["new report"]})
            except BaseException as error:
                errors.append(error)

        admission = threading.Thread(target=admit)
        admission.start()
        try:
            assert admitting.wait(5)
            before = scheduler.history()
            stored = _queue_sql_preimage(queue.path)
            with pytest.raises(SchedulerError, match="idle scheduler"):
                scheduler.recover()
            assert scheduler.history() == before
            assert _queue_sql_preimage(queue.path) == stored
        finally:
            publish.set()
            admission.join(5)
        assert not admission.is_alive() and errors == []
        scheduler.start()
        try:
            assert entered.wait(5)
            before = scheduler.history()
            stored = _queue_sql_preimage(queue.path)
            with pytest.raises(SchedulerError, match="idle scheduler"):
                scheduler.recover()
            assert scheduler.history() == before
            assert _queue_sql_preimage(queue.path) == stored
            assert calls == ["report"] and not effect.exists()
        finally:
            release.set()
            scheduler.stop()
        assert scheduler.inspect("report").value == {"receipt": "report.txt"}
    assert effect.read_bytes() == b"new report\n"


def test_stale_scan_cannot_resurrect_forgotten_completion(tmp_path, durable_types):
    DurableQueue, _, _, _ = durable_types
    scanned, resume_scan, resume_selection, resume_empty = Event(), Event(), Event(), Event()
    selections = Queue()
    scan_lock = Lock()
    stale_worker = None
    calls = []
    effect = tmp_path / "effects.bin"
    effect.write_bytes(b"")

    class DelayedScan(DurableQueueAdapter):
        def ordered(self, **kwargs):
            nonlocal stale_worker
            with scan_lock:
                first = stale_worker is None
                if first:
                    stale_worker = threading.current_thread()
                result = super().ordered(**kwargs)
            if first:
                assert result == ("old",)
                scanned.set()
                assert resume_scan.wait(5)
            elif not result:
                assert resume_empty.wait(5)
            return result

    class ObservedSelection(Scheduler):
        def _next_candidate(self):
            candidate = super()._next_candidate()
            if threading.current_thread() is stale_worker and not resume_selection.is_set():
                selections.put(candidate)
                assert resume_selection.wait(5)
            return candidate

    def callback(item):
        calls.append(item["id"])
        with effect.open("ab") as stream:
            stream.write(item["payload"]["body"].encode("utf-8"))
        return "saved"

    with DurableQueue(tmp_path / "queue.db") as queue:
        scheduler = ObservedSelection(DelayedScan(queue), callback, concurrency=2, max_history=1)
        scheduler.admit("old", {"body": "original\n"})
        scheduler.start()
        try:
            assert scanned.wait(5)
            assert scheduler.wait("old", 5).status == "completed"
            stored = _queue_sql_preimage(queue.path)
            scheduler.forget("old")
            assert scheduler.history() == ()
            resume_scan.set()
            assert selections.get(timeout=5) is None, "stale scan selected forgotten terminal work"
            assert scheduler.history() == ()
            assert _queue_sql_preimage(queue.path) == stored
            assert effect.read_bytes() == b"original\n" and calls == ["old"]
            assert scheduler.error is None and not scheduler.stopping
            scheduler.admit("fresh", {"body": "fresh\n"})
            resume_selection.set()
            resume_empty.set()
            result = scheduler.wait("fresh", 5)
            assert result.status == "completed" and result.value == "saved"
        finally:
            resume_scan.set()
            resume_selection.set()
            resume_empty.set()
            scheduler.stop()
        assert scheduler.error is None
        assert [item.id for item in scheduler.history()] == ["fresh"]
    with DurableQueue(tmp_path / "queue.db") as reopened:
        old, fresh = reopened.snapshot().items
        assert [(row["id"], row["state"], len(row["attempts"])) for row in (old, fresh)] == [
            ("old", "completed", 1), ("fresh", "completed", 1)]
    assert calls == ["old", "fresh"] and effect.read_bytes() == b"original\nfresh\n"


def test_completed_forgotten_scan_does_not_block_captured_drain(tmp_path, durable_types):
    DurableQueue, _, _, _ = durable_types
    scanned, resume_scan = Event(), Event()
    empty_scan, resume_empty, stale_exited = Event(), Event(), Event()
    scan_lock = Lock()
    stale_worker = None
    calls = []
    effect = tmp_path / "effects.bin"
    effect.write_bytes(b"")

    class DelayedScan(DurableQueueAdapter):
        def ordered(self, **kwargs):
            nonlocal stale_worker
            with scan_lock:
                first = stale_worker is None
                if first:
                    stale_worker = threading.current_thread()
                result = super().ordered(**kwargs)
            if first:
                assert result == ("old",)
                scanned.set()
                assert resume_scan.wait(10)
            elif (not result and threading.current_thread() is not stale_worker
                  and threading.current_thread().name.startswith("plaina-scheduler-")):
                empty_scan.set()
                assert resume_empty.wait(10)
            return result

    class ObservedExit(Scheduler):
        def _run(self):
            try:
                super()._run()
            finally:
                if threading.current_thread() is stale_worker:
                    stale_exited.set()

    def callback(item):
        calls.append(item["id"])
        with effect.open("ab") as stream:
            stream.write(item["payload"]["body"].encode("utf-8"))
        return "saved"

    path = tmp_path / "queue.db"
    with DurableQueue(path) as queue:
        scheduler = ObservedExit(DelayedScan(queue), callback, concurrency=2, max_history=1)
        scheduler.admit("old", {"body": "old\n"})
        scheduler.start()
        try:
            assert scanned.wait(10)
            assert scheduler.wait("old", 10).status == "completed"
            assert empty_scan.wait(10)
            completed_rows = _queue_sql_preimage(path)
            scheduler.forget("old")
            assert scheduler.history() == ()
            scheduler.admit("fresh", {"body": "fresh\n"})
            scheduler.stop(wait=False)
            resume_scan.set()
            assert stale_exited.wait(10)
        finally:
            resume_scan.set()
            resume_empty.set()
            scheduler.stop()
        error = scheduler.error
        local = [(row.id, row.status) for row in scheduler.history()]

    with DurableQueue(path) as reopened:
        durable = [(row["id"], row["state"], len(row["attempts"]))
                   for row in reopened.snapshot().items]
    # Forgetting and the stale read must not rewrite the original completion.
    reopened_rows = _queue_sql_preimage(path)
    assert reopened_rows[1][0] == completed_rows[1][0]
    assert len(reopened_rows[1]) == 2
    assert error is None, "A completed, forgotten scan falsely blocked a valid graceful drain"
    assert local == [("fresh", "completed")]
    assert durable == [("old", "completed", 1), ("fresh", "completed", 1)]
    assert calls == ["old", "fresh"] and effect.read_bytes() == b"old\nfresh\n"


def _note_report_scheduler_failure(failure, scheduler):
    """Report lifecycle evidence without rendering arbitrary worker errors."""
    if failure is None:
        return
    error = scheduler.error
    if error is None:
        category = "none"
    elif (type(error) is ValueError and len(error.args) == 1 and type(error.args[0]) is str
          and error.args[0] == "queued_at is later than now; check the clock domain"):
        category = "queue_policy_future_timestamp"
    else:
        category = "unclassified"
    failure.add_note(f"report_scheduler: worker_error={category}")


def test_persistent_reports_bound_callbacks_queue_and_history(tmp_path, durable_types):
    DurableQueue, Limits, QueueError, _ = durable_types
    entered, release = Event(), Event()
    lock = Lock()
    active = maximum = 0
    outputs = tmp_path / "reports"
    outputs.mkdir()

    def callback(item):
        nonlocal active, maximum
        with lock:
            active += 1
            maximum = max(maximum, active)
            if active == 2:
                entered.set()
        try:
            assert release.wait(5)
            (outputs / item["id"]).write_text(item["payload"]["body"], encoding="utf-8")
            return {"file": item["id"]}
        finally:
            with lock:
                active -= 1

    with DurableQueue(tmp_path / "queue.db", limits=Limits(max_items=6)) as queue:
        scheduler = Scheduler(DurableQueueAdapter(queue), callback,
                              concurrency=2, max_history=5)
        for index in range(5):
            scheduler.admit(f"report-{index}", {"body": f"Report {index}\n"})
        with pytest.raises(SchedulerCapacityError):
            scheduler.admit("history-full", {})
        scheduler.start()
        try:
            assert entered.wait(5)
            snapshot = queue.snapshot()
            assert sum(row["state"] == "leased" for row in snapshot.items) == 2
            assert sum(row["state"] == "queued" for row in snapshot.items) == 3
            release.set()
            for index in range(5):
                assert scheduler.wait(f"report-{index}", 5).status == "completed"
            scheduler.forget("report-0")
            scheduler.admit("report-5", {"body": "Report 5\n"})
            assert scheduler.wait("report-5", 5).status == "completed"
            scheduler.forget("report-5")
            with pytest.raises(QueueError) as raised:
                scheduler.admit("queue-full", {})
            assert raised.value.code == "item_budget"
        finally:
            release.set()
            _note_report_scheduler_failure(sys.exception(), scheduler)
            scheduler.stop()
        assert maximum == 2
    with DurableQueue(tmp_path / "queue.db") as reopened:
        assert [row["state"] for row in reopened.snapshot().items] == ["completed"] * 6
    assert {path.name: path.read_text(encoding="utf-8") for path in outputs.iterdir()} == {
        f"report-{index}": f"Report {index}\n" for index in range(6)}


@pytest.mark.parametrize("phase", ["selection", "claim"])
def test_durable_clock_follows_snapshot_during_concurrent_admission(
        tmp_path, durable_types, phase):
    DurableQueue, _, _, _ = durable_types
    reading, published = Event(), Event()
    operation = threading.local()
    clock = [10]
    calls = []
    output = tmp_path / "reports.txt"

    class GatedQueue(DurableQueue):
        def snapshot(self):
            if getattr(operation, "phase", None) == phase and not reading.is_set():
                reading.set()
                assert published.wait(5)
            return super().snapshot()

    class ObservedAdapter(DurableQueueAdapter):
        def ordered(self, **kwargs):
            operation.phase = "selection"
            try:
                return super().ordered(**kwargs)
            finally:
                operation.phase = None

        def claim(self, *args, **kwargs):
            operation.phase = "claim"
            try:
                return super().claim(*args, **kwargs)
            finally:
                operation.phase = None

    def callback(item):
        calls.append(item["id"])
        with output.open("a", encoding="utf-8") as stream:
            stream.write(item["payload"]["body"])

    path = tmp_path / "queue.db"
    with GatedQueue(path) as queue, DurableQueue(path) as writer:
        scheduler = Scheduler(ObservedAdapter(queue, clock=lambda: clock[0]),
                              callback, clock=lambda: clock[0])
        producer = Scheduler(DurableQueueAdapter(writer, clock=lambda: clock[0]),
                             callback, clock=lambda: clock[0])
        scheduler.admit("first", {"body": "First report\n"}, priority=10)
        scheduler.start()
        try:
            assert reading.wait(5)
            clock[0] = 11
            producer.admit("concurrent", {"body": "Concurrent report\n"})
            committed = writer.snapshot()
            assert committed.revision == 2
            assert [(row["id"], row["queued_at"], row["state"], row["attempts"])
                    for row in committed.items] == [
                ("first", 10, "queued", []), ("concurrent", 11, "queued", [])]
        finally:
            published.set()
            scheduler.stop()
        assert scheduler.error is None
        assert calls == ["first", "concurrent"]
        assert all(row.status == "completed" for row in scheduler.history())
    with DurableQueue(path) as reopened:
        rows = reopened.snapshot().items
        assert [row["state"] for row in rows] == ["completed", "completed"]
        assert [len(row["attempts"]) for row in rows] == [1, 1]
        assert [row["attempts"][0]["claimed_at"] for row in rows] == [11, 11]
    assert output.read_text(encoding="utf-8") == "First report\nConcurrent report\n"


def test_durable_cancel_observes_concurrent_admission_without_effect(tmp_path, durable_types):
    DurableQueue, _, _, Record = durable_types
    reading, published = Event(), Event()
    clock = [10]
    calls = []
    effect = tmp_path / "effect.txt"
    effect.write_bytes(b"untouched\n")

    class GatedQueue(DurableQueue):
        armed = False

        def snapshot(self):
            if self.armed:
                self.armed = False
                reading.set()
                assert published.wait(5)
            return super().snapshot()

    def callback(item):
        calls.append(item["id"])
        effect.write_bytes(b"unexpected effect\n")

    path = tmp_path / "queue.db"
    with GatedQueue(path) as queue, DurableQueue(path) as writer:
        scheduler = Scheduler(DurableQueueAdapter(queue, clock=lambda: clock[0]),
                              callback, clock=lambda: clock[0])
        scheduler.admit("target", {}, priority=10)
        queue.armed = True
        with ThreadPoolExecutor(max_workers=1) as executor:
            cancelling = executor.submit(scheduler.cancel, "target")
            try:
                assert reading.wait(5)
                clock[0] = 11
                writer.enqueue([Record("later", {}, queued_at=11)],
                               expected_revision=writer.snapshot().revision)
            finally:
                published.set()
            assert cancelling.result(timeout=5) is True
        assert scheduler.error is None
        assert scheduler.inspect("target").status == "cancelled"
        assert calls == []
        assert effect.read_bytes() == b"untouched\n"
    with DurableQueue(path) as reopened:
        rows = reopened.snapshot().items
        assert [(row["id"], row["state"], len(row["attempts"])) for row in rows] == [
            ("target", "failed", 1), ("later", "queued", 0)]
        assert rows[0]["attempts"][0]["claimed_at"] == 11
    assert effect.read_bytes() == b"untouched\n"


@pytest.mark.parametrize("cancel_after_drain", [False, True])
def test_durable_running_stop_snapshot_uses_current_clock_and_finite_scope(
        tmp_path, durable_types, cancel_after_drain):
    DurableQueue, _, _, Record = durable_types
    reading, published, running, finish = Event(), Event(), Event(), Event()
    clock = [10]
    calls = []
    effect = tmp_path / "reports.txt"

    class GatedQueue(DurableQueue):
        armed = False

        def snapshot(self):
            if self.armed:
                self.armed = False
                reading.set()
                assert published.wait(5)
            return super().snapshot()

    def callback(item):
        calls.append(item["id"])
        if item["id"] == "first":
            running.set()
            assert finish.wait(5)
        with effect.open("ab") as stream:
            stream.write((item["id"] + "\n").encode("utf-8"))

    path = tmp_path / "queue.db"
    with GatedQueue(path) as queue, DurableQueue(path) as writer:
        scheduler = Scheduler(DurableQueueAdapter(queue, clock=lambda: clock[0]),
                              callback, clock=lambda: clock[0])
        scheduler.admit("first", {}, priority=10)
        if cancel_after_drain:
            scheduler.admit("pending", {}, priority=1)
        scheduler.start()
        try:
            assert running.wait(5)
            if cancel_after_drain:
                scheduler.stop(wait=False)
            queue.armed = True
            with ThreadPoolExecutor(max_workers=1) as executor:
                stopping = executor.submit(scheduler.stop, cancel_pending=cancel_after_drain)
                try:
                    assert reading.wait(5)
                    clock[0] = 11
                    writer.enqueue([Record("later", {}, queued_at=11)],
                                   expected_revision=writer.snapshot().revision)
                finally:
                    published.set()
                    finish.set()
                stopping.result(timeout=5)
        finally:
            published.set()
            finish.set()
            scheduler.stop()
        assert scheduler.error is None
        assert calls == (["first"] if cancel_after_drain else ["first", "later"])
    with DurableQueue(path) as reopened:
        rows = reopened.snapshot().items
        assert [(row["id"], row["state"], len(row["attempts"])) for row in rows] == (
            [("first", "completed", 1), ("pending", "failed", 1), ("later", "queued", 0)]
            if cancel_after_drain else [("first", "completed", 1), ("later", "completed", 1)])
        assert rows[1]["attempts"][0]["claimed_at"] == 11
    assert effect.read_bytes() == (b"first\n" if cancel_after_drain else b"first\nlater\n")


def test_durable_stop_clock_follows_concurrent_admission_snapshot(tmp_path, durable_types):
    DurableQueue, _, _, _ = durable_types
    reading, published, armed = Event(), Event(), Event()
    clock = [10]
    calls = []

    class GatedQueue(DurableQueue):
        def snapshot(self):
            if armed.is_set() and not reading.is_set():
                reading.set()
                assert published.wait(5)
            return super().snapshot()

    path = tmp_path / "queue.db"
    with GatedQueue(path) as queue, DurableQueue(path) as writer:
        scheduler = Scheduler(DurableQueueAdapter(queue, clock=lambda: clock[0]),
                              calls.append, clock=lambda: clock[0])
        producer = Scheduler(DurableQueueAdapter(writer, clock=lambda: clock[0]),
                             calls.append, clock=lambda: clock[0])
        scheduler.admit("first", {})
        armed.set()
        with ThreadPoolExecutor(max_workers=1) as executor:
            stopping = executor.submit(scheduler.stop)
            try:
                assert reading.wait(5)
                clock[0] = 11
                producer.admit("concurrent", {})
                assert writer.snapshot().revision == 2
            finally:
                published.set()
            stopping.result(timeout=5)
        assert scheduler.error is None
        assert [(row.id, row.status) for row in scheduler.history()] == [
            ("first", "accepted"), ("concurrent", "accepted")]
    with DurableQueue(path) as reopened:
        assert [(row["id"], row["state"], row["attempts"])
                for row in reopened.snapshot().items] == [
            ("first", "queued", []), ("concurrent", "queued", [])]
    assert calls == []


@pytest.mark.parametrize("phase", ["selection", "claim"])
@pytest.mark.parametrize(("now", "message"), [
    (10, "queued_at is later than now"),
    (lambda: 10, "queued_at is later than now"),
    (lambda: -1, "now is below its minimum"),
    (lambda: float("nan"), "Invalid literal for Fraction: 'nan'"),
])
def test_durable_snapshot_clock_rejects_future_and_invalid_times(
        tmp_path, durable_types, phase, now, message):
    DurableQueue, _, _, Record = durable_types
    with DurableQueue(tmp_path / "queue.db") as queue:
        queue.enqueue([Record("future", {}, queued_at=11)], expected_revision=0)
        adapter = DurableQueueAdapter(queue)
        before = _queue_sql_preimage(queue.path)
        with pytest.raises(ValueError, match=message):
            if phase == "selection":
                adapter.ordered(now=now)
            else:
                adapter.claim("future", claimant="host", lease_seconds=1,
                              now=now, lease_id="request")
        assert _queue_sql_preimage(queue.path) == before


@pytest.mark.parametrize(("publish_during_read", "expected_error"), [
    (False, "queue_policy_future_timestamp"),
    (True, "none"),
])
def test_report_failure_note_preserves_timeout_and_future_queued_work(
        tmp_path, durable_types, publish_during_read, expected_error):
    DurableQueue, _, _, _ = durable_types
    release, exited = Event(), Event()
    calls = []

    class ObservedExit(Scheduler):
        def _run(self):
            try:
                assert release.wait(5)
                super()._run()
            finally:
                exited.set()

        @property
        def error(self):
            observed = super().error
            release.set()
            assert exited.wait(5)
            return observed

    path = tmp_path / "queue.db"
    with DurableQueue(path) as queue:
        scheduler = ObservedExit(DurableQueueAdapter(queue, clock=lambda: 10),
                                 calls.append, clock=lambda: 10)
        scheduler.admit("future-report", {"body": "private-report"}, queued_at=11)
        scheduler.start()
        try:
            if not publish_during_read:
                release.set()
                assert exited.wait(5)
            with pytest.raises(TimeoutError, match="Scheduler item is not terminal") as raised:
                try:
                    scheduler.wait("future-report", 0)
                finally:
                    _note_report_scheduler_failure(sys.exception(), scheduler)
            assert raised.value.__notes__ == [f"report_scheduler: worker_error={expected_error}"]
            assert scheduler.stopping and type(scheduler.error) is ValueError
        finally:
            release.set()
            scheduler.stop()

    with DurableQueue(path) as reopened:
        snapshot = reopened.snapshot()
    assert calls == []
    assert snapshot.revision == 1
    assert [(row["id"], row["state"], row["attempts"]) for row in snapshot.items] == [
        ("future-report", "queued", [])]


def test_real_prequeued_work_uses_atomic_queue_order_and_store_sequence(tmp_path, durable_types):
    DurableQueue, _, _, Record = durable_types
    calls = []
    with DurableQueue(tmp_path / "queue.db") as queue:
        queue.enqueue([Record("new-high", {}, priority=2, queued_at=100),
                       Record("old", {}, queued_at=0),
                       Record("equal-first", {}, priority=2, queued_at=100),
                       Record("equal-second", {}, priority=2, queued_at=100)], expected_revision=0)
        scheduler = Scheduler(DurableQueueAdapter(queue, clock=lambda: 100),
            lambda item: calls.append(item["id"]), clock=lambda: 100)
        scheduler.start()
        scheduler.stop()
        assert scheduler.error is None
        assert calls == ["old", "new-high", "equal-first", "equal-second"]
        with pytest.raises(ValueError, match="sequence"):
            scheduler.admit("sequence", {}, sequence=99)


def test_real_cancellation_survives_reopen_and_joins_running_callback(tmp_path, durable_types):
    DurableQueue, _, _, _ = durable_types
    entered, release = Event(), Event()
    admissions_done = Event()
    calls = []

    def callback(item):
        calls.append(item["id"])
        entered.set()
        assert admissions_done.wait(30)
        assert release.wait(5)

    with DurableQueue(tmp_path / "queue.db") as queue:
        scheduler = Scheduler(DurableQueueAdapter(queue), callback)
        scheduler.admit("running", {})
        stopper = ThreadPoolExecutor(max_workers=1)
        scheduler.start()
        try:
            assert entered.wait(5)
            scheduler.admit("low", {}, priority=0)
            scheduler.admit("high", {}, priority=5)
            admissions_done.set()
            cancellation = stopper.submit(
                scheduler.stop, wait=False, cancel_pending=True)
            cancellation.result(timeout=5)
            assert scheduler.inspect("running").status == "running"
            assert scheduler.inspect("high").status == "cancelled"
            assert scheduler.inspect("low").status == "cancelled"
        finally:
            release.set()
            admissions_done.set()
            stopper.shutdown()
            scheduler.stop()
        assert calls == ["running"]
    with DurableQueue(tmp_path / "queue.db") as reopened:
        adapter = DurableQueueAdapter(reopened)
        assert {row["id"]: row["status"] for row in adapter.snapshot()} == {
            "running": "completed", "low": "cancelled", "high": "cancelled"}
        stored = {row["id"]: row for row in reopened.snapshot().items}
        assert stored["high"]["state"] == "failed"
        assert stored["high"]["attempts"][-1]["evidence"] == {
            "scheduler": "cancelled_before_callback"}
        restarted = Scheduler(adapter, lambda item: calls.append(item["id"]))
        restarted.start()
        restarted.stop()
        assert calls == ["running"]


@pytest.mark.parametrize("acknowledgements", ["low_first", "high_first", "high_unknown"])
def test_real_joined_cancel_exposes_inflight_admission_failures(
        tmp_path, durable_types, acknowledgements):
    DurableQueue, _, _, _ = durable_types
    committed = {item_id: Event() for item_id in ("low", "high")}
    release = {item_id: Event() for item_id in ("low", "high")}
    joining = Event()
    calls, admission_errors, stop_errors = [], {}, []
    ack_error = ConnectionError("cancellation committed before acknowledgement loss")

    class Queue(DurableQueue):
        def settle(self, item_id, **kwargs):
            revision = super().settle(item_id, **kwargs)
            if (acknowledgements == "high_unknown" and item_id == "high"
                    and kwargs["evidence"] == {"scheduler": "cancelled_before_callback"}):
                raise ack_error
            return revision

    class DelayedAdapter(DurableQueueAdapter):
        def enqueue(self, record):
            row = super().enqueue(record)
            committed[record["id"]].set()
            assert release[record["id"]].wait(5)
            return row

    class JoiningScheduler(Scheduler):
        def _join(self):
            # Signal after stop's cancellation pass, before waiting for the
            # two real commits whose acknowledgements have not yet returned.
            joining.set()
            super()._join()

    with Queue(tmp_path / "queue.db") as queue:
        scheduler = JoiningScheduler(DelayedAdapter(queue, clock=lambda: 100),
            lambda item: calls.append(item["id"]), clock=lambda: 100, concurrency=2)

        def admit(item_id, priority):
            try:
                scheduler.admit(item_id, {"body": item_id}, priority=priority)
            except BaseException as error:
                admission_errors[item_id] = error

        def stop():
            try:
                scheduler.stop()
            except BaseException as error:
                stop_errors.append(error)

        admissions = {item_id: threading.Thread(target=admit, args=(item_id, priority))
                      for item_id, priority in (("low", 0), ("high", 10))}
        stopper = threading.Thread(target=stop)
        scheduler.start()
        try:
            for item_id, thread in admissions.items():
                thread.start()
                assert committed[item_id].wait(5)
            scheduler.stop(wait=False, cancel_pending=True)
            stopper.start()
            assert joining.wait(5)
            order = ("low", "high") if acknowledgements == "low_first" else ("high", "low")
            for item_id in order:
                release[item_id].set()
                admissions[item_id].join(5)
                assert not admissions[item_id].is_alive()
            stopper.join(5)
            assert not stopper.is_alive()
            assert stop_errors == [] and calls == []
            if acknowledgements == "low_first":
                assert set(admission_errors) == {"low"}
                refusal = admission_errors["low"]
                assert refusal.code == "not_eligible"
                assert "policy head" in str(refusal)
                assert scheduler.error is refusal
                assert scheduler.inspect("low").status == "accepted"
                assert scheduler.inspect("high").status == "cancelled"
            elif acknowledgements == "high_unknown":
                assert set(admission_errors) == {"high"}
                unknown = admission_errors["high"]
                assert isinstance(unknown, SchedulerUnknown)
                assert unknown.item_id == "high" and unknown.cause is ack_error
                assert scheduler.error is unknown
                assert scheduler.inspect("high").status == "unknown"
                assert scheduler.inspect("low").status == "cancelled"
                with pytest.raises(ValueError, match="reconciliation"):
                    scheduler.forget("high")
            else:
                assert admission_errors == {} and scheduler.error is None
                assert {row.status for row in scheduler.history()} == {"cancelled"}
        finally:
            for event in release.values():
                event.set()
            for thread in (*admissions.values(), stopper):
                if thread.ident is not None:
                    thread.join(5)
            if scheduler.started:
                scheduler.stop()
    with DurableQueue(tmp_path / "queue.db") as reopened:
        stored = {row["id"]: row for row in reopened.snapshot().items}
        assert stored["high"]["state"] == "failed"
        assert len(stored["high"]["attempts"]) == 1
        assert stored["high"]["attempts"][0]["evidence"] == {
            "scheduler": "cancelled_before_callback"}
        if acknowledgements == "low_first":
            assert stored["low"]["state"] == "queued" and stored["low"]["attempts"] == []
        else:
            assert stored["low"]["state"] == "failed"
            assert len(stored["low"]["attempts"]) == 1


def test_real_cancel_readback_after_committed_ack_loss(tmp_path, durable_types):
    DurableQueue, _, _, _ = durable_types
    ack_error = ConnectionError("cancellation acknowledgement lost")

    class LostCancelQueue(DurableQueue):
        def settle(self, item_id, **kwargs):
            result = super().settle(item_id, **kwargs)
            if kwargs["evidence"] == {"scheduler": "cancelled_before_callback"}:
                raise ack_error
            return result

    with LostCancelQueue(tmp_path / "queue.db") as queue:
        scheduler = Scheduler(DurableQueueAdapter(queue), lambda item: item["id"], max_history=1)
        scheduler.admit("first", {})
        with pytest.raises(SchedulerUnknown):
            scheduler.cancel("first")
        assert scheduler.inspect("first").status == "unknown"
        result = scheduler.reconcile("first", outcome="cancelled")
        assert result.status == "cancelled" and result.error is ack_error
        scheduler.forget("first")
        scheduler.admit("second", {})
        scheduler.start()
        scheduler.stop()
        assert scheduler.inspect("second").value == "second"


def test_real_retry_ack_readback_preserves_tokens_and_dispatches_once(tmp_path, durable_types):
    DurableQueue, _, QueueError, _ = durable_types
    mutations, tokens = [], []
    entered, release = Event(), Event()
    evidence = {"external_readback": "absent", "prior_worker": "stopped"}

    class LostRetryQueue(DurableQueue):
        def reconcile(self, item_id, **kwargs):
            mutations.append(item_id)
            super().reconcile(item_id, **kwargs)
            raise ConnectionError("retry acknowledgement lost")

    def callback(item):
        tokens.append(item["lease"]["token"])
        if len(tokens) == 1:
            raise OutcomeUnknown("external invocation needs readback")
        entered.set()
        assert release.wait(5)
        return "report receipt"

    with LostRetryQueue(tmp_path / "queue.db") as queue:
        scheduler = Scheduler(DurableQueueAdapter(queue), callback, max_history=1)
        scheduler.admit("report", {})
        scheduler.start()
        try:
            assert scheduler.wait("report", 5).status == "unknown"
            with pytest.raises(SchedulerUnknown):
                scheduler.reconcile("report", outcome="queued", evidence=evidence)
            assert queue.snapshot().items[0]["state"] == "queued"
            assert scheduler.inspect("report").status == "unknown"
            with pytest.raises(SchedulerError, match="original authorization"):
                scheduler.reconcile("report", outcome="queued", evidence={"different": True})
            assert scheduler.reconcile("report", outcome="queued", evidence=evidence).status == "accepted"
            assert entered.wait(5)
            with pytest.raises(QueueError) as raised:
                queue.settle("report", expected_revision=queue.snapshot().revision, token=tokens[0],
                             outcome="completed", evidence={"late": True}, now=Fraction(str(time.time())))
            assert raised.value.code == "lease_conflict"
            assert len(set(tokens)) == 2
            assert queue.snapshot().items[0]["state"] == "leased"
            release.set()
            assert scheduler.wait("report", 5).value == "report receipt"
        finally:
            release.set()
            scheduler.stop()
    assert mutations == ["report"]
    assert len(tokens) == 2


@pytest.mark.parametrize("outcome", ["completed", "failed"])
def test_real_settlement_readback_retains_callback_evidence(tmp_path, durable_types, outcome):
    DurableQueue, _, _, _ = durable_types
    ack_error, callback_error = ConnectionError("settlement committed"), ValueError("report failed")
    receipt = {"report": "saved"}
    calls = []

    class LostSettlementQueue(DurableQueue):
        def settle(self, item_id, **kwargs):
            result = super().settle(item_id, **kwargs)
            if item_id == "first":
                raise ack_error
            return result

    def callback(item):
        calls.append(item["id"])
        if item["id"] == "first" and outcome == "failed":
            raise callback_error
        return receipt

    with LostSettlementQueue(tmp_path / "queue.db") as queue:
        scheduler = Scheduler(DurableQueueAdapter(queue), callback, max_history=1)
        scheduler.admit("first", {})
        scheduler.start()
        try:
            assert scheduler.wait("first", 5).status == "unknown"
            result = scheduler.reconcile("first", outcome=outcome)
            assert result.status == outcome
            assert result.settlement_error is ack_error
            if outcome == "completed":
                assert result.value is receipt
            else:
                assert result.callback_error is callback_error
            scheduler.forget("first")
            scheduler.admit("second", {})
            assert scheduler.wait("second", 5).status == "completed"
        finally:
            scheduler.stop()
    assert calls == ["first", "second"]


def test_process_exit_after_effect_requires_reconciliation_without_replay(tmp_path, durable_types):
    DurableQueue, _, _, _ = durable_types
    script = textwrap.dedent('''
        import os, sys
        from pathlib import Path
        from plaina.durable_queue import DurableQueue
        from plaina.scheduler import DurableQueueAdapter, Scheduler
        queue = DurableQueue(sys.argv[1])
        def callback(item):
            Path(sys.argv[2]).write_bytes(b"original report\\n")
            os._exit(23)
        scheduler = Scheduler(DurableQueueAdapter(queue, clock=lambda: 0), callback,
                              clock=lambda: 0, lease_seconds=10)
        scheduler.admit("report", {})
        scheduler.start()
        scheduler.stop()
    ''')
    db, effect = tmp_path / "queue.db", tmp_path / "report.txt"
    env = dict(os.environ, PYTHONPATH=str(Path(__file__).resolve().parents[1] / "src"))
    completed = subprocess.run([sys.executable, "-B", "-c", script, str(db), str(effect)],
        cwd=tmp_path, env=env, capture_output=True, text=True, timeout=30)
    assert completed.returncode == 23, completed.stdout + completed.stderr
    assert effect.read_bytes() == b"original report\n"
    calls = []
    with DurableQueue(db) as queue:
        original = queue.snapshot().items[0]
        assert original["state"] == "leased"
        scheduler = Scheduler(DurableQueueAdapter(queue, clock=lambda: 10),
                              lambda item: calls.append(item["id"]), clock=lambda: 10)
        scheduler.recover()
        assert scheduler.inspect("report").status == "unknown"
        scheduler.start()
        try:
            result = scheduler.reconcile("report", outcome="completed",
                evidence={"file_readback": "original report", "prior_process": "exited"})
            assert result.status == "completed"
            scheduler.admit("new-report", {})
            assert scheduler.wait("new-report", 5).status == "completed"
        finally:
            scheduler.stop()
        persisted = queue.snapshot().items[0]
        assert persisted["attempts"][0]["token"] == original["attempts"][0]["token"]
        assert len(persisted["attempts"]) == 1
        assert persisted["attempts"][0]["reconciliation"]["resolution"] == "completed"
    assert calls == ["new-report"]
    assert effect.read_bytes() == b"original report\n"


def test_real_unknown_is_never_replayed_on_reopen(tmp_path, durable_types):
    DurableQueue, _, _, _ = durable_types
    calls = []

    def callback(item):
        calls.append(item["id"])
        raise OutcomeUnknown("inspect remote report receipt")

    with DurableQueue(tmp_path / "queue.db") as queue:
        scheduler = Scheduler(DurableQueueAdapter(queue), callback)
        scheduler.admit("uncertain", {})
        scheduler.start()
        assert scheduler.wait("uncertain", 5).status == "unknown"
        scheduler.stop()
    with DurableQueue(tmp_path / "queue.db") as reopened:
        restarted = Scheduler(DurableQueueAdapter(reopened), callback)
        restarted.start()
        restarted.stop()
        assert restarted.inspect("uncertain").status == "unknown"
    assert calls == ["uncertain"]


def test_real_claim_reservation_does_not_fence_the_next_policy_item(tmp_path, durable_types):
    DurableQueue, _, _, _ = durable_types
    reserved, scanned, release = Event(), Event(), Event()

    class GatedScheduler(Scheduler):
        def _execute(self, item_id):
            if item_id == "first":
                reserved.set()
                assert release.wait(5)
            super()._execute(item_id)
            if item_id == "second":
                scanned.set()

        def _next_candidate(self):
            item_id = super()._next_candidate()
            if item_id is None and reserved.is_set():
                scanned.set()
            return item_id

    calls = []
    with DurableQueue(tmp_path / "queue.db") as queue:
        scheduler = GatedScheduler(DurableQueueAdapter(queue),
            lambda item: calls.append(item["id"]), concurrency=2)
        scheduler.admit("first", {})
        scheduler.admit("second", {})
        scheduler.start()
        try:
            assert reserved.wait(5)
            assert scanned.wait(5)
            release.set()
            scheduler.stop()
        finally:
            release.set()
            scheduler.stop()
        assert calls == ["first", "second"]
        assert [row.status for row in scheduler.history()] == ["completed", "completed"]


def test_real_expired_callback_retains_receipt_until_explicit_reconciliation(tmp_path, durable_types):
    DurableQueue, _, _, _ = durable_types
    clock = [0]
    receipt = {"file": "report.txt"}

    def callback(item):
        clock[0] = 2
        return receipt

    with DurableQueue(tmp_path / "queue.db") as queue:
        scheduler = Scheduler(DurableQueueAdapter(queue, clock=lambda: clock[0]), callback,
                              clock=lambda: clock[0], lease_seconds=1)
        scheduler.admit("report", {})
        scheduler.start()
        try:
            result = scheduler.wait("report", 5)
            assert result.status == "unknown"
            assert result.value is receipt
            assert result.settlement_error.code == "lease_expired"
            assert queue.snapshot().items[0]["state"] == "leased"
            result = scheduler.reconcile("report", outcome="completed", evidence={"file_verified": True})
            assert result.status == "completed" and result.value is receipt
        finally:
            scheduler.stop()


def test_real_nonhead_cancellation_refuses_without_mutation(tmp_path, durable_types):
    DurableQueue, _, _, _ = durable_types
    with DurableQueue(tmp_path / "queue.db") as queue:
        scheduler = Scheduler(DurableQueueAdapter(queue), lambda item: None)
        scheduler.admit("low", {}, priority=0)
        scheduler.admit("high", {}, priority=10)
        before = queue.snapshot()
        with pytest.raises(SchedulerError, match="policy head"):
            scheduler.cancel("low")
        assert queue.snapshot() == before
        assert scheduler.inspect("low").status == "accepted"
        scheduler.stop(cancel_pending=True)
        assert [row.status for row in scheduler.history()] == ["cancelled", "cancelled"]


@pytest.mark.parametrize("stop_before_refusal", [False, True])
def test_real_revision_refusal_leaves_work_accepted_and_stops_visibly(
        tmp_path, durable_types, monkeypatch, stop_before_refusal):
    DurableQueue, _, _, Record = durable_types
    import plaina.scheduler as module

    run_worker, worker_exited = Event(), Event()

    def thread_factory(*, target, **kwargs):
        def run():
            try:
                assert run_worker.wait(5)
                target()
            finally:
                worker_exited.set()
        return threading.Thread(target=run, **kwargs)

    monkeypatch.setattr(module, "Thread", thread_factory)

    class RacingQueue(DurableQueue):
        def claim(self, **kwargs):
            self.enqueue([Record("external", {}, queued_at=0)],
                         expected_revision=self.snapshot().revision)
            return super().claim(**kwargs)

    with RacingQueue(tmp_path / "queue.db") as queue:
        scheduler = Scheduler(DurableQueueAdapter(queue), lambda item: pytest.fail("claim refused"))
        scheduler.admit("report", {})
        scheduler.start()
        try:
            if stop_before_refusal:
                scheduler.stop(wait=False)
            run_worker.set()
            assert worker_exited.wait(5)
        finally:
            run_worker.set()
            scheduler.stop()
        assert scheduler.error.code == "stale_revision"
        assert scheduler.inspect("report").status == "accepted"
        assert [row["state"] for row in queue.snapshot().items] == ["queued", "queued"]
        assert [row["attempts"] for row in queue.snapshot().items] == [[], []]
        refused = queue.snapshot()
        scheduler.stop()
        assert scheduler.error.code == "stale_revision"
        assert queue.snapshot() == refused


def test_real_admission_acknowledged_after_claim_refusal_is_not_cancelled(
        tmp_path, durable_types, monkeypatch):
    DurableQueue, _, _, Record = durable_types
    import plaina.scheduler as module

    admitted, acknowledge = Event(), Event()
    run_worker, worker_exited = Event(), Event()
    result, errors = [], []

    def thread_factory(*, target, **kwargs):
        def run():
            try:
                assert run_worker.wait(5)
                target()
            finally:
                worker_exited.set()
        return threading.Thread(target=run, **kwargs)

    monkeypatch.setattr(module, "Thread", thread_factory)

    class RacingQueue(DurableQueue):
        def claim(self, **kwargs):
            self.enqueue([Record("external", {}, queued_at=0)],
                         expected_revision=self.snapshot().revision)
            return super().claim(**kwargs)

    class DelayedAdapter(DurableQueueAdapter):
        def enqueue(self, record):
            row = super().enqueue(record)
            if record["id"] == "late":
                admitted.set()
                assert acknowledge.wait(5)
            return row

    with RacingQueue(tmp_path / "queue.db") as queue:
        scheduler = Scheduler(DelayedAdapter(queue), lambda item: pytest.fail("claim refused"))
        scheduler.admit("report", {})
        scheduler.start()

        def admit():
            try:
                result.append(scheduler.admit("late", {}))
            except BaseException as error:
                errors.append(error)

        admission = threading.Thread(target=admit)
        admission.start()
        try:
            assert admitted.wait(5)
            run_worker.set()
            assert worker_exited.wait(5)
            assert scheduler.error.code == "stale_revision"
        finally:
            run_worker.set()
            acknowledge.set()
            admission.join(5)
            scheduler.stop()
        assert not admission.is_alive()
        assert errors == [] and result == ["late"]
        assert scheduler.error.code == "stale_revision"
        assert scheduler.inspect("late").status == "accepted"
        assert {row["id"]: (row["state"], row["attempts"]) for row in queue.snapshot().items} == {
            "report": ("queued", []), "late": ("queued", []), "external": ("queued", [])}


def test_real_later_external_head_blocks_drain_visibly_without_claiming_it(tmp_path, durable_types):
    DurableQueue, _, _, Record = durable_types
    entered, release = Event(), Event()
    calls = []

    def callback(item):
        calls.append(item["id"])
        entered.set()
        assert release.wait(5)

    with DurableQueue(tmp_path / "queue.db") as queue:
        scheduler = Scheduler(DurableQueueAdapter(queue), callback)
        scheduler.admit("running", {})
        scheduler.start()
        try:
            assert entered.wait(5)
            scheduler.admit("pending", {})
            scheduler.stop(wait=False)
            queue.enqueue([Record("later", {}, priority=10, queued_at=0)],
                          expected_revision=queue.snapshot().revision)
            release.set()
        finally:
            release.set()
            scheduler.stop()
        assert calls == ["running"]
        assert isinstance(scheduler.error, SchedulerError)
        assert "shutdown scope" in str(scheduler.error)
        assert {row["id"]: row["state"] for row in queue.snapshot().items} == {
            "running": "completed", "pending": "queued", "later": "queued"}


def test_real_admission_readback_restores_acceptance_without_reenqueue(tmp_path, durable_types):
    DurableQueue, _, _, _ = durable_types
    ack_error = ConnectionError("admission committed before acknowledgement loss")
    admissions = []
    output = tmp_path / "reports.txt"

    class LostAdmissionQueue(DurableQueue):
        def enqueue(self, records, **kwargs):
            records = tuple(records)
            admissions.extend(record.id for record in records)
            result = super().enqueue(records, **kwargs)
            if records[0].id == "first":
                raise ack_error
            return result

    def callback(item):
        with output.open("a", encoding="utf-8") as stream:
            stream.write(item["payload"]["body"] + "\n")

    with LostAdmissionQueue(tmp_path / "queue.db") as queue:
        scheduler = Scheduler(DurableQueueAdapter(queue), callback, max_history=1)
        with pytest.raises(SchedulerUnknown) as raised:
            scheduler.admit("first", {"body": "First report"}, priority=3, queued_at=0)
        assert raised.value.cause is ack_error
        with DurableQueue(queue.path) as observer:
            before = observer.snapshot()
        assert before.items[0]["state"] == "queued"
        assert before.items[0]["attempts"] == []
        result = scheduler.reconcile("first", outcome="queued")
        assert result.status == "accepted" and result.error is ack_error
        assert queue.snapshot() == before
        assert not output.exists()
        scheduler.start()
        try:
            assert scheduler.wait("first", 5).status == "completed"
            scheduler.forget("first")
            scheduler.admit("second", {"body": "Second report"})
            assert scheduler.wait("second", 5).status == "completed"
        finally:
            scheduler.stop()
        assert scheduler.error is None
        assert admissions == ["first", "second"]
    with DurableQueue(tmp_path / "queue.db") as reopened:
        assert [len(item["attempts"]) for item in reopened.snapshot().items] == [1, 1]
        assert [item["state"] for item in reopened.snapshot().items] == ["completed"] * 2
    assert output.read_text(encoding="utf-8") == "First report\nSecond report\n"


@pytest.mark.parametrize("mismatch", ["payload", "priority", "queued_at", "attempts"])
def test_real_admission_readback_rejects_mismatched_or_attempted_work(tmp_path, durable_types, mismatch):
    DurableQueue, _, _, Record = durable_types
    ack_error = ConnectionError("admission acknowledgement lost")

    class LostAdmissionQueue(DurableQueue):
        def enqueue(self, records, **kwargs):
            super().enqueue(records, **kwargs)
            raise ack_error

    with LostAdmissionQueue(tmp_path / "queue.db") as queue, DurableQueue(tmp_path / "other.db") as other:
        adapter = DurableQueueAdapter(queue)
        scheduler = Scheduler(adapter, lambda item: pytest.fail("unknown work dispatched"), max_history=1)
        with pytest.raises(SchedulerUnknown):
            scheduler.admit("report", {"body": "original"}, priority=3, queued_at=0)
        if mismatch == "attempts":
            claims = queue.claim(expected_revision=queue.snapshot().revision,
                claimant="other-host", now=0, lease_seconds=1)
            queue.settle("report", expected_revision=claims.revision,
                token=claims.items[0]["attempts"][-1]["token"], outcome="unknown",
                evidence={"external": "uncertain"}, now=0)
            queue.reconcile("report", expected_revision=queue.snapshot().revision,
                resolution="retry", evidence={"external": "absent", "worker": "stopped"}, now=1)
        else:
            # A different real store with the same ID is not proof of admission.
            record = dict(id="report", payload={"body": "original"}, priority=3, queued_at=0)
            record[mismatch] = {"body": "different"} if mismatch == "payload" else 2
            other.enqueue([Record(**record)], expected_revision=0)
            adapter.queue = other
        before = adapter.queue.snapshot()
        with pytest.raises(SchedulerError, match="original unclaimed admission"):
            scheduler.reconcile("report", outcome="queued", evidence={"retry": "requested"})
        assert adapter.queue.snapshot() == before
        assert scheduler.inspect("report").status == "unknown"
        assert scheduler.inspect("report").error is ack_error
        with pytest.raises(SchedulerCapacityError):
            scheduler.admit("blocked", {})
        with pytest.raises(ValueError, match="reconciliation"):
            scheduler.forget("report")
        scheduler.stop()


@pytest.mark.parametrize("stage", ["admission", "retry"])
def test_real_unacknowledged_policy_head_exposes_incomplete_drain(tmp_path, durable_types, stage):
    DurableQueue, _, _, _ = durable_types
    calls = []
    entered, release = Event(), Event()
    ack_error = ConnectionError("queue commit acknowledgement lost")

    class LostAcknowledgementQueue(DurableQueue):
        def enqueue(self, records, **kwargs):
            records = tuple(records)
            result = super().enqueue(records, **kwargs)
            if stage == "admission" and records[0].id == "uncertain":
                raise ack_error
            return result

        def reconcile(self, item_id, **kwargs):
            super().reconcile(item_id, **kwargs)
            raise ack_error

    def callback(item):
        calls.append(item["id"])
        if item["id"] == "uncertain":
            raise OutcomeUnknown("report effect needs readback")
        entered.set()
        assert release.wait(5)

    with LostAcknowledgementQueue(tmp_path / "queue.db") as queue:
        scheduler = Scheduler(DurableQueueAdapter(queue), callback)
        # Hold the worker so the uncertain head is committed before shutdown.
        scheduler.admit("running", {})
        scheduler.start()
        try:
            assert entered.wait(5)
            if stage == "admission":
                with pytest.raises(SchedulerUnknown):
                    scheduler.admit("uncertain", {}, priority=10)
            else:
                scheduler.admit("uncertain", {}, priority=10)
                release.set()
                assert scheduler.wait("uncertain", 5).status == "unknown"
                with pytest.raises(SchedulerUnknown):
                    scheduler.reconcile("uncertain", outcome="queued",
                        evidence={"effect": "absent", "prior_worker": "stopped"})
            scheduler.admit("ordinary", {})
            scheduler.stop(wait=False)
        finally:
            release.set()
            scheduler.stop()
        assert isinstance(scheduler.error, SchedulerError)
        assert "policy head" in str(scheduler.error)
        assert scheduler.inspect("uncertain").status == "unknown"
        assert scheduler.inspect("ordinary").status == "accepted"
        assert calls == (["running"] if stage == "admission" else ["running", "uncertain"])
        assert not scheduler.started
    with DurableQueue(tmp_path / "queue.db") as reopened:
        stored = {row["id"]: row for row in reopened.snapshot().items}
        assert stored["ordinary"]["state"] == "queued"
        assert stored["ordinary"]["attempts"] == []
        assert stored["uncertain"]["state"] == "queued"
        assert len(stored["uncertain"]["attempts"]) == (0 if stage == "admission" else 1)


def test_real_inflight_admission_ack_loss_invalidates_empty_drain_scan(tmp_path, durable_types):
    DurableQueue, _, _, _ = durable_types
    admitting, publish, captured, resume, armed = (Event() for _ in range(5))
    errors = []

    class GatedQueue(DurableQueue):
        def enqueue(self, records, **kwargs):
            admitting.set()
            assert publish.wait(5)
            super().enqueue(records, **kwargs)
            raise ConnectionError("admission committed before acknowledgement loss")

    class GatedScheduler(Scheduler):
        def _next_candidate(self):
            candidate = super()._next_candidate()
            if candidate is None and armed.is_set() and not captured.is_set():
                captured.set()
                assert resume.wait(5)
            return candidate

    with GatedQueue(tmp_path / "queue.db") as queue:
        scheduler = GatedScheduler(DurableQueueAdapter(queue),
            lambda item: pytest.fail("unacknowledged work dispatched"), poll_interval=0.001)

        def admit():
            try:
                scheduler.admit("inflight", {})
            except BaseException as error:
                errors.append(error)

        scheduler.start()
        admission = threading.Thread(target=admit)
        admission.start()
        try:
            assert admitting.wait(5)
            scheduler.stop(wait=False)
            armed.set()
            assert captured.wait(5)
            publish.set()
            admission.join(5)
            assert not admission.is_alive()
            assert len(errors) == 1 and isinstance(errors[0], SchedulerUnknown)
        finally:
            publish.set()
            resume.set()
            admission.join(5)
            scheduler.stop()
        assert isinstance(scheduler.error, SchedulerError)
        assert "policy head" in str(scheduler.error)
        assert scheduler.inspect("inflight").status == "unknown"
        assert queue.snapshot().items[0]["attempts"] == []
        assert not scheduler.started


@pytest.mark.parametrize("recovery", ["admission_readback", "retry_mutation", "retry_readback"])
def test_real_reconciliation_invalidates_empty_scan_before_draining_stop(tmp_path, durable_types, recovery):
    DurableQueue, _, _, Record = durable_types
    captured, resume = Event(), Event()
    admissions, retries, calls = [], [], []
    ack_error = ConnectionError("queue committed before acknowledgement loss")
    evidence = {"effect_readback": "absent", "prior_worker": "stopped"}
    output = tmp_path / "report.txt"

    class LostAcknowledgementQueue(DurableQueue):
        def enqueue(self, records, **kwargs):
            records = tuple(records)
            admissions.extend(record.id for record in records)
            result = super().enqueue(records, **kwargs)
            if recovery == "admission_readback":
                raise ack_error
            return result

        def reconcile(self, item_id, **kwargs):
            retries.append(item_id)
            result = super().reconcile(item_id, **kwargs)
            if recovery == "retry_readback":
                raise ack_error
            return result

    class GatedScheduler(Scheduler):
        def _next_candidate(self):
            candidate = super()._next_candidate()
            if candidate is None and not captured.is_set():
                captured.set()
                assert resume.wait(5)
            return candidate

    def callback(item):
        calls.append(item["id"])
        output.write_text(item["payload"]["body"], encoding="utf-8")
        return "report saved"

    with LostAcknowledgementQueue(tmp_path / "queue.db") as queue:
        scheduler = GatedScheduler(DurableQueueAdapter(queue, clock=lambda: 1), callback,
                                   clock=lambda: 1)
        if recovery == "admission_readback":
            with pytest.raises(SchedulerUnknown):
                scheduler.admit("report", {"body": "Report ready"}, queued_at=0)
        else:
            queue.enqueue([Record("report", {"body": "Report ready"})], expected_revision=0)
            claims = queue.claim(expected_revision=queue.snapshot().revision,
                                 claimant="prior-host", now=0, lease_seconds=1)
            queue.settle("report", expected_revision=claims.revision,
                         token=claims.items[0]["attempts"][-1]["token"], outcome="unknown",
                         evidence={"effect": "uncertain"}, now=0)
            scheduler.recover()
            if recovery == "retry_readback":
                with pytest.raises(SchedulerUnknown):
                    scheduler.reconcile("report", outcome="queued", evidence=evidence)
        scheduler.start()
        try:
            # The worker has skipped this unknown item and selected no candidate.
            assert captured.wait(5)
            assert scheduler.inspect("report").status == "unknown"
            assert calls == [] and not output.exists()
            before = queue.snapshot()
            result = scheduler.reconcile("report", outcome="queued", evidence=evidence)
            assert result.status == "accepted"
            if recovery != "retry_mutation":
                assert queue.snapshot() == before
            if recovery == "admission_readback":
                assert result.error is ack_error
            elif recovery == "retry_readback":
                assert result.settlement_error is ack_error
            assert queue.snapshot().items[0]["state"] == "queued"
            # Stop captures the now-accepted item before the stale scan resumes.
            scheduler.stop(wait=False)
        finally:
            resume.set()
            scheduler.stop()
        assert scheduler.error is None
        assert not scheduler.started
        assert calls == ["report"]
        assert scheduler.inspect("report").status == "completed"
        assert scheduler.inspect("report").value == "report saved"
        assert admissions == ["report"]
        assert retries == ([] if recovery == "admission_readback" else ["report"])
    with DurableQueue(tmp_path / "queue.db") as reopened:
        row = reopened.snapshot().items[0]
        assert row["state"] == "completed"
        tokens = [attempt["token"] for attempt in row["attempts"]]
        assert len(tokens) == (1 if recovery == "admission_readback" else 2)
        assert len(set(tokens)) == len(tokens)
    assert output.read_text(encoding="utf-8") == "Report ready"
