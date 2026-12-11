"""Selected observation through real durable queue and callback boundaries."""

from contextlib import closing, contextmanager
from fractions import Fraction
from queue import Queue
import sqlite3
from threading import Event, Thread, TIMEOUT_MAX, current_thread
from types import SimpleNamespace

import pytest

import plaina.scheduler as module
from plaina.durable_queue import DurableQueue, Record
from plaina.execution import OutcomeUnknown
from plaina.scheduler import DurableQueueAdapter, Scheduler


def _stored(path):
    """Independent readback of all persisted queue state, including revision."""
    with closing(sqlite3.connect(path)) as database:
        database.execute("BEGIN")
        return (database.execute("SELECT * FROM meta ORDER BY singleton").fetchall(),
                database.execute("SELECT * FROM items ORDER BY sequence").fetchall())


@contextmanager
def _harness(queue, callback, *, releases=(), **options):
    scheduler = Scheduler(DurableQueueAdapter(queue, clock=lambda: 10), callback,
                          clock=lambda: 10, **options)
    observers = {}
    native_wait = scheduler._condition.wait

    def traced_wait(timeout=None):
        entries = observers.get(current_thread())
        if entries is not None:
            entries.put(timeout)
        return native_wait(timeout)

    scheduler._condition.wait = traced_wait

    def observe(selection, timeout=None):
        entries, results, errors = Queue(), [], []

        def run():
            try:
                results.append(scheduler.wait_any(selection, timeout))
            except BaseException as error:
                errors.append(error)

        thread = Thread(target=run, daemon=True)
        observers[thread] = entries
        thread.start()
        return thread, entries, results, errors

    try:
        yield scheduler, observe
    finally:
        for event in releases:
            event.set()
        scheduler.stop(wait=False, cancel_pending=True)
        threads = (*scheduler._threads, *observers)
        for thread in threads:
            thread.join(5)
        assert not any(thread.is_alive() for thread in threads), "leaked callback or observer"
        scheduler.stop()
        assert scheduler.error is None


@pytest.mark.parametrize("timeout", [None, 30, TIMEOUT_MAX * 2, 1e100, 10**1000],
                         ids=["unbounded", "seconds", "native-limit", "huge-float", "huge-int"])
@pytest.mark.parametrize("status", ["completed", "failed", "unknown"])
def test_second_settles_before_blocked_first_with_original_evidence(tmp_path, timeout, status):
    entered = {item_id: Event() for item_id in ("first", "second")}
    releases = {item_id: Event() for item_id in entered}
    calls, value = [], {"receipt": ["original"]}
    error = (ValueError("failed callback") if status == "failed" else
             OutcomeUnknown("effect needs readback") if status == "unknown" else None)

    def callback(item):
        calls.append(item["id"])
        entered[item["id"]].set()
        assert releases[item["id"]].wait(5)
        if item["id"] == "second" and error is not None:
            raise error
        return value

    with DurableQueue(tmp_path / "queue.db") as queue, _harness(
            queue, callback, concurrency=2, releases=releases.values()) as (scheduler, observe):
        scheduler.admit("first", {"parts": ["first"]})
        scheduler.admit("second", {"parts": ["second"]})
        scheduler.start()
        assert all(event.wait(5) for event in entered.values())
        before = _stored(queue.path)
        history = scheduler.history()
        with pytest.raises(TimeoutError):
            scheduler.wait_any(["first", "second"], 0)
        selection = ["first", "second"]
        thread, entries, results, errors = observe(selection, timeout)
        assert 0 < entries.get(timeout=5) <= TIMEOUT_MAX
        # Entry into the native wait proves the caller's selection was frozen.
        selection[:] = ["missing"]
        assert scheduler.history() == history
        assert _stored(queue.path) == before
        releases["second"].set()
        thread.join(5)
        assert not thread.is_alive() and errors == []
        result, = results
        assert (result.id, result.status) == ("second", status)
        assert not releases["first"].is_set()
        assert scheduler.inspect("first").status == "running"
        assert sorted(calls) == ["first", "second"]
        assert result.value is (value if error is None else None)
        assert result.error is error and result.callback_error is error
        assert result.settlement_error is None
        stored_second = queue.snapshot().items[1]
        assert stored_second["state"] == status
        assert len(stored_second["attempts"]) == 1
        marker = {"completed": "callback_completed", "failed": "callback_failed",
                  "unknown": "callback_unknown"}[status]
        assert stored_second["attempts"][0]["evidence"] == {"scheduler": marker}
        stored = _stored(queue.path)
        result.item["payload"]["parts"].append("detached edit")
        result.item["attempts"][0]["evidence"]["scheduler"] = "detached edit"
        again = scheduler.wait_any(("first", "second"), 0)
        assert again.item["payload"] == {"parts": ["second"]}
        assert again.item["attempts"] == stored_second["attempts"]
        assert again.value is result.value and again.callback_error is error
        assert _stored(queue.path) == stored


