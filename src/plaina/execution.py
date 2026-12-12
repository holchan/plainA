"""Explicit, in-memory bounded execution of caller-owned callbacks.

This executor does not own a Runtime or Workspace. Callers retain responsibility
for resource ownership, captured inputs and publication of callback results.
"""

from collections import deque
from dataclasses import dataclass, replace
from math import isfinite
from queue import Full
from threading import TIMEOUT_MAX, Condition, Thread, current_thread
from time import monotonic
from typing import Any, Callable, Literal
from uuid import uuid4


JobStatus = Literal["queued", "running", "completed", "failed", "unknown", "cancelled"]
_TERMINAL = frozenset(("completed", "failed", "unknown", "cancelled"))


class ExecutorClosed(RuntimeError):
    """Submission was refused because shutdown has begun."""


class OutcomeUnknown(Exception):
    """A callback cannot determine whether its attempted effect occurred."""


@dataclass(frozen=True)
class JobResult:
    """A state snapshot; value and error remain caller-owned Python objects."""

    id: str
    status: JobStatus
    value: Any = None
    error: BaseException | None = None


class JobExecutor:
    """Run callbacks once with bounded threads, pending jobs and retained records.

    submit() is nonblocking and raises queue.Full without accepting work when
    either queue_limit or max_jobs is reached. Terminal records occupy max_jobs
    until forget() explicitly releases them. No history is silently evicted.
    """

    def __init__(self, *, concurrency: int = 1, queue_limit: int = 64,
                 max_jobs: int = 1024):
        for name, value in (("concurrency", concurrency), ("queue_limit", queue_limit),
                            ("max_jobs", max_jobs)):
            if type(value) is not int or value < 1:
                raise ValueError(f"{name} must be a positive integer")
        self._queue_limit = queue_limit
        self._max_jobs = max_jobs
        self._condition = Condition()
        self._pending = deque()
        self._jobs: dict[str, JobResult] = {}
        self._closed = False
        self._threads: list[Thread] = []
        try:
            for index in range(concurrency):
                thread = Thread(target=self._work, name=f"plaina-job-{index}", daemon=False)
                thread.start()
                self._threads.append(thread)
        except BaseException:
            self.shutdown()
            raise

    def __enter__(self):
        return self

    def __exit__(self, *exception):
        self.shutdown()

    def submit(self, callback: Callable, /, *args, **kwargs) -> str:
        """Explicitly accept one invocation, or refuse it without running code.

        Arguments are passed by reference, as in ordinary Python calls. Capture
        or copy mutable inputs before submission when later edits must not apply.
        """
        if not callable(callback):
            raise TypeError("callback must be callable")
        with self._condition:
            if self._closed:
                raise ExecutorClosed("Executor is shutting down")
            if len(self._pending) >= self._queue_limit:
                raise Full("Pending job limit reached")
            if len(self._jobs) >= self._max_jobs:
                raise Full("Retained job limit reached; forget a terminal job")
            job_id = uuid4().hex
            self._jobs[job_id] = JobResult(job_id, "queued")
            self._pending.append((job_id, callback, args, kwargs))
            self._condition.notify_all()
            return job_id

    def inspect(self, job_id: str) -> JobResult:
        """Read the current state without waiting; unknown IDs raise KeyError."""
        with self._condition:
            return self._jobs[job_id]

    def jobs(self) -> tuple[JobResult, ...]:
        """Read retained job snapshots in submission order."""
        with self._condition:
            return tuple(self._jobs.values())

    def wait(self, job_id: str, timeout: int | float | None = None) -> JobResult:
        """Return a terminal snapshot, or raise TimeoutError without cancellation.

        A worker cannot wait for unfinished work in its own executor: bounded
        pools cannot guarantee capacity for recursively submitted work.
        """
        return self._wait((job_id,), timeout, "Job is not terminal")

    def wait_any(self, job_ids: list[str] | tuple[str, ...],
                 timeout: int | float | None = None) -> JobResult:
        """Observe one retained terminal result in caller selection order.

        Freeze a nonempty, unique list/tuple of IDs, bounded by max_jobs. Check
        every ID before choosing a result, including after each wake. Forgetting
        any selected record raises KeyError; observation never removes records.
        A timeout only bounds observation and does not cancel or retry work.
        """
        if type(job_ids) not in (list, tuple):
            raise ValueError("job_ids must be a nonempty list or tuple")
        selected = tuple(job_ids)
        if not 1 <= len(selected) <= self._max_jobs:
            raise ValueError("job_ids must contain between 1 and max_jobs IDs")
        if any(not isinstance(job_id, str) or not job_id for job_id in selected):
            raise ValueError("job_ids must contain nonempty string IDs")
        if len(set(selected)) != len(selected):
            raise ValueError("job_ids must be unique")
        return self._wait(selected, timeout, "No selected job is terminal")

    def wait_all(self, job_ids: list[str] | tuple[str, ...],
                 timeout: int | float | None = None) -> tuple[JobResult, ...]:
        """Observe every selected job as one ordered terminal batch.

        The selection is frozen on entry and every selected record is checked
        before returning, even when an earlier record is already terminal.
        Observation does not consume, cancel, retry or forget any record.
        """
        if type(job_ids) not in (list, tuple):
            raise ValueError("job_ids must be a nonempty list or tuple")
        selected = tuple(job_ids)
        if not 1 <= len(selected) <= self._max_jobs:
            raise ValueError("job_ids must contain between 1 and max_jobs IDs")
        if any(not isinstance(job_id, str) or not job_id for job_id in selected):
            raise ValueError("job_ids must contain nonempty string IDs")
        if len(set(selected)) != len(selected):
            raise ValueError("job_ids must be unique")
        return self._wait_all(selected, timeout)

    def _wait(self, selected: tuple[str, ...], timeout: int | float | None,
              timeout_message: str) -> JobResult:
        """Observe retained records under one validated monotonic budget."""
        if timeout is not None and (
                type(timeout) not in (int, float) or timeout < 0 or
                (type(timeout) is float and not isfinite(timeout))):
            raise ValueError("timeout must be None or a finite nonnegative number")
        started = monotonic()
        with self._condition:
            while True:
                # Validate the entire selection, even when an earlier ID is ready.
                results = tuple(self._jobs[job_id] for job_id in selected)
                for result in results:
                    if result.status in _TERMINAL:
                        return result
                if current_thread() in self._threads:
                    raise RuntimeError("A callback cannot wait for its own executor")
                remaining = None
                if timeout is not None:
                    elapsed = monotonic() - started
                    if elapsed >= timeout:
                        raise TimeoutError(timeout_message)
                    # Respect the platform wait limit, even for very large ints.
                    remaining = (TIMEOUT_MAX if timeout > elapsed + TIMEOUT_MAX
                                 else timeout - elapsed)
                self._condition.wait(remaining)

    def _wait_all(self, selected: tuple[str, ...],
                  timeout: int | float | None) -> tuple[JobResult, ...]:
        """Observe all retained records under one validated monotonic budget."""
        if timeout is not None and (
                type(timeout) not in (int, float) or timeout < 0 or
                (type(timeout) is float and not isfinite(timeout))):
            raise ValueError("timeout must be None or a finite nonnegative number")
        started = monotonic()
        with self._condition:
            while True:
                # Resolve every ID before testing terminal state. A forgotten
                # selected record must remain visible even when others settled.
                results = tuple(self._jobs[job_id] for job_id in selected)
                if all(result.status in _TERMINAL for result in results):
                    return tuple(results)
                if current_thread() in self._threads:
                    raise RuntimeError("A callback cannot wait for its own executor")
                remaining = None
                if timeout is not None:
                    elapsed = monotonic() - started
                    if elapsed >= timeout:
                        raise TimeoutError("Not all selected jobs are terminal")
                    # Respect the platform wait limit, even for very large ints.
                    remaining = (TIMEOUT_MAX if timeout > elapsed + TIMEOUT_MAX
                                 else timeout - elapsed)
                self._condition.wait(remaining)

    def cancel(self, job_id: str) -> bool:
        """Cancel only an unclaimed job; running effects are never interrupted."""
        removed = None
        with self._condition:
            result = self._jobs[job_id]
            if result.status != "queued":
                return False
            for item in self._pending:
                if item[0] == job_id:
                    removed = item
                    break
            self._pending.remove(removed)
            self._jobs[job_id] = replace(result, status="cancelled")
            self._condition.notify_all()
        # Release callback/argument references outside the queue lock.
        return True

    def forget(self, job_id: str) -> JobResult:
        """Explicitly remove a terminal record; active records cannot be removed."""
        with self._condition:
            result = self._jobs[job_id]
            if result.status not in _TERMINAL:
                raise ValueError("Only terminal jobs can be forgotten")
            del self._jobs[job_id]
            self._condition.notify_all()
            return result

    def shutdown(self, *, wait: bool = True, cancel_pending: bool = False,
                 timeout: int | float | None = None) -> None:
        """Stop admission and drain (or cancel) pending work; optionally join workers.

        Running callbacks always settle normally. Repeated calls are safe; a
        later wait=True joins after an earlier wait=False or TimeoutError. A
        finite timeout bounds all joins together, without changing job outcomes.
        There is no force kill.
        """
        if timeout is not None and (
                type(timeout) not in (int, float) or timeout < 0 or
                (type(timeout) is float and not isfinite(timeout))):
            raise ValueError("timeout must be None or a finite nonnegative number")
        if not wait and timeout is not None:
            raise ValueError("timeout requires wait=True")
        if wait and current_thread() in self._threads:
            raise RuntimeError("A callback cannot join its own executor")
        started = monotonic()
        discarded = deque()
        with self._condition:
            self._closed = True
            if cancel_pending:
                discarded, self._pending = self._pending, discarded
                for job_id, _, _, _ in discarded:
                    self._jobs[job_id] = replace(self._jobs[job_id], status="cancelled")
            self._condition.notify_all()
        discarded.clear()
        if wait:
            for thread in self._threads:
                if timeout is None:
                    thread.join()
                    continue
                while True:
                    elapsed = monotonic() - started
                    # Compare before subtracting to avoid converting huge ints
                    # to floats, and respect the native platform join limit.
                    if elapsed >= timeout:
                        remaining = 0
                    elif timeout > elapsed + TIMEOUT_MAX:
                        remaining = TIMEOUT_MAX
                    else:
                        remaining = timeout - elapsed
                    thread.join(remaining)
                    if not thread.is_alive():
                        break
                    if elapsed >= timeout:
                        raise TimeoutError("Executor workers have not terminated")

    def _work(self):
        while True:
            with self._condition:
                self._condition.wait_for(lambda: self._pending or self._closed)
                if not self._pending:
                    return
                job_id, callback, args, kwargs = self._pending.popleft()
                running = replace(self._jobs[job_id], status="running")
                self._jobs[job_id] = running
            try:
                value = callback(*args, **kwargs)
                result = replace(running, status="completed", value=value)
                del value
            except BaseException as error:
                # Abnormal interruption and common lost-acknowledgement errors
                # are ambiguous. Neither this branch nor failure retries work.
                unknown = isinstance(error, (OutcomeUnknown, TimeoutError, ConnectionError))
                unknown = unknown or not isinstance(error, Exception)
                result = replace(running, status="unknown" if unknown else "failed", error=error)
            with self._condition:
                self._jobs[job_id] = result
                self._condition.notify_all()
            # Idle workers must not keep an otherwise forgotten payload alive.
            del callback, args, kwargs, running, result
