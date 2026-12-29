"""An explicit, bounded scheduler for a caller-owned durable queue.

The scheduler is deliberately a small host component.  It never constructs a
queue, opens a workspace, or starts a thread while the module is imported or a
``Scheduler`` is constructed.  The host calls :meth:`Scheduler.start` when it
wants work to run.  Queue persistence and atomic claims remain owned by the
injected queue adapter; callbacks own their external effects.

The injected adapter must provide ``enqueue``,
``ordered``, ``claim``, ``complete``, ``fail``, and ``mark_unknown`` methods.
``recover`` (or filtered ``snapshot``) provides recovery observations.
Cancellation and reconciliation require their explicit adapter operations.
No retry is inferred from an unknown observation.
"""

from __future__ import annotations

from collections import OrderedDict
from copy import deepcopy
from dataclasses import dataclass, replace
from fractions import Fraction
from math import isfinite
from queue import Full
from threading import Condition, RLock, TIMEOUT_MAX, Thread, current_thread
import time
from typing import Any, Callable, Literal
from uuid import uuid4

from .execution import OutcomeUnknown
from .queue_policy import Item, Policy, order


SchedulerStatus = Literal[
    "accepted", "running", "completed", "failed", "cancelled", "unknown"
]
_TERMINAL = frozenset(("completed", "failed", "cancelled", "unknown"))
_QUEUE_REFUSALS = frozenset(
    ("closed", "conflict", "missing_item", "not_eligible", "invalid_claim",
     "invalid_lease", "invalid_record", "invalid_batch", "duplicate_identity",
     "capacity", "size_limit", "corrupt", "invalid_status", "lease_active",
     "not_reconcilable", "invalid_reconciliation", "invalid_identity",
     "invalid_number", "invalid_limits", "invalid_revision", "stale_revision",
     "empty_batch", "item_budget", "payload_budget", "record_too_large",
     "counter_exhausted", "invalid_batch_size", "invalid_policy", "attempt_budget",
     "clock_regression", "lease_conflict", "lease_expired", "invalid_evidence",
     "invalid_outcome", "invalid_resolution", "reconciliation_required", "busy",
     "item_not_editable")
)
_MISSING = object()
_WITHDRAWAL_FIELDS = ("id", "payload", "sequence", "queued_at")


class DurableQueueAdapter:
    """Bridge the public DurableQueue revision/token API to Scheduler.

    The host owns the open store and its clock. No I/O occurs at construction.
    Revision conflicts are visible; no store mutation is retried automatically.
    Withdrawal uses native cancellation before the first attempt. Legacy
    cancellation claims policy-head work without invoking a callback, then stores
    a failed attempt with explicit cancellation evidence. Reopen projects that
    evidence as cancelled. The two commits have an honest unknown boundary.

    Ordering and claims accept a timestamp or a clock callable as ``now``.
    A callable is sampled after the durable snapshot, so concurrent admission
    cannot make that snapshot newer than its policy time. Claims use the same
    sampled time for policy validation and the revision-checked transaction.
    """

    _CANCELLED = {"scheduler": "cancelled_before_callback"}

    def __init__(self, queue, *, clock=time.time, aging_seconds=30):
        self.queue = queue
        self._clock = clock
        self._aging_seconds = _policy_time(aging_seconds)
        self._lock = RLock()

    @staticmethod
    def _project(item):
        row = deepcopy(item)
        row["status"] = row["state"]
        attempts = row["attempts"]
        row["lease"] = None
        row["evidence"] = None
        if attempts:
            attempt = attempts[-1]
            row["evidence"] = attempt["evidence"]
            reconciliation = attempt["reconciliation"]
            if row["state"] == "queued" and reconciliation is not None:
                row["evidence"] = reconciliation["evidence"]
            if row["state"] == "leased":
                row["lease"] = {"id": attempt["token"], "token": attempt["token"]}
            if row["state"] == "failed" and attempt["evidence"] == DurableQueueAdapter._CANCELLED:
                row["status"] = "cancelled"
        return row

    def snapshot(self, *, status=None):
        rows = tuple(self._project(item) for item in self.queue.snapshot().items)
        return tuple(row for row in rows if status is None or row["status"] == status)

    def inspect(self, item_id):
        return next((row for row in self.snapshot() if row["id"] == item_id), None)

    def _acknowledged(self, item_id):
        try:
            row = self.inspect(item_id)
            if row is None:
                raise SchedulerError("committed item missing from readback")
            return row
        except Exception as error:
            raise SchedulerError("queue acknowledgement readback failed") from error

    def enqueue(self, record):
        from .durable_queue import Record

        if set(record) - {"id", "payload", "priority", "queued_at"}:
            raise ValueError("durable queue records cannot supply store-owned fields")
        with self._lock:
            revision = self.queue.snapshot().revision
            self.queue.enqueue([Record(record["id"], record["payload"],
                                       record["priority"], record["queued_at"])],
                               expected_revision=revision)
            return self._acknowledged(record["id"])

    def _ordered(self, snapshot, now):
        return order((Item(item["id"], item["priority"], item["queued_at"],
                           item["sequence"], item["state"] == "queued")
                      for item in snapshot.items), _policy_time(now),
                     Policy(self._aging_seconds, self.queue.limits.max_items))

    def ordered(self, *, now, aging_seconds=30):
        if _policy_time(aging_seconds) != self._aging_seconds:
            raise SchedulerError("scheduler and durable adapter aging policies differ")
        snapshot = self.queue.snapshot()
        return self._ordered(snapshot, now() if callable(now) else now)

    def claim(self, item_id, *, claimant, lease_seconds, now, lease_id):
        with self._lock:
            snapshot = self.queue.snapshot()
            now = now() if callable(now) else now
            if self._ordered(snapshot, now)[:1] != (item_id,):
                raise _SelectionChanged("selected item is no longer the queue policy head")
            claims = self.queue.claim(expected_revision=snapshot.revision,
                claimant=claimant, lease_seconds=_policy_time(lease_seconds),
                now=_policy_time(now), batch_size=1,
                policy=Policy(self._aging_seconds, self.queue.limits.max_items))
            if len(claims.items) != 1 or claims.items[0]["id"] != item_id:
                raise SchedulerError("queue returned a different claim")
            row = self._project(claims.items[0])
            # Correlate the scheduler request while retaining the store's actual
            # attempt token for settlement; no process-local lease map is needed.
            row["lease"]["id"] = lease_id
            return row

    def _settle(self, item_id, *, lease_id, evidence, outcome):
        with self._lock:
            self.queue.settle(item_id, expected_revision=self.queue.snapshot().revision,
                token=lease_id, outcome=outcome, evidence=evidence,
                now=_policy_time(self._clock()))
            return self._acknowledged(item_id)

    def complete(self, item_id, *, lease_id, evidence):
        return self._settle(item_id, lease_id=lease_id, evidence=evidence, outcome="completed")

    def fail(self, item_id, *, lease_id, evidence):
        return self._settle(item_id, lease_id=lease_id, evidence=evidence, outcome="failed")

    def mark_unknown(self, item_id, *, lease_id, evidence):
        return self._settle(item_id, lease_id=lease_id, evidence=evidence, outcome="unknown")

    def recover(self):
        recovery = self.queue.recovery(now=_policy_time(self._clock()))
        return tuple(self._project(entry["item"]) for entry in recovery.items)

    def withdraw(self, item_id):
        """Withdraw one never-claimed row without selecting the policy head."""
        with self._lock:
            before = self.queue.inspect(item_id)
            revision = self.queue.cancel(item_id, expected_revision=before.revision)
            try:
                after = self.queue.inspect(item_id)
                if (after.revision < revision or after.item != dict(before.item, state="cancelled")
                        or after.item["id"] != item_id or after.item["attempts"] != []):
                    raise SchedulerError("queue did not confirm the withdrawn item")
                return self._project(after.item)
            except Exception as error:
                raise SchedulerError("queue withdrawal readback failed") from error

    def cancel(self, item_id):
        with self._lock:
            row = self.claim(item_id, claimant="plaina-cancellation",
                             lease_seconds=min(60, self.queue.limits.max_lease_seconds),
                             now=self._clock, lease_id=uuid4().hex)
            try:
                return self._settle(item_id, lease_id=row["lease"]["token"],
                                    outcome="failed", evidence=self._CANCELLED)
            except BaseException as error:
                if _definite_refusal(error):
                    raise SchedulerUnknown(item_id, error) from error
                raise

    def reconcile(self, item_id, *, outcome, evidence=None):
        if outcome not in {"queued", "completed", "failed"}:
            raise SchedulerError("durable queue cannot establish this reconciliation outcome")
        with self._lock:
            self.queue.reconcile(item_id, expected_revision=self.queue.snapshot().revision,
                resolution="retry" if outcome == "queued" else outcome,
                evidence=evidence, now=_policy_time(self._clock()))
            return self._acknowledged(item_id)