class _String(str):
    pass


class _List(list):
    pass


class _Tuple(tuple):
    pass


class _Int(int):
    pass


class _Float(float):
    pass


class _PrivateValue:
    def __repr__(self):
        raise AssertionError("invalid input was rendered")


class _NoObservation:
    def __enter__(self):
        raise AssertionError("invalid input reached observation")

    def __exit__(self, *exc):
        return False


@pytest.mark.parametrize("selection", [
    None, "first", b"first", {"first"}, {"first": 1}, iter(["first"]),
    _List(["first"]), _Tuple(("first",)), [], (), ["first", "first"],
    ["first", "second", "third"], [""], [1], [True], [None], [[]],
    [_String("first")], ["\ud800"], ["\udfff"], ["first", "\ud800"],
    ["\ud83d\ude00"], [_PrivateValue()],
], ids=["none", "text", "bytes", "set", "mapping", "iterator", "list-subclass",
        "tuple-subclass", "empty-list", "empty-tuple", "duplicate", "over-limit",
        "empty-id", "integer-id", "bool-id", "none-id", "list-id", "string-subclass",
        "high-surrogate", "low-surrogate", "later-surrogate", "surrogate-pair", "private"])
def test_selection_validation_precedes_observation_and_queue_access(selection):
    scheduler = Scheduler(object(), lambda item: None, max_history=2)
    scheduler._condition = _NoObservation()
    with pytest.raises(ValueError):
        scheduler.wait_any(selection, 0)


@pytest.mark.parametrize("replacement", [[], ["first", "second"]],
                         ids=["cleared", "over-limit"])
@pytest.mark.parametrize("timeout", [None, 0], ids=["unbounded", "poll"])
def test_frozen_selection_size_is_validated_after_concurrent_mutation(
        monkeypatch, replacement, timeout):
    scheduler = Scheduler(object(), lambda item: None, max_history=1)
    scheduler._condition = _NoObservation()
    selection = ["first"]
    copying, resume = Event(), Event()
    errors = []

    def controlled_copy(values):
        # Pause at the copy boundary so another caller can change the list
        # before it is frozen, without replacing validation or observation.
        copying.set()
        assert resume.wait(5)
        return tuple(values)

    monkeypatch.setattr(module, "tuple", controlled_copy, raising=False)

    def observe():
        try:
            scheduler.wait_any(selection, timeout)
        except BaseException as error:
            errors.append(error)

    thread = Thread(target=observe, daemon=True)
    thread.start()
    try:
        assert copying.wait(5)
        selection[:] = replacement
    finally:
        resume.set()
        thread.join(5)
    assert not thread.is_alive(), "leaked observer"
    error, = errors
    assert type(error) is ValueError
    assert str(error) == "item_ids must contain 1 to max_history IDs"


@pytest.mark.parametrize("timeout", [
    True, False, -1, -0.1, -(10**1000), float("nan"), float("inf"), -float("inf"),
    "private timeout", b"1", [], {}, Fraction(1), _Int(1), _Float(1), _PrivateValue(),
], ids=["true", "false", "negative-int", "negative-float", "negative-huge-int",
        "nan", "inf", "negative-inf", "text", "bytes", "list", "mapping", "fraction",
        "int-subclass", "float-subclass", "private"])
def test_timeout_validation_precedes_observation_and_queue_access(timeout):
    scheduler = Scheduler(object(), lambda item: None)
    scheduler._condition = _NoObservation()
    with pytest.raises(ValueError, match="timeout must be"):
        scheduler.wait_any(["missing"], timeout)


