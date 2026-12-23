# Bounded callback execution

`plaina.execution.JobExecutor` runs explicitly submitted generic Python node
callbacks on a fixed set of local threads. It owns only its queue and in-memory
job records. Construction, inspection and editing do not submit callbacks.
There are no dependencies beyond the standard library.

```python
from plaina.execution import JobExecutor
from plaina.text import join

with JobExecutor(concurrency=2, queue_limit=8, max_jobs=32) as executor:
    first = executor.submit(join, ["alpha", "beta"])
    second = executor.submit(join, ["one", "two"])
    assert executor.wait(first, timeout=5).value == "alphabeta"
    assert executor.wait(second, timeout=5).value == "onetwo"
    assert executor.inspect(first).status == "completed"
    executor.forget(first)
```

## Admission and observation

All three constructor limits are positive integers (booleans are refused).
`concurrency=1` bounds simultaneously claimed callbacks, `queue_limit=64` bounds
accepted but unclaimed callbacks, and `max_jobs=1024` bounds all retained records,
including queued, running and terminal jobs. Limits apply per executor, not
across multiple executors or processes. Even an idle worker must claim a job
before it leaves the waiting queue. Pending claims are FIFO; simultaneous
workers may enter or finish callback code in a different order.

| API | Result |
| --- | --- |
| `submit(callback, *args, **kwargs)` | Accept one invocation and return its opaque string ID. Nonblocking; raises `queue.Full` when either capacity limit is reached, or `ExecutorClosed` after shutdown starts. Refused submissions never invoke the callback. Noncallables raise `TypeError`. |
| `inspect(id)` | Immutable `JobResult` state snapshot with `id`, `status`, `value` and `error`. |
| `jobs()` | Tuple of retained snapshots in submission order. |
| `wait(id, timeout=None)` | Terminal snapshot. An elapsed wait raises `TimeoutError` and leaves the job untouched; it does not establish an unknown effect or cancel work. |
| `wait_any(job_ids, timeout=None)` | One retained terminal snapshot from the selected IDs, in caller selection order when several are terminal. Validates the whole selection before returning; neither consumes nor forgets results. |
| `wait_all(job_ids, timeout=None)` | One tuple of retained terminal snapshots for every selected ID, in caller selection order. Validates the whole selection before returning; neither consumes nor forgets results. |
| `cancel(id)` | `True` only if cancellation wins the atomic race with worker claim. Removes queued work and immediately frees a queue slot. Returns `False` for running or terminal jobs. |
| `forget(id)` | Remove and return a terminal record, freeing a retained-record slot. Active jobs raise `ValueError`. No records are automatically evicted. |
| `shutdown(wait=True, cancel_pending=False, timeout=None)` | Reject new submissions, drain accepted work and join all workers. With `cancel_pending=True`, cancel unclaimed work. A finite timeout bounds joining; `TimeoutError` means workers have not all terminated. With `wait=False`, return without joining; a non-`None` timeout is refused. A later call can join workers. |

Unknown or forgotten IDs raise `KeyError`. A concurrent `forget` can also cause a
waiter to receive `KeyError`; callers coordinate consumption/removal. A snapshot
remains the observation it originally represented after later transitions.
Arguments, returned values and exceptions are Python object references, not
detached JSON. Capture/copy mutable inputs explicitly before submitting when
later edits must not affect a run. Results are not automatically logged or
serialized; handle their potentially sensitive contents accordingly.

`wait`, `wait_any` and `wait_all` accept `timeout=None` for indefinite observation, or a
finite nonnegative built-in `int` or `float` in seconds. Booleans, numeric
subclasses, negative values, NaN, infinity and other types raise `ValueError`,
even when the selected job is already terminal. This deliberately replaces
`wait`'s previous inconsistent acceptance of invalid values. Correct the timeout
and observe again; validation does not change retained records or callback work.
With a valid timeout, unknown or forgotten IDs still raise `KeyError`.

Each call uses one monotonic observation budget across all wakes. Actual condition
waits are capped at the platform's `threading.TIMEOUT_MAX`; large finite budgets
such as `1e100` and `10**1000` can observe completion without overflow or converting
the huge integer to a float. Zero polls current terminal state and raises
`TimeoutError` for unfinished work. An observation timeout leaves work running;
a later valid wait retrieves the original result, value and exception objects.
Observation never invokes, retries, cancels or forgets a callback. A callback can
retrieve an already terminal result from its executor, but waiting on unfinished
work there raises `RuntimeError` to prevent a bounded-pool deadlock.