class SchedulerError(RuntimeError):
    """A scheduler lifecycle or adapter contract failure."""


class _SelectionChanged(SchedulerError):
    """No claim was published because the requested ID is not the policy head."""

    code = "not_eligible"


class SchedulerClosed(SchedulerError):
    """Admission was attempted after scheduler shutdown began."""


class SchedulerCapacityError(Full, SchedulerError):
    """The scheduler's retained observation budget is exhausted."""

    code = "history_limit"

    def __init__(self, message="Retained scheduler history is full"):
        super().__init__(message)


class SchedulerUnknown(SchedulerError):
    """A queue mutation acknowledgement was lost or incomplete."""

    def __init__(self, item_id: str, cause: BaseException):
        self.item_id = item_id
        self.cause = cause
        super().__init__(
            "The queue outcome is unknown; inspect or reconcile the durable item "
            f"{item_id!r} before dispatching it again"
        )


@dataclass(frozen=True)
class Observation:
    """An immutable local observation for one durable item identity."""

    id: str
    status: SchedulerStatus
    item: dict[str, Any] | None = None
    value: Any = None
    error: BaseException | None = None
    # Callback evidence is kept separate from a later queue settlement error.
    # A callback may have produced a value or an ambiguous effect before the
    # acknowledgement boundary was lost.
    callback_error: BaseException | None = None
    settlement_error: BaseException | None = None


# Useful descriptive aliases for callers that prefer an explicit name.
SchedulerObservation = Observation
JobObservation = Observation


def _positive_int(value: object, name: str) -> int:
    if type(value) is not int or value < 1:
        raise ValueError(f"{name} must be a positive integer")
    return value


def _identifier(value: object, name: str) -> str:
    if type(value) is not str or not value:
        raise ValueError(f"{name} must be a nonempty string")
    return value


def _queue_code(error: BaseException) -> str | None:
    code = getattr(error, "code", None)
    return code if isinstance(code, str) else None


def _is_queue_refusal(error: BaseException) -> bool:
    return _queue_code(error) in _QUEUE_REFUSALS


def _definite_refusal(error: BaseException) -> bool:
    # QueueError derives from ValueError, including ambiguous storage failures.
    # Only its documented refusal codes establish that no mutation committed.
    return _is_queue_refusal(error) or (
        _queue_code(error) is None and isinstance(error, (ValueError, TypeError, Full)))


def _unknown_callback(error: BaseException) -> bool:
    # Match JobExecutor's conservative effect boundary.  A callback may raise
    # OutcomeUnknown for a domain-specific lost acknowledgement; transport
    # timeouts, connection failures and abnormal BaseExceptions are ambiguous.
    return isinstance(error, (OutcomeUnknown, TimeoutError, ConnectionError)) or not isinstance(error, Exception)


def _policy_time(value: int | float | Fraction):
    """Keep injected wall clocks exact for the queue policy's rational API."""
    if type(value) is float:
        return Fraction(str(value))
    return value