def test_cancelled_ties_follow_selection_and_all_ids_must_exist(tmp_path):
    with DurableQueue(tmp_path / "queue.db") as queue, _harness(
            queue, lambda item: pytest.fail("observation dispatched work"),
            max_history=2) as (scheduler, _):
        for item_id in ("café", "😀"):
            scheduler.admit(item_id, {"parts": [item_id]})
            assert scheduler.cancel(item_id)
        before = _stored(queue.path)
        for selection, expected in [(["😀", "café"], "😀"), (("café", "😀"), "café")]:
            result = scheduler.wait_any(selection, 0)
            assert (result.id, result.status) == (expected, "cancelled")
            assert result.value is None and result.error is None
            assert result.callback_error is None and result.settlement_error is None
            result.item["payload"]["parts"].append("detached")
            assert scheduler.inspect(expected).item["payload"] == {"parts": [expected]}
        for selection in (["😀", "missing"], ["missing", "😀"]):
            with pytest.raises(KeyError) as raised:
                scheduler.wait_any(selection, 0)
            assert raised.value.args == ("missing",)
        scheduler.forget("café")
        with pytest.raises(KeyError) as raised:
            scheduler.wait_any(["😀", "café"], 0)
        assert raised.value.args == ("café",)
        assert _stored(queue.path) == before


def test_unselected_completion_only_wakes_and_total_budget_does_not_restart(tmp_path, monkeypatch):
    elapsed = [0.0]
    monkeypatch.setattr(module, "time", SimpleNamespace(monotonic=lambda: elapsed[0]))
    entered = {item_id: Event() for item_id in ("first", "other", "second")}
    releases = {item_id: Event() for item_id in entered}
    calls = []

    def callback(item):
        calls.append(item["id"])
        entered[item["id"]].set()
        assert releases[item["id"]].wait(5)
        return item["id"]

    with DurableQueue(tmp_path / "queue.db") as queue, _harness(
            queue, callback, concurrency=2, releases=releases.values()) as (scheduler, observe):
        for item_id in ("first", "other", "second"):
            scheduler.admit(item_id, {})
        scheduler.start()
        assert entered["first"].wait(5) and entered["other"].wait(5)
        selected_before = scheduler.inspect("first")
        thread, entries, results, errors = observe(["first", "second"], 10)
        assert entries.get(timeout=5) == 10
        with scheduler._condition:
            elapsed[0] = 2
            scheduler._condition.notify_all()
        assert entries.get(timeout=5) == 8
        releases["other"].set()
        assert scheduler.wait("other", 5).status == "completed"
        assert entered["second"].wait(5)
        with scheduler._condition:
            while not entries.empty():
                entries.get_nowait()
            assert thread.is_alive() and results == [] and errors == []
            elapsed[0] = 7
            scheduler._condition.notify_all()
        assert entries.get(timeout=5) == 3
        history, stored = scheduler.history(), _stored(queue.path)
        with scheduler._condition:
            elapsed[0] = 11
            scheduler._condition.notify_all()
        thread.join(5)
        assert not thread.is_alive() and results == []
        assert len(errors) == 1 and type(errors[0]) is TimeoutError
        assert scheduler.history() == history
        assert scheduler.inspect("first") == selected_before
        assert _stored(queue.path) == stored
        releases["second"].set()
        assert scheduler.wait_any(["first", "second"], 5).value == "second"
        assert sorted(calls) == ["first", "other", "second"]


def test_large_integer_budget_reaches_final_remainder(tmp_path, monkeypatch):
    elapsed = [0.0]
    monkeypatch.setattr(module, "time", SimpleNamespace(monotonic=lambda: elapsed[0]))
    timeout = int(TIMEOUT_MAX) + 20
    with DurableQueue(tmp_path / "queue.db") as queue, _harness(
            queue, lambda item: pytest.fail("observation dispatched work")) as (scheduler, observe):
        scheduler.admit("selected", {})
        history, stored = scheduler.history(), _stored(queue.path)
        thread, entries, results, errors = observe(["selected"], timeout)
        assert entries.get(timeout=5) == TIMEOUT_MAX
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
        assert scheduler.history() == history and _stored(queue.path) == stored