### Consume independent results in the foreground

Use `wait_any` to handle a ready independent result while another selected
callback is still running. Remove observed IDs from your local selection to
advance through results; repeated observation can return the same retained
snapshot. For example, the host can collect text computations as they settle:

```python
from plaina.execution import JobExecutor
from plaina.text import join

with JobExecutor(concurrency=2, max_jobs=8) as executor:
    first = executor.submit(join, ["report", " A"])
    second = executor.submit(join, ["report", " B"])
    remaining = [first, second]
    observed = {}
    while remaining:
        result = executor.wait_any(remaining, timeout=5)
        remaining.remove(result.id)
        observed[result.id] = result
        # Validate and publish each outcome on the owning foreground path.
    assert observed[first].value == "report A"
    assert observed[second].value == "report B"
    assert all(result.status == "completed" for result in observed.values())
```

The selection must be a nonempty built-in list or tuple of unique nonempty
string IDs, with at most this executor's `max_jobs` entries. It is frozen at
entry; later edits to the caller's list do not change the wait. Malformed,
empty, duplicate or oversized selections raise `ValueError`. Every ID must
belong to this executor and still be retained, even if another selected ID is
already terminal. Unknown, foreign or forgotten IDs raise `KeyError`.

All terminal statuses (`completed`, `failed`, `unknown`, `cancelled`) qualify.
When multiple selected results are terminal at observation, the first in the
caller's selection order wins. This does not establish physical callback
completion order. Independent waiters can receive the same `JobResult`, value
and exception objects. No observer claims a job or invokes/retries a callback.

The timeout contract above also applies to the whole `wait_any` selection.
An expired budget raises `TimeoutError` without changing selected jobs. A
corrected selection or later wait can still retrieve the original results.
Unselected completion cannot satisfy the wait. Selected completion or
pre-claim cancellation wakes observers. If any selected ID is forgotten before
the observer next checks under the queue lock, it raises `KeyError`, even when
another selected result is ready. If observation wins that race, it returns
the retained snapshot; callers coordinate removal with other observers.

`wait_all` observes a selected batch as one bounded operation. It returns only
when every selected job is terminal (`completed`, `failed`, `unknown` or
`cancelled`), preserving selection order even when callbacks finish in another
order. A missing or forgotten ID raises `KeyError`
after the complete selection has been validated; an invalid timeout raises
`ValueError` even if all selected jobs are already terminal. The timeout is one
monotonic budget for the batch, rather than a separate budget per callback, and
an expired budget raises `TimeoutError` without changing any job. Large finite
budgets are safe because native condition waits are capped at
`threading.TIMEOUT_MAX`. A callback cannot wait for unfinished work in its own
executor. The returned tuple and snapshots are observations only: the
foreground owner still validates outcomes and owns publication or other
external effects.

This is in-memory observation within one executor. The foreground host still
owns outcome validation, publication and retention; keeping a returned snapshot
also keeps its referenced payload alive after `forget`. There is no durable
queue, persisted job protocol, scheduler or automatic background continuation.

## Outcomes and effects

Jobs transition from `queued` to `running` when a worker claims them, then to
`completed`, `failed` or `unknown`. Cancellation before claim produces
`cancelled` without calling the callback. After claim, cancellation returns
`False` even if the worker has not yet entered callback code.

A normal return is `completed`, including a return value of `None`. Ordinary
exceptions produce `failed`, retaining the original exception in `error`.
This reports callback failure; it does not assert that partial external effects
were undone. `OutcomeUnknown`, `TimeoutError`, `ConnectionError`, and abnormal
`BaseException` interruptions produce `unknown` with the original exception.
Callbacks must raise `OutcomeUnknown` for other ambiguous effect boundaries:

```python
from plaina.execution import OutcomeUnknown

def publish(send, reconcile_id, payload):
    acknowledgement = send(reconcile_id, payload)
    if acknowledgement is None:
        raise OutcomeUnknown("Inspect the destination using the reconciliation ID")
    return acknowledgement
```