def _wait_timeout(value: object) -> int | float | None:
    """Validate the public observation timeout without coercing its value."""
    if value is None:
        return None
    if type(value) not in (int, float):
        raise ValueError("timeout must be None or a finite nonnegative number")
    if type(value) is float and not isfinite(value):
        raise ValueError("timeout must be None or a finite nonnegative number")
    if value < 0:
        raise ValueError("timeout must be None or a finite nonnegative number")
    return value


def _wait_remaining(timeout: int | float | None, started: float) -> int | float | None:
    """Return remaining seconds, never exceeding the native wait limit."""
    if timeout is None:
        return None
    elapsed = time.monotonic() - started
    # Compare before subtracting so enormous integers never convert to float.
    # Recompute the final remainder once it fits within a native wait.
    if timeout > elapsed + TIMEOUT_MAX:
        return TIMEOUT_MAX
    return max(0.0, timeout - elapsed)


class Scheduler:
    """Consume a durable queue through a fixed number of trusted callbacks.

    ``queue`` is caller-owned and must already be open.  Construction only
    validates arguments and allocates local state; it does not inspect the
    queue or create a worker thread.  Call :meth:`start` explicitly.

    ``worker`` receives the claimed queue item (including its stable ``id`` and
    ``payload``).  It may perform external effects.  A normal return is a
    completed callback, ordinary ``Exception`` instances are failures, and
    :class:`~plaina.execution.OutcomeUnknown` (or a transport timeout/failure)
    is retained as an unknown outcome and is never retried automatically.
    """

    def __init__(
        self,
        queue: Any,
        worker: Callable[[dict[str, Any]], Any],
        *,
        concurrency: int = 1,
        max_history: int = 1024,
        claimant: str = "plaina-scheduler",
        lease_seconds: int | float = 60,
        aging_seconds: int | float = 30,
        poll_interval: float = 0.05,
        clock: Callable[[], int | float] = time.time,
    ):
        if queue is None:
            raise ValueError("queue is required")
        if not callable(worker):
            raise TypeError("worker must be callable")
        _positive_int(concurrency, "concurrency")
        _positive_int(max_history, "max_history")
        _identifier(claimant, "claimant")
        if type(lease_seconds) not in (int, float) or not isfinite(lease_seconds) or lease_seconds <= 0:
            raise ValueError("lease_seconds must be positive")
        if type(aging_seconds) not in (int, float) or not isfinite(aging_seconds) or aging_seconds <= 0:
            raise ValueError("aging_seconds must be positive")
        if type(poll_interval) not in (int, float) or not isfinite(poll_interval) or poll_interval <= 0:
            raise ValueError("poll_interval must be positive")
        if not callable(clock):
            raise TypeError("clock must be callable")

        self._queue = queue
        self._worker = worker
        self._concurrency = concurrency
        self._max_history = max_history
        self._claimant = claimant
        self._lease_seconds = lease_seconds
        self._aging_seconds = aging_seconds
        self._poll_interval = poll_interval
        self._clock = clock
        self._session = uuid4().hex
        self._condition = Condition()
        self._records: OrderedDict[str, Observation] = OrderedDict()
        self._retention_tokens: dict[str, object] = {}
        self._admitting: set[str] = set()
        self._uncertain_admissions: set[str] = set()
        self._uncertain_withdrawals: set[str] = set()
        self._retry_authorizations: dict[str, Any] = {}
        self._active: set[str] = set()
        self._threads: list[Thread] = []
        self._sequence = 0
        self._admission_generation = 0
        self._started = False
        self._stopping = False
        self._drain = False
        self._cancel_pending = False
        self._drain_scope: set[str] | None = None
        self._error: BaseException | None = None
        self._joined = False

    def __enter__(self):
        self.start()
        return self

    def __exit__(self, *exc_info):
        self.stop()

    @property
    def started(self) -> bool:
        with self._condition:
            return self._started and not self._joined

    @property
    def stopping(self) -> bool:
        with self._condition:
            return self._stopping

    @property
    def error(self) -> BaseException | None:
        """Return a claim-loop or shutdown failure requiring host attention."""
        with self._condition:
            return self._error

    def admit(
        self,
        record: dict[str, Any] | str,
        payload: Any = _MISSING,
        *,
        priority: int = 0,
        queued_at: int | float | None = None,
        sequence: int | None = None,
    ) -> str:
        """Durably admit one item without starting the scheduler.

        A complete durable queue record can be supplied.  For small callers,
        ``admit("id", payload)`` creates a zero-priority record with a local
        insertion sequence.  Queue validation and queue capacity refusals are
        propagated unchanged.  A non-terminal queue acknowledgement failure is
        retained as ``unknown`` and raised as :class:`SchedulerUnknown`.
        """
        if isinstance(record, str):
            if payload is _MISSING:
                raise TypeError("payload is required when admitting an ID")
            if isinstance(self._queue, DurableQueueAdapter) and sequence is not None:
                raise ValueError("the durable queue owns insertion sequence")
            with self._condition:
                self._ensure_admission_locked()
                if sequence is None:
                    sequence = self._sequence
                    self._sequence += 1
            item = {
                "id": _identifier(record, "id"),
                "priority": priority,
                "queued_at": _policy_time(self._clock()) if queued_at is None else _policy_time(queued_at),
                "sequence": sequence,
                "payload": payload,
            }
            if isinstance(self._queue, DurableQueueAdapter):
                del item["sequence"]
        else:
            if payload is not _MISSING:
                raise TypeError("payload cannot accompany a complete queue record")
            if type(record) is not dict:
                raise TypeError("record must be a queue record or ID string")
            item = deepcopy(record)
            _identifier(item.get("id"), "record.id")

        item = deepcopy(item)
        item_id = item["id"]
        reserved_id = item_id
        with self._condition:
            self._ensure_admission_locked()
            if item_id in self._records or item_id in self._admitting:
                raise SchedulerError(f"scheduler already retains item {item_id!r}")
            if len(self._records) + len(self._admitting) >= self._max_history:
                raise SchedulerCapacityError()
            self._admitting.add(item_id)
        try:
            admitted = self._queue.enqueue(item)
        except BaseException as error:
            if _definite_refusal(error):
                with self._condition:
                    self._admitting.discard(reserved_id)
                    self._condition.notify_all()
                raise
            with self._condition:
                self._admitting.discard(reserved_id)
                self._record_locked(Observation(item_id, "unknown", item=item, error=error))
                self._uncertain_admissions.add(item_id)
                if self._stopping and self._drain and self._drain_scope is not None:
                    self._drain_scope.add(item_id)
                self._admission_generation += 1
                self._condition.notify_all()
            raise SchedulerUnknown(item_id, error) from error

        if (not isinstance(admitted, dict) or admitted.get("id") != item_id
                or admitted.get("status") != "queued"):
            error = SchedulerError("queue admission acknowledgement is incomplete")
            with self._condition:
                self._admitting.discard(reserved_id)
                self._record_locked(Observation(item_id, "unknown", item=item, error=error))
                self._uncertain_admissions.add(item_id)
                if self._stopping and self._drain and self._drain_scope is not None:
                    self._drain_scope.add(item_id)
                self._admission_generation += 1
                self._condition.notify_all()
            raise SchedulerUnknown(item_id, error)
        item = deepcopy(admitted)
        cancel_after_admission = False
        with self._condition:
            if self._cancel_pending:
                cancel_after_admission = True
                self._record_locked(Observation(item_id, "accepted", item=item))
            else:
                if self._stopping and self._drain and self._drain_scope is not None:
                    self._drain_scope.add(item_id)
                self._record_locked(Observation(item_id, "accepted", item=item))
            self._admission_generation += 1
            self._condition.notify_all()
        try:
            if cancel_after_admission:
                self.cancel(item_id)
        except BaseException as error:
            with self._condition:
                # stop() may already be joining this admission. Publish the
                # incomplete cancellation before releasing its reservation so
                # the joining host also observes the admission caller's failure.
                self._error = error
            raise
        finally:
            with self._condition:
                self._admitting.discard(reserved_id)
                self._condition.notify_all()
        return item_id

    # Queue-like naming is convenient for hosts and mirrors JobExecutor.submit.
    submit = admit
    enqueue = admit

    def inspect(self, item_id: str) -> Observation:
        _identifier(item_id, "item_id")
        with self._condition:
            try:
                return self._detached(self._records[item_id])
            except KeyError:
                raise KeyError(item_id) from None

    def wait(self, item_id: str, timeout: int | float | None = None) -> Observation:
        """Observe one local item until it is terminal or the budget expires.

        ``timeout`` is ``None`` or a built-in finite nonnegative ``int`` or
        ``float`` in seconds. A finite budget is total across wakes; each
        native condition wait is capped at the platform-safe timeout limit.
        """
        timeout = _wait_timeout(timeout)
        _identifier(item_id, "item_id")
        started = time.monotonic()
        with self._condition:
            if item_id not in self._records:
                raise KeyError(item_id)
            if self._records[item_id].status in _TERMINAL:
                return self._detached(self._records[item_id])
            if current_thread() in self._threads:
                raise RuntimeError("A callback cannot wait for its own scheduler")
            while True:
                if item_id not in self._records:
                    raise KeyError(item_id)
                if self._records[item_id].status in _TERMINAL:
                    return self._detached(self._records[item_id])
                remaining = _wait_remaining(timeout, started)
                if remaining == 0:
                    raise TimeoutError("Scheduler item is not terminal")
                self._wait_for_change_locked((item_id,), remaining)

    def wait_any(
        self, item_ids: list[str] | tuple[str, ...],
        timeout: int | float | None = None,
    ) -> Observation:
        """Observe the first terminal item in a frozen local selection.

        Selection order breaks ties. Every selected ID must remain retained,
        even when another is terminal. Timeout semantics match :meth:`wait`;
        this method neither reads the queue nor advances work.
        """
        return self._wait_selected(item_ids, timeout, require_all=False)[0]

    def wait_all(
        self, item_ids: list[str] | tuple[str, ...],
        timeout: int | float | None = None,
    ) -> tuple[Observation, ...]:
        """Observe all selected local items together, in caller order.

        Selection and timeout rules match :meth:`wait_any`. A single budget
        covers the batch; timeout never returns partial results. Unknown is
        locally terminal, not confirmation of an external outcome.
        """
        return self._wait_selected(item_ids, timeout, require_all=True)

    def _wait_selected(
        self, item_ids: list[str] | tuple[str, ...], timeout: int | float | None,
        *, require_all: bool,
    ) -> tuple[Observation, ...]:
        timeout = _wait_timeout(timeout)
        if type(item_ids) not in (list, tuple):
            raise ValueError("item_ids must be a nonempty built-in list or tuple")
        selected = tuple(item_ids)
        if not 1 <= len(selected) <= self._max_history:
            raise ValueError("item_ids must contain 1 to max_history IDs")
        seen = set()
        for item_id in selected:
            _identifier(item_id, "item_ids member")
            try:
                item_id.encode("utf-8", errors="strict")
            except UnicodeEncodeError:
                raise ValueError("item_ids must contain strict-Unicode strings") from None
            if item_id in seen:
                raise ValueError("item_ids must contain unique IDs")
            seen.add(item_id)

        started = time.monotonic()
        with self._condition:
            while True:
                # Resolve the entire selection before considering a terminal
                # result so missing/forgotten IDs cannot be hidden by a tie.
                observations = tuple(self._records[item_id] for item_id in selected)
                if require_all:
                    if all(item.status in _TERMINAL for item in observations):
                        return tuple(self._detached(item) for item in observations)
                else:
                    for observation in observations:
                        if observation.status in _TERMINAL:
                            return (self._detached(observation),)
                if current_thread() in self._threads:
                    raise RuntimeError("A callback cannot wait for its own scheduler")
                remaining = _wait_remaining(timeout, started)
                if remaining == 0:
                    if require_all:
                        raise TimeoutError("Not all selected scheduler items are terminal")
                    raise TimeoutError("No selected scheduler item is terminal")
                self._wait_for_change_locked(selected, remaining)

    def _wait_for_change_locked(
        self, selected: tuple[str, ...], remaining: int | float | None,
    ) -> None:
        """Detect a forget even if durable readback restores the ID before wakeup."""
        tokens = {item_id: self._retention_tokens.setdefault(item_id, object())
                  for item_id in selected}
        self._condition.wait(TIMEOUT_MAX if remaining is None else min(remaining, TIMEOUT_MAX))
        for item_id, token in tokens.items():
            if self._retention_tokens.get(item_id) is not token:
                raise KeyError(item_id)

    def history(self) -> tuple[Observation, ...]:
        """Return detached immutable observations in admission/observation order."""
        with self._condition:
            return tuple(self._detached(observation)
                         for observation in self._records.values())

    observations = history
    jobs = history

    def cancel(self, item_id: str) -> bool:
        """Durably cancel one unclaimed item, or expose an adapter refusal.

        Cancellation requires the adapter's ``cancel(id)`` operation. A local
        observation alone cannot prevent another host from claiming the item.
        """
        return self._cancel(item_id, withdraw=False)

    def withdraw(self, item_id: str) -> bool:
        """Withdraw accepted work before its first claim, regardless of priority."""
        return self._cancel(item_id, withdraw=True)

    def _cancel(self, item_id: str, *, withdraw: bool) -> bool:
        _identifier(item_id, "item_id")
        with self._condition:
            result = self._records[item_id]
            if result.status != "accepted":
                return False
            if withdraw:
                self._ensure_admission_locked()
                if item_id in self._admitting:
                    raise SchedulerError("Cannot withdraw admitting work")
            cancel = getattr(self._queue, "withdraw" if withdraw else "cancel", None)
            if not callable(cancel):
                if withdraw:
                    raise SchedulerError("queue adapter does not support durable withdrawal")
                raise SchedulerError("queue adapter does not support durable cancellation")
            if withdraw:
                self._admission_generation += 1
            try:
                row = cancel(item_id)
                if (not isinstance(row, dict) or row.get("id") != item_id
                        or row.get("status") != "cancelled"):
                    raise SchedulerError("queue cancellation acknowledgement is incomplete")
                if withdraw:
                    self._confirm_withdrawal(result, row)
            except BaseException as error:
                if _definite_refusal(error):
                    raise
                if withdraw:
                    self._uncertain_withdrawals.add(item_id)
                self._records[item_id] = replace(result, status="unknown", error=error)
                self._condition.notify_all()
                raise SchedulerUnknown(item_id, error) from error
            self._records[item_id] = Observation(item_id, "cancelled", item=deepcopy(row))
            self._condition.notify_all()
        return True

    @staticmethod
    def _confirm_withdrawal(prior: Observation, row: dict) -> None:
        original = prior.item
        if (not isinstance(original, dict)
                or any(key not in original or key not in row or row[key] != original[key]
                       for key in _WITHDRAWAL_FIELDS)
                or row.get("state") != "cancelled" or row.get("attempts") != []):
            raise SchedulerError("readback does not confirm the original unclaimed withdrawal")

    def forget(self, item_id: str) -> Observation:
        """Release one retained terminal observation for bounded operation."""
        _identifier(item_id, "item_id")
        with self._condition:
            result = self._records[item_id]
            if result.status not in _TERMINAL:
                raise ValueError("Only terminal observations can be forgotten")
            if result.status == "unknown":
                raise ValueError("Unknown observations require reconciliation before forgetting")
            del self._records[item_id]
            self._retention_tokens.pop(item_id, None)
            self._uncertain_admissions.discard(item_id)
            self._retry_authorizations.pop(item_id, None)
            self._condition.notify_all()
            return self._detached(result)

    def start(self) -> None:
        """Explicitly recover observations and start worker threads."""
        startup_error = None
        with self._condition:
            if self._stopping or self._joined:
                raise SchedulerClosed("scheduler has stopped")
            if self._started:
                return
            try:
                # Publish every thread before allowing callbacks or stop() to
                # acquire the lifecycle lock. Partial startup is joined below.
                self.recover()
                self._started = True
                for index in range(self._concurrency):
                    thread = Thread(target=self._run, name=f"plaina-scheduler-{index}", daemon=False)
                    thread.start()
                    self._threads.append(thread)
            except BaseException as error:
                startup_error = error
                self._stopping = True
                self._drain = False
                self._condition.notify_all()
        if startup_error is not None:
            self._join()
            raise startup_error

    def stop(self, *, wait: bool = True, cancel_pending: bool = False) -> None:
        """Stop claiming, optionally cancel pending observations, and join.

        ``cancel_pending=False`` drains a finite snapshot of pending queue work
        before workers exit. ``cancel_pending=True`` fences claims immediately
        and durably cancels unclaimed items through the adapter. Refusals and
        ambiguous cancellation acknowledgements are exposed to the caller.
        Running callbacks always finish and publish their actual result; there
        is no safe way to force-kill trusted Python.
        """
        if type(wait) is not bool or type(cancel_pending) is not bool:
            raise TypeError("wait and cancel_pending must be boolean")
        if wait and current_thread() in self._threads:
            raise RuntimeError("A callback cannot join its own scheduler")
        stop_error = None
        ordered = ()
        with self._condition:
            already_stopping = self._stopping
            # A claim-loop failure halts draining but does not authorize queue
            # cancellation. Preserve that halt and explicit cancellation intent
            # separately across later calls that only join the workers.
            halted = already_stopping and not self._drain
            self._cancel_pending = self._cancel_pending or cancel_pending
            effective_cancel = self._cancel_pending
            self._stopping = True
            self._drain = not (halted or effective_cancel)
            if self._drain_scope is None and (self._drain or effective_cancel):
                # Capture one finite queue scope after fencing admission. Work
                # published by other hosts afterwards belongs to a later run.
                self._drain_scope = set(self._records)
                try:
                    ordered = self._queue.ordered(
                        now=(self._clock if isinstance(self._queue, DurableQueueAdapter)
                             else _policy_time(self._clock())),
                        aging_seconds=_policy_time(self._aging_seconds))
                    for item_id in ordered:
                        if item_id not in self._admitting:
                            self._record_locked(Observation(item_id, "accepted", item={"id": item_id}))
                        self._drain_scope.add(item_id)
                except BaseException as error:
                    stop_error = error
                    self._drain = False
            elif effective_cancel:
                try:
                    ordered = self._queue.ordered(
                        now=(self._clock if isinstance(self._queue, DurableQueueAdapter)
                             else _policy_time(self._clock())),
                        aging_seconds=_policy_time(self._aging_seconds))
                except BaseException as error:
                    stop_error = error
            if effective_cancel:
                # The durable queue claims only the policy head. Preserve that
                # ordering for cancellation as well as callback execution.
                pending = [item_id for item_id in ordered
                           if item_id in self._records
                           and self._records[item_id].status == "accepted"
                           and item_id not in self._admitting] if stop_error is None else []
                for item_id in pending:
                    try:
                        self.cancel(item_id)
                    except BaseException as error:
                        if stop_error is None:
                            stop_error = error
            if stop_error is not None:
                self._error = stop_error
            self._condition.notify_all()

        if wait:
            self._join()
        if stop_error is not None:
            raise stop_error

    shutdown = stop
    close = stop

    def recover(self) -> tuple[Observation, ...]:
        """Observe interrupted/unknown durable work without dispatching it."""
        with self._condition:
            if self._started or self._admitting:
                raise SchedulerError("Recovery requires an idle scheduler before start")
            return self._recover_locked()

    def _recover_locked(self) -> tuple[Observation, ...]:
        sources = []
        recover = getattr(self._queue, "recover", None)
        if callable(recover):
            sources.append(recover())
        else:
            snapshot = getattr(self._queue, "snapshot", None)
            if not callable(snapshot):
                raise SchedulerError("queue adapter must provide recover or snapshot")
            sources.append(snapshot(status="interrupted"))
        snapshot = getattr(self._queue, "snapshot", None)
        if callable(snapshot):
            sources.append(snapshot(status="unknown"))
        # The caller holds the lifecycle lock. Keep all merges private until
        # every source has been consumed, validated and detached successfully.
        staged = self._records.copy()
        changed = False
        for source in sources:
            for row in source:
                if not isinstance(row, dict):
                    raise SchedulerError("queue recovery returned a malformed item")
                item_id = row.get("id")
                if not isinstance(item_id, str) or not item_id:
                    raise SchedulerError("queue recovery returned an item without an ID")
                prior = staged.get(item_id)
                if prior is None:
                    staged[item_id] = Observation(item_id, "unknown", item=deepcopy(row),
                        error=SchedulerError("durable work needs reconciliation"))
                    changed = True
                elif prior.status not in _TERMINAL:
                    staged[item_id] = replace(prior, status="unknown", item=deepcopy(row))
                    changed = True
        # Count retained identities, including observations absent from these
        # sources. Ordered keys deduplicate overlap without moving prior records.
        if len(staged) > self._max_history:
            raise SchedulerCapacityError("Recovered scheduler history exceeds max_history")
        recovered = tuple(self._detached(observation) for observation in staged.values()
                          if observation.status == "unknown")
        if changed:
            self._records = staged
            self._condition.notify_all()
        return recovered

    def reconcile(self, item_id: str, *, outcome: str, evidence: Any = None) -> Observation:
        """Apply an explicit durable reconciliation and update local state."""
        _identifier(item_id, "item_id")
        if outcome not in {"queued", "completed", "failed", "cancelled", "unknown"}:
            raise ValueError("outcome must be queued, completed, failed, cancelled or unknown")
        with self._condition:
            if outcome == "queued":
                self._ensure_admission_locked()
            prior = self._records.get(item_id)
            if item_id in self._active or item_id in self._admitting:
                raise SchedulerError("Cannot reconcile active or admitting work")
            if prior is None and len(self._records) + len(self._admitting) >= self._max_history:
                raise SchedulerCapacityError()

            # A lost settlement acknowledgement can leave the durable queue in
            # a terminal state even though the local observation is unknown.
            # Read that state back before attempting a mutation; this is a
            # checked, no-replay recovery path for adapters that support
            # inspect() or filtered snapshot().
            admission_readback = outcome == "queued" and item_id in self._uncertain_admissions
            retry_readback = outcome == "queued" and item_id in self._retry_authorizations
            if retry_readback and evidence != self._retry_authorizations[item_id]:
                raise SchedulerError("retry readback requires the original authorization evidence")
            if outcome in {"completed", "failed", "cancelled"} or retry_readback or admission_readback:
                terminal = self._read_terminal_locked(item_id, outcome)
                if admission_readback:
                    # Admission uncertainty is not permission to retry a callback.
                    # Confirm every submitted field and that no attempt has ever
                    # been claimed before releasing this distinct local fence.
                    if (terminal is None or prior is None or prior.item is None
                            or terminal.get("attempts") != []
                            or any(key not in terminal or terminal[key] != value
                                   for key, value in prior.item.items())):
                        raise SchedulerError("queued readback does not confirm the original unclaimed admission")
                if retry_readback and terminal is not None:
                    if terminal.get("evidence") != self._retry_authorizations[item_id]:
                        raise SchedulerError("queued readback does not confirm the retry authorization")
                if terminal is not None:
                    if item_id in self._uncertain_withdrawals and outcome == "cancelled":
                        self._confirm_withdrawal(prior, terminal)
                    self._record_locked(
                        Observation(
                            item_id,
                            "accepted" if outcome == "queued" else outcome,
                            item=deepcopy(terminal),
                            value=prior.value if prior else None,
                            error=prior.error if prior else None,
                            callback_error=prior.callback_error if prior else None,
                            settlement_error=prior.settlement_error if prior else None,
                        ),
                        replace_existing=True,
                    )
                    if outcome == "queued":
                        self._admission_generation += 1
                    self._uncertain_admissions.discard(item_id)
                    self._uncertain_withdrawals.discard(item_id)
                    self._retry_authorizations.pop(item_id, None)
                    self._condition.notify_all()
                    return self._detached(self._records[item_id])
                if outcome == "cancelled":
                    raise SchedulerError("durable readback does not confirm cancellation")
            reconcile = getattr(self._queue, "reconcile", None)
            if not callable(reconcile):
                raise SchedulerError("queue adapter does not support reconciliation")
            try:
                if outcome == "queued":
                    self._retry_authorizations[item_id] = deepcopy(evidence)
                row = reconcile(item_id, outcome=outcome, evidence=evidence)
                if (not isinstance(row, dict) or row.get("id") != item_id
                        or row.get("status") != outcome):
                    raise SchedulerError("queue reconciliation acknowledgement is incomplete")
            except BaseException as error:
                if _definite_refusal(error):
                    self._retry_authorizations.pop(item_id, None)
                    raise
                self._record_locked(
                    Observation(
                        item_id,
                        "unknown",
                        item=deepcopy(prior.item) if prior else None,
                        value=prior.value if prior else None,
                        error=prior.error if prior and prior.error is not None else error,
                        callback_error=prior.callback_error if prior else None,
                        settlement_error=error,
                    ),
                    replace_existing=True,
                )
                self._condition.notify_all()
                raise SchedulerUnknown(item_id, error) from error
            self._retry_authorizations.pop(item_id, None)
            self._uncertain_admissions.discard(item_id)
            self._uncertain_withdrawals.discard(item_id)
            status: SchedulerStatus = "accepted" if outcome == "queued" else outcome
            self._record_locked(Observation(item_id, status, item=deepcopy(row),
                                            value=prior.value if outcome != "queued" and prior else None,
                                            error=prior.error if outcome != "queued" and prior else None,
                                            callback_error=prior.callback_error if outcome != "queued" and prior else None,
                                            settlement_error=prior.settlement_error if outcome != "queued" and prior else None),
                                replace_existing=True)
            if status == "accepted":
                self._admission_generation += 1
            self._condition.notify_all()
            return self._detached(self._records[item_id])

    def _read_terminal_locked(self, item_id: str, outcome: str) -> dict[str, Any] | None:
        """Read a terminal result without replaying a queue mutation.

        A terminal reconciliation needs an independent readback boundary. If
        the adapter cannot provide one, or reading it fails, leave the local
        unknown fence intact rather than trying a mutation whose acknowledgement
        may already have been committed.
        """
        inspect = getattr(self._queue, "inspect", None)
        if callable(inspect):
            try:
                row = inspect(item_id)
            except BaseException as error:
                raise SchedulerError("queue terminal readback failed") from error
            if row is None:
                return None
            if not isinstance(row, dict) or row.get("id") != item_id or not isinstance(row.get("status"), str):
                raise SchedulerError("queue terminal readback returned a malformed item")
            if row.get("status") == outcome:
                return row
            return None
        snapshot = getattr(self._queue, "snapshot", None)
        if callable(snapshot):
            try:
                # Adapters may stream a snapshot. Reading it is part of the
                # same failure boundary as requesting it; a partial read must
                # never authorize a reconciliation mutation.
                for row in snapshot(status=outcome):
                    if (not isinstance(row, dict)
                            or not isinstance(row.get("id"), str) or not row["id"]
                            or row.get("status") != outcome):
                        raise SchedulerError("queue terminal snapshot returned a malformed item")
                    if row["id"] == item_id:
                        return row
            except SchedulerError:
                raise
            except BaseException as error:
                raise SchedulerError("queue terminal snapshot failed") from error
            return None
        raise SchedulerError(
            "queue adapter must provide inspect(id) or snapshot(status=...) "
            "for terminal reconciliation"
        )

    def _ensure_admission_locked(self):
        if self._stopping:
            raise SchedulerClosed("scheduler is stopping")

    @staticmethod
    def _detached(observation: Observation) -> Observation:
        return replace(observation, item=deepcopy(observation.item))

    def _record_locked(self, observation: Observation, *, replace_existing: bool = False):
        if observation.id in self._records:
            if replace_existing:
                self._records[observation.id] = observation
            return
        if len(self._records) + len(self._admitting - {observation.id}) >= self._max_history:
            raise SchedulerCapacityError()
        self._records[observation.id] = observation

    def _join(self):
        with self._condition:
            self._condition.wait_for(lambda: not self._admitting)
            threads = tuple(self._threads)
        for thread in threads:
            thread.join()
        with self._condition:
            self._joined = True

    def _run(self):
        while True:
            with self._condition:
                if self._stopping and not self._drain:
                    return
                scan_generation = self._admission_generation
            try:
                item_id = self._next_candidate()
            except BaseException as error:
                with self._condition:
                    self._error = error
                    self._stopping = True
                    self._drain = False
                    self._condition.notify_all()
                return
            if item_id is None:
                with self._condition:
                    # Check under the same lock as the exit decision. An
                    # admission or reconciliation may restore eligible work
                    # even after selection returns.
                    if scan_generation != self._admission_generation:
                        continue
                    if self._stopping and not self._admitting:
                        # Drain exits once no eligible item remains.  Cancel
                        # exits above before querying the queue.
                        return
                with self._condition:
                    self._condition.wait(timeout=self._poll_interval)
                continue
            self._execute(item_id)

    def _next_candidate(self) -> str | None:
        now = (self._clock if isinstance(self._queue, DurableQueueAdapter)
               else _policy_time(self._clock()))
        ordered = self._queue.ordered(
            now=now, aging_seconds=_policy_time(self._aging_seconds))
        if isinstance(self._queue, DurableQueueAdapter):
            # DurableQueue atomically claims the policy head, not an arbitrary
            # requested ID. Another worker may have reserved that head but not
            # published its claim yet. Wait for it instead of fencing the next
            # item after an impossible out-of-order claim.
            ordered = ordered[:1]
        with self._condition:
            if self._stopping and not self._drain:
                return None
            for item_id in ordered:
                if item_id in self._active or item_id in self._admitting:
                    continue
                durable_item = None
                if isinstance(self._queue, DurableQueueAdapter):
                    # ordered() may predate completion and forgetting by another
                    # worker. Only a currently queued item can block a drain or
                    # acquire a new local observation.
                    durable_item = self._queue.inspect(item_id)
                    if durable_item is None or durable_item["status"] != "queued":
                        continue
                if (self._stopping and self._drain and self._drain_scope is not None
                        and item_id not in self._drain_scope):
                    if isinstance(self._queue, DurableQueueAdapter) and any(
                            record.status == "accepted" and pending_id in self._drain_scope
                            for pending_id, record in self._records.items()):
                        raise SchedulerError("durable policy head blocks the captured shutdown scope")
                    continue
                prior = self._records.get(item_id)
                if prior is not None and prior.status in _TERMINAL:
                    if (isinstance(self._queue, DurableQueueAdapter)
                            and prior.status == "unknown" and self._stopping and self._drain):
                        # Selection may predate another local worker's claim.
                        # Only a still-queued policy head is a persistent fence;
                        # active reservations above remain transient waits.
                        head = self._queue.inspect(item_id)
                        if head is not None and head["status"] == "queued":
                            raise SchedulerError(
                                "unresolved durable policy head blocks the captured shutdown scope")
                    continue
                if len(self._records) + len(self._admitting) >= self._max_history and prior is None:
                    continue
                if prior is None:
                    inspect = getattr(self._queue, "inspect", None)
                    item = None
                    if durable_item is not None:
                        item = deepcopy(durable_item)
                    elif callable(inspect):
                        item = deepcopy(inspect(item_id))
                    else:
                        item = {"id": item_id}
                    self._record_locked(Observation(item_id, "accepted", item=item))
                self._active.add(item_id)
                return item_id
        return None

    def _execute(self, item_id: str):
        # Every claim attempt gets a fresh lease identity.  Reconciliation and
        # requeue therefore cannot accidentally accept a delayed settlement
        # from an earlier attempt.
        lease_id = f"{self._session}:{item_id}:{uuid4().hex}"
        with self._condition:
            # Selection is only a reservation. Serialize the actual durable
            # claim with cancellation and stop's fence, then release the lock
            # before invoking any trusted callback.
            prior = self._records.get(item_id)
            if prior is None or prior.status != "accepted" or (self._stopping and not self._drain):
                self._active.discard(item_id)
                return
            try:
                claimed = self._queue.claim(
                    item_id, claimant=self._claimant,
                    lease_seconds=self._lease_seconds,
                    now=(self._clock if isinstance(self._queue, DurableQueueAdapter)
                         else self._clock()),
                    lease_id=lease_id,
                )
                if not isinstance(claimed, dict):
                    raise SchedulerError("queue claim did not return an item")
                if claimed.get("id") != item_id:
                    raise SchedulerError("queue claim returned a different item identity")
                lease = claimed.get("lease")
                if (claimed.get("status") != "leased" or not isinstance(lease, dict)
                        or lease.get("id") != lease_id):
                    raise SchedulerError("queue claim returned no matching lease identity")
                actual_lease_id = lease.get("token", lease["id"])
                self._records[item_id] = Observation(item_id, "running", item=deepcopy(claimed))
            except BaseException as error:
                self._active.discard(item_id)
                if isinstance(self._queue, DurableQueueAdapter) and _definite_refusal(error):
                    # A checked public-store refusal published no lease. Stop
                    # visibly, retaining accepted work rather than inventing an
                    # unknown attempt that can never be reconciled in the store.
                    self._records[item_id] = replace(prior, error=error)
                    self._error = error
                    self._stopping = True
                    self._drain = False
                else:
                    self._records[item_id] = replace(prior, status="unknown", error=error)
                self._condition.notify_all()
                return

        status: SchedulerStatus
        value = None
        callback_error: BaseException | None = None
        settlement_error: BaseException | None = None
        try:
            value = self._worker(deepcopy(claimed))
            status = "completed"
        except BaseException as caught:
            callback_error = caught
            status = "unknown" if _unknown_callback(caught) else "failed"

        try:
            if status == "completed":
                settled = self._queue.complete(item_id, lease_id=actual_lease_id,
                                               evidence={"scheduler": "callback_completed"})
            elif status == "failed":
                settled = self._queue.fail(item_id, lease_id=actual_lease_id,
                                           evidence={"scheduler": "callback_failed"})
            else:
                settled = self._queue.mark_unknown(item_id, lease_id=actual_lease_id,
                                                   evidence={"scheduler": "callback_unknown"})
            expected = status
            if (not isinstance(settled, dict) or settled.get("id") != item_id
                    or settled.get("status") != expected):
                raise SchedulerUnknown(item_id, SchedulerError("queue settlement acknowledgement is incomplete"))
        except BaseException as caught:
            status = "unknown"
            settlement_error = caught
            settled = claimed

        with self._condition:
            self._active.discard(item_id)
            self._records[item_id] = Observation(item_id, status,
                                                 item=deepcopy(settled),
                                                 value=value,
                                                 error=(callback_error if callback_error is not None
                                                        else settlement_error),
                                                 callback_error=callback_error,
                                                 settlement_error=settlement_error)
            self._condition.notify_all()


__all__ = [
    "Scheduler", "SchedulerError", "SchedulerClosed", "SchedulerCapacityError",
    "SchedulerUnknown", "Observation", "SchedulerObservation", "JobObservation",
    "DurableQueueAdapter",
]

# The long name mirrors the product requirement while ``Scheduler`` remains
# the concise public constructor used in examples.
WorkspaceScheduler = Scheduler
__all__.append("WorkspaceScheduler")
