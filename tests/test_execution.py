"""Real-thread queue, effect and foreground ownership behavior."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import FrozenInstanceError
import gc
from queue import Full
from threading import TIMEOUT_MAX, Barrier, Event, Lock, Thread, enumerate as threads, get_ident
import weakref

import pytest

from plaina.api import ApiError
from plaina.execution import ExecutorClosed, JobExecutor, OutcomeUnknown
from plaina.runtime import open_workspace
from plaina.text import join


def test_overlapping_callbacks_respect_concurrency_and_pending_limits(tmp_path):
    rendezvous = Barrier(3)
    release = Event()
    lock = Lock()
    active = maximum = 0
    worker_ids = set()

    def write(index):
        nonlocal active, maximum
        with lock:
            worker_ids.add(get_ident())
            active += 1
            maximum = max(maximum, active)
        try:
            if index < 2:
                rendezvous.wait(5)
                assert release.wait(5)
            (tmp_path / f"{index}.txt").write_text(f"result {index}", encoding="utf-8")
            return index * 10
        finally:
            with lock:
                active -= 1

    with JobExecutor(concurrency=2, queue_limit=3) as executor:
        try:
            running = [executor.submit(write, index) for index in range(2)]
            rendezvous.wait(5)  # Both callbacks must overlap before either can finish.
            snapshots = [executor.inspect(job_id) for job_id in running]
            assert [result.status for result in snapshots] == ["running", "running"]
            pending = [executor.submit(write, index) for index in range(2, 5)]
            assert [executor.inspect(job_id).status for job_id in pending] == ["queued"] * 3
            with pytest.raises(Full, match="Pending"):
                executor.submit(write, 99)
            assert list(tmp_path.iterdir()) == []
        finally:
            release.set()
        results = [executor.wait(job_id, 5) for job_id in running + pending]
        assert [result.value for result in results] == [0, 10, 20, 30, 40]
        assert {result.status for result in results} == {"completed"}
        assert [result.status for result in snapshots] == ["running", "running"]
    assert maximum == 2
    assert active == 0
    assert len(worker_ids) == 2
    assert {path.name: path.read_text(encoding="utf-8") for path in tmp_path.iterdir()} == {
        f"{index}.txt": f"result {index}" for index in range(5)}


def test_cancel_before_claim_frees_queue_capacity_and_preserves_fifo():
    entered, release = Event(), Event()
    effects = []

    def block():
        entered.set()
        assert release.wait(5)

    with JobExecutor(concurrency=1, queue_limit=2) as executor:
        try:
            first = executor.submit(block)
            assert entered.wait(5)
            cancelled = executor.submit(effects.append, "cancelled")
            second = executor.submit(effects.append, "second")
            with pytest.raises(Full):
                executor.submit(effects.append, "refused")
            assert executor.cancel(cancelled) is True
            assert executor.wait(cancelled, 0).status == "cancelled"
            assert executor.cancel(cancelled) is False
            third = executor.submit(effects.append, "third")
        finally:
            release.set()
        for job_id in (first, second, third):
            assert executor.wait(job_id, 5).status == "completed"
        assert [job.id for job in executor.jobs()] == [first, cancelled, second, third]
    assert effects == ["second", "third"]


def test_cancel_racing_worker_claim_has_one_factual_outcome():
    entered, release = Event(), Event()
    race = Barrier(2)
    effects, cancellation = [], []

    def block():
        entered.set()
        assert release.wait(5)

    with JobExecutor(queue_limit=1) as executor:
        try:
            executor.submit(block)
            assert entered.wait(5)
            job_id = executor.submit(effects.append, "effect")

            def cancel():
                race.wait(5)
                cancellation.append(executor.cancel(job_id))

            canceller = Thread(target=cancel)
            canceller.start()
            race.wait(5)
            release.set()
            canceller.join(5)
            assert not canceller.is_alive()
            result = executor.wait(job_id, 5)
        finally:
            release.set()
    assert len(cancellation) == 1
    assert (result.status, effects) == (
        ("cancelled", []) if cancellation[0] else ("completed", ["effect"]))


@pytest.mark.parametrize(("error", "status"), [
    (ValueError("invalid output"), "failed"),
    (OutcomeUnknown("missing acknowledgement"), "unknown"),
    (TimeoutError("response timed out"), "unknown"),
    (ConnectionResetError("connection lost"), "unknown"),
    (KeyboardInterrupt(), "unknown"),
    (SystemExit(3), "unknown"),
])
def test_errors_are_retained_without_retry_and_workers_continue(tmp_path, error, status):
    destination = tmp_path / "effects.txt"

    def attempt():
        with destination.open("a", encoding="utf-8") as stream:
            stream.write("attempt\n")
        raise error

    with JobExecutor() as executor:
        job_id = executor.submit(attempt)
        result = executor.wait(job_id, 5)
        assert result.status == status
        assert result.error is error
        assert result.value is None
        assert executor.wait(job_id, 0) is result
        assert executor.cancel(job_id) is False
        next_id = executor.submit(join, ["worker", "continues"], separator=" ")
        assert next_id != job_id
        assert executor.wait(next_id, 5).value == "worker continues"
        assert executor.inspect(job_id) is result
    assert destination.read_text(encoding="utf-8") == "attempt\n"
    assert executor.inspect(job_id) is result  # Shutdown preserves evidence too.


def test_history_backpressure_never_evicts_failures():
    def fail():
        raise ValueError("retain this failure")

    with JobExecutor(max_jobs=2) as executor:
        failed = executor.submit(fail)
        assert executor.wait(failed, 5).status == "failed"
        completed = executor.submit(lambda: None)
        assert executor.wait(completed, 5).status == "completed"
        with pytest.raises(Full, match="Retained"):
            executor.submit(lambda: pytest.fail("Refused work ran"))
        assert [result.id for result in executor.jobs()] == [failed, completed]
        removed = executor.forget(failed)
        assert isinstance(removed.error, ValueError)
        with pytest.raises(KeyError):
            executor.inspect(failed)
        next_id = executor.submit(lambda: "new capacity")
        assert executor.wait(next_id, 5).value == "new capacity"
        assert executor.inspect(completed).value is None


def test_active_state_survives_wait_timeout_and_rejects_removal_or_cancellation():
    entered, release = Event(), Event()

    def block():
        entered.set()
        assert release.wait(5)
        return "finished"

    with JobExecutor() as executor:
        try:
            job_id = executor.submit(block)
            assert entered.wait(5)
            snapshot = executor.inspect(job_id)
            with pytest.raises(FrozenInstanceError):
                snapshot.status = "completed"
            with pytest.raises(TimeoutError):
                executor.wait(job_id, 0)
            assert executor.inspect(job_id).status == "running"
            assert executor.cancel(job_id) is False
            with pytest.raises(ValueError, match="terminal"):
                executor.forget(job_id)
        finally:
            release.set()
        assert executor.wait(job_id, 5).value == "finished"
        assert snapshot.status == "running"


@pytest.mark.parametrize("timeout", [None, 5, 1e100, 10 ** 1000],
                         ids=["unbounded", "finite", "large-float", "large-int"])
@pytest.mark.parametrize(("error", "status"), [
    (None, "completed"),
    (ValueError("callback failed"), "failed"),
    (OutcomeUnknown("reconcile effect"), "unknown"),
])
def test_wait_observes_original_result_and_one_effect_with_large_budget(
        tmp_path, timeout, error, status):
    entered, release, observing = Event(), Event(), Event()
    destination = tmp_path / "effect.txt"
    payload = object()

    def callback():
        entered.set()
        assert release.wait(5)
        with destination.open("ab") as stream:
            stream.write(b"one effect\n")
        if error is not None:
            raise error
        return payload

    with JobExecutor() as executor, ThreadPoolExecutor(1) as observer:
        try:
            job_id = executor.submit(callback)
            assert entered.wait(5)

            def observe():
                with executor._condition:
                    observing.set()
                    return executor.wait(job_id, timeout)

            future = observer.submit(observe)
            assert observing.wait(5)
            # Reacquiring this lock proves the observer entered its wait (or
            # failed there). The callback cannot settle before the native wait.
            with executor._condition:
                assert executor.inspect(job_id).status == "running"
                assert not destination.exists()
                release.set()
            result = future.result(5)
            assert result is executor.inspect(job_id)
            assert result is executor.wait(job_id, 0)
            assert result is executor.wait(job_id, 0.0)
            assert result.status == status
            assert result.value is (payload if error is None else None)
            assert result.error is error
            assert executor.jobs() == (result,)
            assert destination.read_bytes() == b"one effect\n"
        finally:
            release.set()
    assert destination.read_bytes() == b"one effect\n"


class IntTimeout(int):
    pass


class FloatTimeout(float):
    pass


@pytest.mark.parametrize("timeout", [
    -1, -0.1, True, False, float("nan"), float("inf"), -float("inf"),
    "private-timeout-payload", [], {}, object(), 1j, IntTimeout(1), FloatTimeout(1),
])
@pytest.mark.parametrize("terminal", [False, True], ids=["running", "terminal"])
def test_wait_rejects_invalid_budgets_without_changing_snapshots_or_effects(
        tmp_path, timeout, terminal):
    entered, release = Event(), Event()
    destination = tmp_path / "effect.txt"
    destination.write_bytes(b"before\n")
    payload = object()

    def callback():
        entered.set()
        assert release.wait(5)
        with destination.open("ab") as stream:
            stream.write(b"one effect\n")
        return payload

    with JobExecutor() as executor:
        try:
            ready_id = executor.submit(lambda: payload)
            ready = executor.wait(ready_id, 5)
            running = executor.submit(callback)
            assert entered.wait(5)
            pending = executor.submit(lambda: "pending")
            originals = executor.jobs()
            selected = ready_id if terminal else running
            with pytest.raises(ValueError) as caught:
                executor.wait(selected, timeout)
            assert str(caught.value) == "timeout must be None or a finite nonnegative number"
            assert executor.jobs() == originals
            assert all(a is b for a, b in zip(executor.jobs(), originals, strict=True))
            assert destination.read_bytes() == b"before\n"
            assert executor.wait(ready_id, 0) is ready
            with pytest.raises(TimeoutError, match="Job is not terminal"):
                executor.wait(running, 0)
            assert executor.jobs() == originals
            assert destination.read_bytes() == b"before\n"
        finally:
            release.set()
        result = executor.wait(running, 5)
        assert result is executor.inspect(running)
        assert result.value is payload
        assert result.error is None
        assert executor.wait(pending, 5).value == "pending"
    assert destination.read_bytes() == b"before\none effect\n"


@pytest.mark.parametrize("timeout", [None, 0, 1e100, 10 ** 1000],
                         ids=["unbounded", "poll", "large-float", "large-int"])
def test_wait_valid_budgets_preserve_missing_and_forgotten_id_errors(timeout):
    with JobExecutor() as executor:
        job_id = executor.submit(lambda: "retained")
        result = executor.wait(job_id, 5)
        assert executor.forget(job_id) is result
        for missing in ("missing", job_id):
            with pytest.raises(KeyError) as caught:
                executor.wait(missing, timeout)
            assert caught.value.args == (missing,)
        assert executor.jobs() == ()


@pytest.mark.parametrize("cancel_pending", [False, True])
def test_shutdown_stops_admission_and_joins_after_observing_real_results(cancel_pending):
    entered, release = Event(), Event()
    effects, owned_threads = [], set()

    def block():
        owned_threads.add(get_ident())
        entered.set()
        assert release.wait(5)
        effects.append("running")
        return "settled"

    executor = JobExecutor()
    try:
        running = executor.submit(block)
        assert entered.wait(5)
        pending = executor.submit(effects.append, "pending")
        executor.shutdown(wait=False, cancel_pending=cancel_pending)
        assert executor.inspect(running).status == "running"
        assert executor.inspect(pending).status == ("cancelled" if cancel_pending else "queued")
        with pytest.raises(ExecutorClosed):
            executor.submit(effects.append, "refused")
    finally:
        release.set()
        executor.shutdown()
    executor.shutdown()  # Joining is idempotent and preserves records.
    assert executor.wait(running, 0).value == "settled"
    assert executor.wait(pending, 0).status == ("cancelled" if cancel_pending else "completed")
    assert effects == (["running"] if cancel_pending else ["running", "pending"])
    assert not owned_threads.intersection(thread.ident for thread in threads())


@pytest.mark.parametrize("cancel_pending", [False, True])
def test_shutdown_poll_retains_work_and_later_joins_original_effects(tmp_path, cancel_pending):
    entered, release = Event(), Event()
    destination = tmp_path / "effects.txt"
    payload = object()

    def callback(value):
        if value == "running":
            entered.set()
            assert release.wait(5)
        with destination.open("ab") as stream:
            stream.write((value + "\n").encode())
        return payload

    executor = JobExecutor()
    try:
        running = executor.submit(callback, "running")
        assert entered.wait(5)
        pending = executor.submit(callback, "pending")
        original = executor.inspect(running)
        with pytest.raises(TimeoutError, match="workers have not terminated"):
            executor.shutdown(timeout=0, cancel_pending=cancel_pending)
        with pytest.raises(ExecutorClosed):
            executor.submit(callback, "refused")
        assert original.status == "running"
        assert executor.inspect(running) is original
        assert executor.inspect(pending).status == ("cancelled" if cancel_pending else "queued")
        assert not destination.exists()
        release.set()
        assert executor.shutdown(timeout=5) is None
        results = executor.jobs()
        assert results[0].status == "completed"
        assert results[0].value is payload
        assert results[0].error is None
        assert results[1].status == ("cancelled" if cancel_pending else "completed")
        if not cancel_pending:
            assert results[1].value is payload
        for budget in (0, 0.0, None):
            assert executor.shutdown(timeout=budget) is None
            assert all(a is b for a, b in zip(executor.jobs(), results, strict=True))
        assert destination.read_bytes() == (
            b"running\n" if cancel_pending else b"running\npending\n")
        assert not any(thread.is_alive() for thread in executor._threads)
    finally:
        release.set()
        executor.shutdown(timeout=5)


@pytest.mark.parametrize(("error", "status"), [
    (ValueError("callback failed"), "failed"),
    (OutcomeUnknown("reconcile original effect"), "unknown"),
])
def test_shutdown_finite_timeout_preserves_original_callback_error(error, status):
    entered, release = Event(), Event()
    effects = []

    def callback():
        entered.set()
        assert release.wait(5)
        effects.append("once")
        raise error

    executor = JobExecutor()
    try:
        job = executor.submit(callback)
        assert entered.wait(5)
        original = executor.inspect(job)
        with pytest.raises(TimeoutError, match="workers have not terminated"):
            executor.shutdown(timeout=0.01)
        assert executor.inspect(job) is original
        assert effects == []
        release.set()
        assert executor.shutdown(timeout=5) is None
        result = executor.inspect(job)
        assert result.status == status
        assert result.error is error
        assert executor.shutdown(timeout=0) is None
        assert executor.wait(job, 0) is result
        assert effects == ["once"]
    finally:
        release.set()
        executor.shutdown(timeout=5)


def test_shutdown_validates_before_closing_or_cancelling_even_after_termination():
    class EqualToInt(type):
        def __eq__(cls, other):
            return other is int

    class IntLookalike(int, metaclass=EqualToInt):
        pass

    entered, release = Event(), Event()
    effects = []
    invalid = (-1, -0.1, True, False, float("nan"), float("inf"), -float("inf"),
               "0", [], {}, object(), 1j, IntTimeout(1), FloatTimeout(1), IntLookalike(0))

    def callback():
        entered.set()
        assert release.wait(5)
        effects.append("running")

    executor = JobExecutor()
    try:
        running = executor.submit(callback)
        assert entered.wait(5)
        pending = executor.submit(effects.append, "pending")
        originals = executor.jobs()
        for timeout in invalid:
            with pytest.raises(ValueError, match="timeout"):
                executor.shutdown(timeout=timeout, cancel_pending=True)
            assert all(a is b for a, b in zip(executor.jobs(), originals, strict=True))
        for timeout in (0, 1.0, 10 ** 1000):
            with pytest.raises(ValueError, match="wait=True"):
                executor.shutdown(wait=False, timeout=timeout, cancel_pending=True)
            assert all(a is b for a, b in zip(executor.jobs(), originals, strict=True))
        subsequent = executor.submit(effects.append, "subsequent")
        assert effects == []
        release.set()
        assert executor.shutdown(timeout=5) is None
        assert [executor.inspect(job).status for job in (running, pending, subsequent)] == [
            "completed", "completed", "completed"]
        originals = executor.jobs()
        for timeout in invalid:
            with pytest.raises(ValueError, match="timeout"):
                executor.shutdown(timeout=timeout)
        with pytest.raises(ValueError, match="wait=True"):
            executor.shutdown(wait=False, timeout=0)
        assert all(a is b for a, b in zip(executor.jobs(), originals, strict=True))
        assert effects == ["running", "pending", "subsequent"]
    finally:
        release.set()
        executor.shutdown(timeout=5)


def test_shutdown_uses_one_budget_across_two_real_worker_joins(monkeypatch):
    rendezvous, joining = Barrier(3), Event()
    releases = {}
    effects = []

    def callback():
        identity = get_ident()
        releases[identity] = Event()
        rendezvous.wait(5)
        assert releases[identity].wait(5)
        effects.append(identity)
        return identity

    def clock():
        elapsed = 0 if first.is_alive() else 10
        joining.set()
        return elapsed

    executor = JobExecutor(concurrency=2)
    observer = ThreadPoolExecutor(1)
    try:
        jobs = [executor.submit(callback) for _ in range(2)]
        rendezvous.wait(5)
        first, second = executor._threads
        with monkeypatch.context() as patch:
            patch.setattr("plaina.execution.monotonic", clock)
            future = observer.submit(executor.shutdown, timeout=10)
            assert joining.wait(5)
            releases[first.ident].set()
            # Future.result's TimeoutError has the same type; require the
            # executor's own message so a stalled observer cannot pass.
            with pytest.raises(TimeoutError, match="workers have not terminated"):
                future.result(2)
        assert not first.is_alive()
        assert second.is_alive()
        assert effects == [first.ident]
        assert sorted(executor.inspect(job).status for job in jobs) == ["completed", "running"]
        releases[second.ident].set()
        assert executor.shutdown(timeout=5) is None
        assert sorted(executor.inspect(job).value for job in jobs) == sorted(releases)
        assert sorted(effects) == sorted(releases)
    finally:
        for release in releases.values():
            release.set()
        rendezvous.abort()
        executor.shutdown(timeout=5)
        observer.shutdown()


@pytest.mark.parametrize("timeout", [1e100, 10 ** 1000], ids=["large-float", "large-int"])
def test_shutdown_caps_huge_budgets_at_native_join_limit(monkeypatch, timeout):
    entered, release, joining = Event(), Event(), Event()
    effects = []
    payload = object()
    native_waits = []

    def callback():
        entered.set()
        assert release.wait(5)
        effects.append("once")
        return payload

    executor = JobExecutor()
    observer = ThreadPoolExecutor(1)
    native_join = executor._threads[0].join

    def observe_join(timeout=None):
        native_waits.append(timeout)
        joining.set()
        return native_join(timeout)

    try:
        job = executor.submit(callback)
        assert entered.wait(5)
        with monkeypatch.context() as patch:
            patch.setattr(executor._threads[0], "join", observe_join)
            future = observer.submit(executor.shutdown, timeout=timeout)
            assert joining.wait(5)
            release.set()
            assert future.result(5) is None
        assert native_waits and all(0 < wait <= TIMEOUT_MAX for wait in native_waits)
        assert not any(thread.is_alive() for thread in executor._threads)
        result = executor.inspect(job)
        assert result.status == "completed"
        assert result.value is payload
        assert effects == ["once"]
    finally:
        release.set()
        executor.shutdown(timeout=5)
        observer.shutdown()


def test_shutdown_requires_worker_exit_even_with_a_terminal_record():
    submitted, finalizing, release = Event(), Event(), Event()
    effects = []
    payload = object()

    class Callback:
        def __call__(self):
            assert submitted.wait(5)
            effects.append("once")
            return payload

        def __del__(self):
            # The record is already published, but the real worker still owns
            # callback cleanup. A terminal record alone cannot establish exit.
            finalizing.set()
            release.wait(5)

    executor = JobExecutor()
    try:
        job = executor.submit(Callback())
        submitted.set()
        assert finalizing.wait(5)
        result = executor.inspect(job)
        assert result.status == "completed"
        assert result.value is payload
        with pytest.raises(TimeoutError, match="workers have not terminated"):
            executor.shutdown(timeout=0)
        assert executor.inspect(job) is result
        release.set()
        assert executor.shutdown(timeout=5) is None
        assert effects == ["once"]
    finally:
        submitted.set()
        release.set()
        executor.shutdown(timeout=5)


def test_context_exit_drains_work_even_when_body_raises():
    effects = []
    with pytest.raises(LookupError, match="caller"):
        with JobExecutor() as executor:
            job_id = executor.submit(effects.append, "accepted")
            raise LookupError("caller failed")
    assert effects == ["accepted"]
    assert executor.inspect(job_id).status == "completed"
    with pytest.raises(ExecutorClosed):
        executor.submit(lambda: None)


def test_callback_can_use_queue_apis_without_holding_the_queue_lock():
    entered, proceed = Event(), Event()

    def callback():
        entered.set()
        assert proceed.wait(5)
        # Another thread must acquire the queue lock while this callback waits.
        with ThreadPoolExecutor(max_workers=1) as observer:
            snapshot = observer.submit(executor.inspect, job_id).result(5)
        assert snapshot.status == "running"
        assert executor.wait(completed, None) is terminal_result
        cancelled = executor.submit(lambda: pytest.fail("Cancelled callback ran"))
        assert executor.cancel(cancelled)
        nested = executor.submit(join, ["nested", "work"])
        assert executor.wait(cancelled, 0) is executor.inspect(cancelled)
        assert executor.wait_any([nested, cancelled], 0) is executor.inspect(cancelled)
        with pytest.raises(KeyError):
            executor.wait_any([cancelled, "missing"], 0)
        with pytest.raises(RuntimeError, match="wait"):
            executor.wait_any([job_id, nested], 0)
        with pytest.raises(RuntimeError, match="wait"):
            executor.wait_all([job_id, nested], 0)
        with pytest.raises(RuntimeError, match="wait"):
            executor.wait(nested, 0)
        with pytest.raises(RuntimeError, match="wait"):
            executor.wait(job_id)
        for timeout in (None, 0, 1):
            with pytest.raises(RuntimeError, match="join"):
                executor.shutdown(timeout=timeout)
        executor.shutdown(wait=False)
        return nested

    with JobExecutor() as executor:
        try:
            completed = executor.submit(lambda: "already terminal")
            terminal_result = executor.wait(completed, 5)
            job_id = executor.submit(callback)
            assert entered.wait(5)
            proceed.set()
            result = executor.wait(job_id, 5)
            assert result.status == "completed", result.error
            assert executor.wait(result.value, 5).value == "nestedwork"
        finally:
            proceed.set()


def test_concurrent_submitters_observe_one_atomic_pending_limit():
    entered, release = Event(), Event()
    race = Barrier(9)
    effects = []

    def block():
        entered.set()
        assert release.wait(5)

    with JobExecutor(queue_limit=3) as executor:
        try:
            executor.submit(block)
            assert entered.wait(5)

            def submit(index):
                race.wait(5)
                try:
                    return executor.submit(effects.append, index)
                except Full:
                    return None

            with ThreadPoolExecutor(max_workers=8) as submitters:
                futures = [submitters.submit(submit, index) for index in range(8)]
                race.wait(5)
                accepted = [job_id for future in futures if (job_id := future.result(5))]
            assert len(accepted) == 3
            assert len(executor.jobs()) == 4
            assert effects == []
        finally:
            release.set()
        for job_id in accepted:
            assert executor.wait(job_id, 5).status == "completed"
    assert len(effects) == len(set(effects)) == 3


def test_forgetting_completed_payload_releases_idle_worker_references():
    class Payload:
        pass

    with JobExecutor() as executor:
        collected = Event()
        payload = Payload()
        reference = weakref.ref(payload, lambda _: collected.set())
        job_id = executor.submit(lambda value: value, payload)
        assert executor.wait(job_id, 5).value is payload
        executor.forget(job_id)
        del payload
        gc.collect()
        assert collected.wait(5)  # Release must not require another job or shutdown.
        assert reference() is None


@pytest.mark.parametrize("name", ["concurrency", "queue_limit", "max_jobs"])
@pytest.mark.parametrize("value", [0, -1, True, 1.5, None])
def test_invalid_limits_are_refused(name, value):
    with pytest.raises(ValueError, match=name):
        JobExecutor(**{name: value})


def test_invalid_callbacks_and_missing_ids_have_visible_errors():
    with JobExecutor() as executor:
        with pytest.raises(TypeError, match="callable"):
            executor.submit(None)
        for operation in (executor.inspect, executor.wait, executor.cancel, executor.forget):
            with pytest.raises(KeyError):
                operation("missing")
        assert executor.jobs() == ()


@pytest.mark.parametrize(("error", "status"), [
    (None, "completed"),
    (ValueError("independent failure"), "failed"),
    (OutcomeUnknown("independent unknown effect"), "unknown"),
])
def test_wait_any_observes_later_independent_effect_before_first_finishes(tmp_path, error, status):
    rendezvous = Barrier(3)
    release_first, release_later = Event(), Event()
    payload = object()

    def first_callback():
        rendezvous.wait(5)
        assert release_first.wait(5)
        (tmp_path / "first.txt").write_text("first settled once", encoding="utf-8")

    def later_callback():
        rendezvous.wait(5)
        assert release_later.wait(5)
        with (tmp_path / "later.txt").open("a", encoding="utf-8") as stream:
            stream.write("independent effect\n")
        if error is not None:
            raise error
        return payload

    with JobExecutor(concurrency=2) as executor, ThreadPoolExecutor(3) as observers:
        try:
            first = executor.submit(first_callback)
            later = executor.submit(later_callback)
            rendezvous.wait(5)
            entered = [Event() for _ in range(3)]

            def observe(ready):
                # Holding the real condition across entry lets the host establish
                # that the waiter released it to block before triggering effects.
                with executor._condition:
                    ready.set()
                    return executor.wait_any([first, later], 5)

            futures = [observers.submit(observe, ready) for ready in entered]
            assert all(ready.wait(5) for ready in entered)
            with executor._condition:
                release_later.set()
            result = executor.wait_any([first, later], 5)
            assert result.id == later
            assert result.status == status
            assert result.value is (payload if error is None else None)
            assert result.error is error
            assert all(future.result(5) is result for future in futures)
            assert executor.wait(later, 0) is result
            assert executor.inspect(later) is result
            assert executor.wait_any((later,), 0) is result
            assert executor.inspect(first).status == "running"
            assert not (tmp_path / "first.txt").exists()
            assert (tmp_path / "later.txt").read_text(encoding="utf-8") == "independent effect\n"
        finally:
            release_first.set()
            release_later.set()
    assert (tmp_path / "first.txt").read_text(encoding="utf-8") == "first settled once"
    assert (tmp_path / "later.txt").read_text(encoding="utf-8") == "independent effect\n"


def test_wait_any_terminal_ties_follow_selection_order_and_retain_identity():
    values = [object(), object(), object()]
    with JobExecutor(concurrency=3) as executor:
        ids = [executor.submit(lambda value: value, value) for value in values]
        results = [executor.wait(job_id, 5) for job_id in ids]
        for order in ([2, 0, 1], [1, 2, 0], [0, 1, 2]):
            selection = tuple(ids[index] for index in order)
            assert executor.wait_any(selection, 0) is results[order[0]]
            assert executor.wait_any(list(selection), 0.0) is results[order[0]]
        assert all(result.value is value for result, value in zip(results, values))
        assert all(actual is original for actual, original in zip(executor.jobs(), results))


def test_wait_all_returns_selected_terminal_outcomes_once_in_selection_order(tmp_path):
    entered, release = Event(), Event()
    effects = tmp_path / "effects.bin"

    def append_effect(data):
        with effects.open("ab") as stream:
            stream.write(data)

    def blocker():
        entered.set()
        assert release.wait(5)

    def succeed():
        append_effect(b"success\n")
        return "value"

    def fail():
        append_effect(b"failed\n")
        raise ValueError("expected failure")

    def unknown():
        append_effect(b"unknown\n")
        raise OutcomeUnknown("reconcile")

    with JobExecutor(concurrency=1, queue_limit=8) as executor:
        blocker_id = executor.submit(blocker)
        assert entered.wait(5)
        success_id = executor.submit(succeed)
        failed_id = executor.submit(fail)
        unknown_id = executor.submit(unknown)
        cancelled_id = executor.submit(lambda: append_effect(b"cancelled\n"))
        assert executor.cancel(cancelled_id)
        release.set()
        observed = executor.wait_all(
            [unknown_id, cancelled_id, success_id, failed_id], timeout=5)
        assert tuple(result.id for result in observed) == (
            unknown_id, cancelled_id, success_id, failed_id)
        assert tuple(result.status for result in observed) == (
            "unknown", "cancelled", "completed", "failed")
        assert observed[0].error.args == ("reconcile",)
        assert observed[1].error is None
        assert observed[2].value == "value"
        assert observed[3].error.args == ("expected failure",)
        assert executor.wait(blocker_id, 5).status == "completed"
        assert effects.read_bytes() == b"success\nfailed\nunknown\n"
        assert executor.wait_all(tuple(result.id for result in observed), 0) == observed


def test_wait_all_terminal_ties_follow_selection_order_and_retain_identity():
    values = [object(), object(), object()]
    with JobExecutor(concurrency=3) as executor:
        ids = [executor.submit(lambda value: value, value) for value in values]
        results = [executor.wait(job_id, 5) for job_id in ids]
        selection = (ids[2], ids[0], ids[1])
        observed = executor.wait_all(selection, 0)
        assert observed == (results[2], results[0], results[1])
        assert all(actual is expected for actual, expected in zip(
            executor.wait_all(list(selection), 0.0), observed))
        assert all(result.value is values[index] for index, result in enumerate(results))


def test_wait_all_timeout_recovers_without_repeating_effects(tmp_path):
    rendezvous = Barrier(3)
    release = Event()
    effects = {"first": tmp_path / "first.bin", "second": tmp_path / "second.bin"}

    def callback(name, value):
        rendezvous.wait(5)
        assert release.wait(5)
        with effects[name].open("ab") as stream:
            stream.write(value)
        return value

    with JobExecutor(concurrency=2) as executor:
        first = executor.submit(callback, "first", b"first\n")
        second = executor.submit(callback, "second", b"second\n")
        rendezvous.wait(5)
        with pytest.raises(TimeoutError, match="Not all selected jobs are terminal"):
            executor.wait_all([first, second], 0.01)
        assert all(not path.exists() for path in effects.values())
        release.set()
        observed = executor.wait_all((second, first), 5)
        assert [result.value for result in observed] == [b"second\n", b"first\n"]
        assert effects["first"].read_bytes() == b"first\n"
        assert effects["second"].read_bytes() == b"second\n"


def test_wait_all_forget_race_reports_missing_selected_record():
    entered, release, observing = Event(), Event(), Event()

    def blocker():
        entered.set()
        assert release.wait(5)

    with JobExecutor(concurrency=1) as executor, ThreadPoolExecutor(1) as observer:
        blocker_id = executor.submit(blocker)
        assert entered.wait(5)
        first = executor.submit(lambda: "first")
        second = executor.submit(lambda: "second")

        def observe():
            with executor._condition:
                observing.set()
                return executor.wait_all([first, second], 5)

        future = observer.submit(observe)
        assert observing.wait(5)
        with executor._condition:
            assert executor.cancel(first)
            assert executor.cancel(second)
            forgotten = executor.inspect(second)
            assert executor.forget(second) is forgotten
        with pytest.raises(KeyError) as caught:
            future.result(5)
        assert caught.value.args == (second,)
        assert executor.wait_all([first], 0)[0].status == "cancelled"
        release.set()
        assert executor.wait(blocker_id, 5).status == "completed"


@pytest.mark.parametrize("cancel_pending", [False, True])
def test_wait_all_during_shutdown_observes_drain_or_cancellation(cancel_pending):
    entered, release, observing = Event(), Event(), Event()
    effects = []

    def blocker():
        entered.set()
        assert release.wait(5)
        effects.append("running")

    with JobExecutor(concurrency=1) as executor, ThreadPoolExecutor(1) as observer:
        running = executor.submit(blocker)
        assert entered.wait(5)
        pending = executor.submit(effects.append, "pending")

        def observe():
            with executor._condition:
                observing.set()
                return executor.wait_all([pending], 5)

        future = observer.submit(observe)
        assert observing.wait(5)
        executor.shutdown(wait=False, cancel_pending=cancel_pending)
        if cancel_pending:
            assert future.result(5)[0].status == "cancelled"
        release.set()
        observed = future.result(5)
        assert observed[0].status == ("cancelled" if cancel_pending else "completed")
        assert executor.wait(running, 5).status == "completed"
    assert effects == (["running"] if cancel_pending else ["running", "pending"])


@pytest.mark.parametrize("timeout", [1e100, 10 ** 1000],
                         ids=["large-float", "large-int"])
def test_wait_all_accepts_large_finite_budgets_and_validates_before_ready_result(timeout):
    with JobExecutor(max_jobs=3) as executor:
        first = executor.submit(lambda: "first")
        second = executor.submit(lambda: "second")
        ready = executor.wait_all([first, second], timeout)
        assert [result.value for result in ready] == ["first", "second"]
        with pytest.raises(KeyError) as caught:
            executor.wait_all([first, "forgotten"], timeout)
        assert caught.value.args == ("forgotten",)
        for invalid_timeout in (-1, True, float("inf"), float("nan"), "0"):
            with pytest.raises(ValueError, match="timeout"):
                executor.wait_all([first, second], invalid_timeout)
        with pytest.raises(ValueError, match="job_ids"):
            executor.wait_all([first, first], timeout)


@pytest.mark.parametrize("timeout", [None, 5, 1e100, 10 ** 1000])
def test_wait_any_freezes_selection_and_accepts_large_finite_timeout(timeout):
    entered, release, observing = Event(), Event(), Event()

    def callback():
        entered.set()
        assert release.wait(5)
        return "original result"

    with JobExecutor() as executor, ThreadPoolExecutor(1) as observer:
        try:
            job_id = executor.submit(callback)
            assert entered.wait(5)
            selection = [job_id]

            def observe():
                with executor._condition:
                    observing.set()
                    return executor.wait_any(selection, timeout)

            future = observer.submit(observe)
            assert observing.wait(5)
            with executor._condition:
                selection[:] = ["not the original selection"]
                release.set()
            result = future.result(5)
            assert result.id == job_id
            assert result.value == "original result"
            assert executor.wait_any([job_id], 0) is result
        finally:
            release.set()


@pytest.mark.parametrize("api", ["wait", "wait_any"])
def test_total_timeout_survives_unselected_completion_and_repeated_wakes(api):
    rendezvous = Barrier(3)
    release_selected, release_other, observing, stop = Event(), Event(), Event(), Event()
    wake_count = []
    effects = []

    def callback(release, value):
        rendezvous.wait(5)
        assert release.wait(5)
        effects.append(value)
        return value

    with JobExecutor(concurrency=2) as executor, ThreadPoolExecutor(1) as observer:
        notifier = None
        try:
            selected = executor.submit(callback, release_selected, "selected")
            other = executor.submit(callback, release_other, "unselected")
            rendezvous.wait(5)
            original = executor.inspect(selected)

            def observe():
                with executor._condition:
                    observing.set()
                    if api == "wait":
                        return executor.wait(selected, 0.2)
                    return executor.wait_any([selected], 0.2)

            def notify():
                while not stop.wait(0.01):
                    with executor._condition:
                        wake_count.append(1)
                        executor._condition.notify_all()

            future = observer.submit(observe)
            assert observing.wait(5)
            with executor._condition:
                release_other.set()
            assert executor.wait(other, 5).value == "unselected"
            notifier = Thread(target=notify)
            notifier.start()
            # The notifier keeps waking the condition until observation ends.
            # Restarting a timeout on each wake cannot finish within this bound.
            message = "Job is not terminal" if api == "wait" else "No selected job is terminal"
            with pytest.raises(TimeoutError, match=message):
                future.result(2)
            assert wake_count
            assert executor.inspect(selected) is original
            assert effects == ["unselected"]
            with pytest.raises(TimeoutError):
                executor.wait_any([selected], 0)
            assert executor.inspect(selected) is original
            release_selected.set()
            assert executor.wait_any([selected], 5).value == "selected"
        finally:
            stop.set()
            release_selected.set()
            release_other.set()
            if notifier is not None:
                notifier.join(5)
                assert not notifier.is_alive()
    assert effects == ["unselected", "selected"]


@pytest.mark.parametrize("api", ["wait", "wait_any"])
@pytest.mark.parametrize("forget", [False, True])
def test_cancel_and_forget_before_observer_reacquires_condition(forget, api):
    entered, release, observing = Event(), Event(), Event()
    effects = []

    def callback():
        entered.set()
        assert release.wait(5)
        effects.append("running")

    with JobExecutor() as executor, ThreadPoolExecutor(1) as observer:
        try:
            executor.submit(callback)
            assert entered.wait(5)
            first = executor.submit(effects.append, "first")
            second = executor.submit(effects.append, "second")

            def observe():
                with executor._condition:
                    observing.set()
                    if api == "wait":
                        return executor.wait(second, 5)
                    return executor.wait_any([first, second], 5)

            future = observer.submit(observe)
            assert observing.wait(5)
            with executor._condition:
                assert executor.cancel(second)
                cancelled = executor.inspect(second)
                if forget:
                    assert executor.cancel(first)
                    assert executor.forget(second) is cancelled
            if forget:
                # The earlier selected ID is now terminal too. It must not hide
                # the loss of another selected record before the waiter resumed.
                with pytest.raises(KeyError) as caught:
                    future.result(5)
                assert caught.value.args == (second,)
                assert executor.wait_any([first], 0).status == "cancelled"
            else:
                assert future.result(5) is cancelled
                assert executor.wait_any([first, second], 0) is cancelled
                assert cancelled.status == "cancelled"
            assert effects == []
        finally:
            executor.shutdown(wait=False, cancel_pending=True)
            release.set()
    assert effects == ["running"]


@pytest.mark.parametrize("cancel_pending", [False, True])
def test_wait_any_during_shutdown_observes_drain_or_preclaim_cancellation(cancel_pending):
    entered, release, observing = Event(), Event(), Event()
    effects = []

    def callback():
        entered.set()
        assert release.wait(5)
        effects.append("running")

    with JobExecutor() as executor, ThreadPoolExecutor(1) as observer:
        try:
            running = executor.submit(callback)
            assert entered.wait(5)
            pending = executor.submit(effects.append, "pending")

            def observe():
                with executor._condition:
                    observing.set()
                    return executor.wait_any([pending], 5)

            future = observer.submit(observe)
            assert observing.wait(5)
            with executor._condition:
                executor.shutdown(wait=False, cancel_pending=cancel_pending)
            assert executor.inspect(running).status == "running"
            if cancel_pending:
                result = future.result(5)
                assert result.status == "cancelled"
                assert effects == []
            release.set()
            result = future.result(5)
            assert result.status == ("cancelled" if cancel_pending else "completed")
            assert executor.wait_any([pending], 0) is result
        finally:
            release.set()
    assert effects == (["running"] if cancel_pending else ["running", "pending"])


def test_wait_any_rejects_invalid_selection_and_timeouts_without_changing_records():
    entered, release = Event(), Event()
    effects = []

    def callback():
        entered.set()
        assert release.wait(5)
        effects.append("running")

    def forbidden_selection():
        effects.append("iterated refused selection")
        yield "missing"

    class ListSubclass(list):
        pass

    class TupleSubclass(tuple):
        pass

    with JobExecutor(concurrency=2, max_jobs=2) as executor, JobExecutor() as foreign:
        try:
            forgotten = executor.submit(lambda: None)
            executor.wait(forgotten, 5)
            executor.forget(forgotten)
            running = executor.submit(callback)
            assert entered.wait(5)
            ready = executor.submit(lambda: "retained")
            result = executor.wait(ready, 5)
            foreign_id = foreign.submit(lambda: "foreign")
            foreign.wait(foreign_id, 5)
            originals = executor.jobs()
            invalid = [
                None, ready, {ready}, {ready: True}, iter([ready]), forbidden_selection(),
                ListSubclass([ready]), TupleSubclass([ready]), [], (),
                [ready, ready], [ready, ""], [ready, None], [ready, 3], [ready, []],
                [ready, running, "oversized"],
            ]
            for selection in invalid:
                with pytest.raises(ValueError, match="job_ids"):
                    executor.wait_any(selection, 0)
                assert all(a is b for a, b in zip(executor.jobs(), originals, strict=True))
                assert executor.wait_any([ready], 0) is result
            for missing in ("missing", forgotten, foreign_id):
                for selection in ([ready, missing], [missing, ready]):
                    with pytest.raises(KeyError) as caught:
                        executor.wait_any(selection, 0)
                    assert caught.value.args == (missing,)
                    assert all(a is b for a, b in zip(executor.jobs(), originals, strict=True))
                    assert executor.wait_any([ready], 0) is result
            for timeout in (-1, -0.1, True, False, float("nan"), float("inf"),
                            -float("inf"), "0", [], {}, object(), 1j):
                with pytest.raises(ValueError, match="timeout"):
                    executor.wait_any([ready], timeout)
                assert all(a is b for a, b in zip(executor.jobs(), originals, strict=True))
                assert executor.wait_any([ready], 0) is result
            with pytest.raises(Full, match="Retained"):
                executor.submit(effects.append, "refused")
            assert effects == []
        finally:
            release.set()
    assert effects == ["running"]
    assert executor.wait_any([running], 0).status == "completed"


def test_foreground_workspace_owns_publication_and_outlives_executor(tmp_path):
    rendezvous, release = Barrier(3), Event()
    owner_thread = get_ident()
    callback_threads = set()
    path = tmp_path / "workspace"

    def compute(parts):
        callback_threads.add(get_ident())
        rendezvous.wait(5)
        assert release.wait(5)
        return join(parts)

    with open_workspace(path) as runtime:
        receipt = runtime.invoke({"id": "create", "op": "composition.create",
                                  "args": {"name": "Draft"}})
        assert receipt["error"] is None
        root = receipt["refs"]["composition"]
        with JobExecutor(concurrency=2) as executor:
            try:
                jobs = [executor.submit(compute, parts) for parts in
                        (["Report", " A"], ["Report", " B"])]
                rendezvous.wait(5)
                assert runtime.inspect(root)["body"]["name"] == "Draft"
                with pytest.raises(ApiError) as caught:
                    open_workspace(path)
                assert caught.value.error["code"] == "conflict"
            finally:
                release.set()
            values = [executor.wait(job_id, 5).value for job_id in jobs]
            assert values == ["Report A", "Report B"]
        assert owner_thread not in callback_threads
        assert len(callback_threads) == 2
        snapshot = runtime.inspect(root)
        published = runtime.invoke({"id": "publish", "op": "object.rename", "args": {
            "target": root, "expected_revision": snapshot["body"]["metadata_revision"],
            "name": values[0]}})
        assert published["error"] is None
        assert runtime.inspect(root)["body"]["name"] == "Report A"
    with open_workspace(path) as reopened:
        assert reopened.inspect(root)["body"]["name"] == "Report A"
