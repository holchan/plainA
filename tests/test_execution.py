"""Real-thread queue, effect and foreground ownership behavior."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import FrozenInstanceError
import gc
from queue import Full
from threading import Barrier, Event, Lock, Thread, enumerate as threads, get_ident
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
        cancelled = executor.submit(lambda: pytest.fail("Cancelled callback ran"))
        assert executor.cancel(cancelled)
        nested = executor.submit(join, ["nested", "work"])
        with pytest.raises(RuntimeError, match="wait"):
            executor.wait(nested, 0)
        with pytest.raises(RuntimeError, match="join"):
            executor.shutdown()
        executor.shutdown(wait=False)
        return nested

    with JobExecutor() as executor:
        try:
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