def test_forgetting_selected_item_across_wake_checks_past_terminal_first(tmp_path):
    with DurableQueue(tmp_path / "queue.db") as queue, _harness(
            queue, lambda item: pytest.fail("observation dispatched work")) as (scheduler, observe):
        for item_id in ("first", "second"):
            scheduler.admit(item_id, {})
        thread, entries, results, errors = observe(["first", "second"])
        assert entries.get(timeout=5) == TIMEOUT_MAX
        with scheduler._condition:
            assert scheduler.cancel("first")
            assert scheduler.cancel("second")
            scheduler.forget("second")
            stored = _stored(queue.path)
        thread.join(5)
        assert not thread.is_alive() and results == []
        assert len(errors) == 1 and type(errors[0]) is KeyError
        assert errors[0].args == ("second",)
        assert _stored(queue.path) == stored


def test_callback_can_observe_terminal_selection_but_cannot_wait_on_own_work(tmp_path):
    checks, receipt = [], object()

    def callback(item):
        if item["id"] != "selected":
            return
        history, stored = scheduler.history(), _stored(queue.path)
        for timeout in (None, 0, 1e100, 10**1000):
            for selection in (["selected"], ["selected", "later"]):
                with pytest.raises(RuntimeError, match="cannot wait"):
                    scheduler.wait_any(selection, timeout)
            assert scheduler.wait_any(["selected", "terminal"], timeout).status == "cancelled"
        with pytest.raises(ValueError, match="timeout must be"):
            scheduler.wait_any(["terminal"], True)
        with pytest.raises(KeyError):
            scheduler.wait_any(["terminal", "missing"], 0)
        assert scheduler.history() == history and _stored(queue.path) == stored
        checks.append("checked")
        return receipt

    with DurableQueue(tmp_path / "queue.db") as queue, _harness(
            queue, callback) as (scheduler, _):
        scheduler.admit("terminal", {})
        assert scheduler.cancel("terminal")
        scheduler.admit("selected", {})
        scheduler.admit("later", {})
        stored = _stored(queue.path)
        with pytest.raises(TimeoutError):
            scheduler.wait_any(["selected", "later"], 0)
        assert _stored(queue.path) == stored
        scheduler.start()
        assert scheduler.wait_any(["selected"], 5).value is receipt
        assert checks == ["checked"]


def test_reopen_requires_explicit_recovery_and_unknown_observation_never_replays(tmp_path):
    path = tmp_path / "queue.db"
    with DurableQueue(path) as queue:
        queue.enqueue([Record("uncertain", {"parts": ["original"]}, 0, 0)], expected_revision=0)
        claim = queue.claim(expected_revision=queue.snapshot().revision,
                            claimant="prior-host", now=0, lease_seconds=1)
        queue.settle("uncertain", expected_revision=claim.revision,
                     token=claim.items[0]["attempts"][-1]["token"], outcome="unknown",
                     evidence={"effect": ["needs readback"]}, now=0)
    calls = []
    with DurableQueue(path) as reopened, _harness(
            reopened, lambda item: calls.append(item["id"])) as (scheduler, _):
        stored = _stored(path)
        with pytest.raises(KeyError):
            scheduler.wait_any(["uncertain"], 0)
        assert scheduler.history() == () and _stored(path) == stored
        recovered, = scheduler.recover()
        assert (recovered.id, recovered.status) == ("uncertain", "unknown")
        for timeout in (None, 0, 1e100, 10**1000):
            observed = scheduler.wait_any(["uncertain"], timeout)
            assert observed.status == "unknown"
            assert observed.value is None and observed.error is recovered.error
            assert observed.callback_error is None and observed.settlement_error is None
            observed.item["attempts"][0]["evidence"]["effect"].append("detached")
        assert scheduler.inspect("uncertain").item["attempts"][0]["evidence"] == {
            "effect": ["needs readback"]}
        assert _stored(path) == stored and calls == []
        scheduler.start()
        assert scheduler.wait_any(["uncertain"], 0).status == "unknown"
        scheduler.stop()
        assert _stored(path) == stored and calls == []
        # Only deliberate reconciliation can resolve the durable uncertainty.
        scheduler.reconcile("uncertain", outcome="completed", evidence={"receipt": "read back"})
        assert scheduler.wait_any(["uncertain"], 0).status == "completed"
        assert reopened.snapshot().items[0]["attempts"][0]["evidence"] == {
            "effect": ["needs readback"]}
        assert calls == []