The executor neither infers outcomes from returned dictionaries nor reconciles
external effects. Inspect the actual destination before deciding on a deliberate
new submission. Failed and unknown callbacks are never retried. Calling
`submit` again, even with the same callback/arguments, creates a distinct job.
Retained failures occupy capacity until explicitly forgotten, so ignoring
results eventually causes visible backpressure rather than silent data loss.
Limits bound job counts, not payload bytes. Retained exceptions can keep their
tracebacks and referenced objects alive; callers own payload sizes and retention.

## Runtime ownership and shutdown

Callbacks run outside queue locks. They can inspect, cancel, or submit without
blocking state observation, subject to admission limits. Waiting for unfinished
work in the same executor or joining it from a callback raises `RuntimeError`
to avoid a bounded-pool deadlock; `shutdown(wait=False)` is allowed there.
For `wait_any`, a callback may retrieve an already terminal selected result,
including when other selected work is unfinished, but cannot wait when none
of the selected results is terminal. The full selection is still validated.

The existing [foreground Runtime](runtime.md) remains the workspace owner.
This executor does not wrap `Runtime.invoke`, open another host, or change
Workspace/Runtime synchronization. Do not pass the same mutable Runtime,
Workspace, connection or other unsafe resource to overlapping callbacks. Resolve
inputs on the owning foreground path, run independent computations or use
separately owned resources in callbacks, then publish validated outcomes through
that owner. The executor cannot detect resource sharing hidden inside closures.
It does not register callbacks as persisted graph definitions or automatically
turn a returned runtime receipt into a terminal graph outcome.

Use the context manager or wait for `shutdown` to join all workers before
closing resources callbacks use. Context exit drains and joins even when the
body raises. Workers are non-daemon threads. Shutdown cannot force-stop
arbitrary Python or undo effects.
A hung callback can delay joining and process exit. Supply deadlines at the
actual I/O boundary. Threads provide useful overlap for waiting/I/O; CPU-bound
Python does not gain a parallelism guarantee.

## Bounded shutdown and recovery

To bound synchronous joining, pass `timeout` in seconds. `None` preserves the
indefinite default. Successful joining returns `None`. A finite nonnegative
built-in `int` or `float` supplies one monotonic budget across all workers,
rather than a new budget per join. Zero polls worker termination. Native joins
are capped at `threading.TIMEOUT_MAX`, including for huge finite budgets such as
`1e100` and `10**1000`. Booleans, numeric subclasses, negative values, nonfinite
floats and other types raise `ValueError` before admission or records change,
even after termination. A non-`None` timeout with `wait=False` also raises
`ValueError` before changing state.

A host can poll shutdown while a callback is blocked, inspect its retained
state and later finish joining without submitting the callback again.

```python
from threading import Event
from plaina.execution import JobExecutor

entered, release = Event(), Event()

def compute():
    entered.set()
    if not release.wait(10):
        raise RuntimeError("host did not release the callback")
    return "original result"

executor = JobExecutor()
try:
    job = executor.submit(compute)
    if not entered.wait(5):
        raise RuntimeError("callback did not start")
    try:
        executor.shutdown(timeout=0, cancel_pending=True)
    except TimeoutError:
        assert executor.inspect(job).status == "running"
        print("Worker still active. Keep its resources open.")
    release.set()
    executor.shutdown(timeout=5)
    assert executor.inspect(job).value == "original result"
finally:
    release.set()
    executor.shutdown()  # The default still waits indefinitely.
```

A shutdown timeout reports incomplete local worker termination. Admission stays
closed. Timing out neither interrupts a running callback nor changes its outcome
to `unknown`. The original value or error remains available when the callback
settles. `cancel_pending=True` cancels only unclaimed callbacks. Otherwise
accepted pending work drains normally. Repeated shutdown and inspection neither
rerun callbacks nor forget results.

Workers can still be cleaning up after publishing terminal records. Keep their
resources open until a synchronous shutdown succeeds. Each retry gets its own
join budget. Blocked non-daemon workers can still prevent process exit, and
joining does not establish completion of an external operation.

Queue acceptance and results are in memory only. They are not durable workspace
occurrences, archive contents, crash recovery or exactly-once delivery. Process
exit loses them; the executor does not replay callbacks after restart. A
nonwaiting shutdown leaves running jobs visibly `running` until they settle;
it does not pretend they were cancelled or declare them unknown prematurely.

Run the behavioral checks from the checkout with the project Python environment
and this checkout's `src` on `PYTHONPATH`:

```powershell
python -m pytest tests/test_execution.py -q
```
