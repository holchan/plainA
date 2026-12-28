# Explicit bounded workspace scheduler

`plaina.scheduler.Scheduler` runs caller-supplied work only after an explicit
`start()`. Importing the package, constructing the scheduler or adapter, editing,
previewing and opening a workspace do not activate it. Opening a workspace still
performs its ordinary persistence operations. The host owns the open queue and
must close it after joining the scheduler.

## Run a report

Use `DurableQueueAdapter` with the public `plaina.durable_queue.DurableQueue`:

```python
from pathlib import Path
from tempfile import TemporaryDirectory
from plaina.durable_queue import DurableQueue
from plaina.scheduler import DurableQueueAdapter, Scheduler

with TemporaryDirectory() as directory:
    root = Path(directory)
    def report(item):
        output = root / "report.txt"
        output.write_text(item["payload"]["body"], encoding="utf-8")
        return output.read_text(encoding="utf-8")

    with DurableQueue(root / "queue.sqlite3") as queue:
        scheduler = Scheduler(DurableQueueAdapter(queue), report,
                              concurrency=2, max_history=256)
        item_id = scheduler.admit("report-42", {"body": "Report ready"})
        scheduler.start()
        try:
            result = scheduler.wait(item_id, timeout=30)
            assert result.status == "completed"
            assert result.value == "Report ready"
        finally:
            scheduler.stop()
        if scheduler.error is not None:
            raise scheduler.error
```

The callback receives a detached claimed record with stable `id`, JSON `payload`,
queue ordering inputs and attempt metadata. Admission accepts an ID and payload,
or a dictionary containing `id`, `payload`, `priority` and `queued_at`. The durable
queue owns insertion sequence; supplying `sequence=` is refused. Queue IDs remain
reserved after completion and cannot be reused for another admission.

`concurrency` bounds simultaneously running callbacks. `max_history` bounds all
retained local observations, including accepted work, unknown outcomes and
in-flight admission reservations. History exhaustion raises
`SchedulerCapacityError(code="history_limit")`. Queue admission has its own
persisted item/byte/attempt budgets; its `QueueError` refusals propagate unchanged.
No history is automatically evicted. `forget(id)` releases a confirmed completed,
failed or cancelled local observation. Unknown observations require reconciliation
first. Forgetting does not delete durable records or free the queue's retained
item budget; retire the finite store when its retention budget is exhausted.

## Observe a result

`wait(id, timeout=None)` observes one retained local item. `timeout` is seconds:
either `None` (no observation deadline) or a finite, nonnegative built-in `int`
or `float`. Booleans, numeric subclasses, strings, other numeric types, negative
values, NaN and infinities raise `ValueError` with a fixed message that does not
render the supplied value. Validation happens even for terminal or missing IDs,
before any queue access or state change. This tightens compatibility: callers
that previously relied on coercion or invalid timeouts being ignored on terminal
items must supply values in this domain.

A valid timeout with an unknown or forgotten ID raises `KeyError`. Zero polls
the selected state: it returns a terminal observation immediately or raises
`TimeoutError` for unfinished work. Callback threads cannot wait for unfinished
work on their own scheduler, including a zero poll; they can immediately observe
already-terminal items. Terminal states include completed, failed, cancelled
and unknown. Returned values and exceptions retain their original Python
identities; queue-item evidence is detached from retained scheduler state.

A finite timeout is one total monotonic observation budget across notifications,
unselected completions and other wakes. Each native condition wait is capped at
`threading.TIMEOUT_MAX`. Large finite budgets such as `1e100` and `10**1000` are
supported without native timeout overflow or conversion of an enormous integer
to float. Both large budgets and `None` wake promptly when the selected item
settles; neither imposes a minimum delay.

Waiting does not claim, retry, cancel, forget or reconcile work. An observation
timeout leaves the running callback active: release or otherwise let it finish,
then call `wait` again for its actual result. An unknown result still needs
independent effect readback and explicit reconciliation before any retry.
Waiting itself performs no recovery or replay, including after malformed input
or an expired observation budget. If another caller forgets a terminal item
before the observer reacquires its lock, that observer receives `KeyError`.

### Observe whichever selected item settles first

Use `wait_any(item_ids, timeout=None)` to consume independent results without
waiting for the first submitted callback to finish:

```python
pending = [first_id, second_id]  # IDs admitted to this scheduler
while pending:
    result = scheduler.wait_any(pending, timeout=30)
    pending.remove(result.id)
    # Handle result.status, result.value and result.error here.
```

`item_ids` must be a nonempty built-in list or tuple with at most `max_history`
unique, nonempty built-in strings. IDs must encode as strict UTF-8; surrogate
code points are rejected. The selection is copied once on entry, then its size
and members are validated together. Later changes to the caller's list do not
alter an active observation. Malformed selections and invalid timeouts raise
`ValueError` before local observation or queue access.

Every selected ID must be retained, including when an earlier selected item is
already terminal. Missing or forgotten IDs raise `KeyError`, also after a wake.
If several selected items are terminal when checked, caller selection order
breaks the tie. An unselected completion can wake the observer but is never
returned. The returned `Observation` has the same detached queue evidence and
original callback value/error identities as `wait`.

Timeout validation, the total monotonic budget, platform-capped native waits and
zero polls follow `wait`. A callback can observe a selection containing a terminal
item immediately, but cannot wait if all selected items are unfinished in its own
scheduler. This method observes only retained local state: it does not scan queue
history, recover, claim, cancel, forget, reconcile or replay work. After reopening
a store, call `recover()` explicitly (or `start()`) to retain unknown items before
observing them. Unknown is terminal for observation and still requires deliberate
effect readback and reconciliation.

### Review a whole selection together

Use `wait_all(item_ids, timeout=None)` when review needs every selected local
outcome. For example, after admitting two `execution.submit` commands to a
running scheduler whose callback returns `runtime.invoke(item["payload"])`:

```python
reports = scheduler.wait_all(["A", "B"], timeout=30)
for result in reports:
    if result.status == "completed" and result.value is None:
        print(result.id, "No local receipt; inspect the saved command by ID")
        continue
    if result.status != "completed" or result.value["disposition"] != "accepted":
        print(result.id, result.status, result.error, result.value)
        continue
    execution = result.value["refs"]["execution"]
    evidence = runtime.read({"kind": "execution_output", "port": "evidence",
                             "execution": execution})
    if "error" in evidence:
        print(result.id, execution, evidence["error"])
        continue
    print(result.id, evidence["value"]["value"]["native"]["status"])
```

The selection rules match `wait_any`, including duplicate rejection. One
monotonic budget covers the whole batch. A zero poll raises `TimeoutError` if
even one selected item is unfinished; no timeout returns a partial batch or
stops work. Once all are terminal together, the result is a tuple in caller
order, with detached queue evidence and original callback values and errors.
Forgetting a selected item before that check raises `KeyError`, even if
reconciliation restores the same ID before the waiter wakes. A new wait can
observe the restored record. A callback on this scheduler can only observe a
batch that is already entirely terminal.

Both submissions can be locally completed even if B finished first with a
`succeeded` report and A still has a `running` native job. Waiting never starts
the scheduler, polls a provider or advances a job. An `unknown` member is a
terminal local observation, not permission to replay. Explicit recovery before
start wakes blocked observers when it publishes a newly unknown item.
An accepted command can still lack a successful execution output. Keep its
execution reference for inspection and continue reviewing the other reports.
Durable readback can confirm completion without restoring the callback receipt.
Reopening does not restore local waiters. Use the original command ID and
workspace to inspect `command_receipt`, durable attempts and saved execution
evidence before reconciliation. Do not resubmit to recover a missing receipt.

## State and evidence

Each ID moves through `accepted`, `running`, then `completed`, `failed`,
`cancelled` or `unknown`. A normal callback return is completed; ordinary exceptions
are failed. `OutcomeUnknown`, transport timeouts/connection failures and abnormal
`BaseException` outcomes are unknown and are never automatically retried.

`Observation.value` and `callback_error` retain the original Python callback result
or exception, separately from `settlement_error`. `error` is the callback exception
when present, otherwise the queue acknowledgement error. These objects are local
observations, not persisted arbitrary Python values. The queue retains bounded
scheduler outcome markers; hosts must store their own external receipts if they
need those receipts after process exit. A settlement failure always leaves the
local governing status unknown, even if independent readback later shows that the
queue committed a terminal outcome.

Callbacks own external effects and runtime synchronization. The scheduler does
not synchronize a `Workspace`, wrap `Runtime.invoke`, retry a provider, or establish
remote completion from a Python return. Resolve inputs and coordinate mutable
runtime state on the owning host. An ambiguous callback should raise
`OutcomeUnknown` with an effect identity that the host can reconcile.

The scheduler does not renew leases. A callback that outlives `lease_seconds`
finishes without interruption, but completion/failure settlement may be refused
by the queue. Its receipt remains locally available under an unknown observation;
the host must verify the effect and reconcile it. Expiry never proves that a
worker or remote effect stopped.

## Durable queue boundary

`DurableQueueAdapter` uses only the queue's public revision/token interface:

- Admission creates a `Record` batch with `expected_revision`.
- Selection uses `queue_policy.order`; actual claims use the same `Policy` in the
  store's atomic `claim(..., batch_size=1)` transaction. A reserved policy head
  blocks another local worker from attempting an out-of-order claim.
- Settlement uses the actual token returned in `attempts`, not a synthetic session
  lease. Explicit retry appends a new attempt; old tokens cannot settle it.
- Recovery uses `recovery(now=...)`; ordinary inspection uses detached
  `snapshot().items`. Withdrawal uses `inspect(id)` for the row and revision.
  Recovery records leased/unknown work as unknown without mutating or replaying it.
- Reconciliation maps `outcome="queued"` to `resolution="retry"`, preserving the
  queue's original attempt and separate reconciliation evidence.

The adapter serializes its local queue operations with a lock. SQLite revision
checks still govern other handles/processes. No mutation is silently retried.
Known claim refusals stop automatic claims with `scheduler.error` and leave the
unclaimed work accepted. A malformed or lost claim acknowledgement instead fences
that item as unknown and invokes no callback. Queue ordering/read failures also
stop claims and appear through `scheduler.error`; they are never empty-queue
observations. Hosts should check this property after joining.

Use the same restart-stable clock domain and aging policy in scheduler and adapter:
`Scheduler(adapter, worker, clock=clock, aging_seconds=30)` with
`DurableQueueAdapter(queue, clock=clock, aging_seconds=30)`. Wall-clock floats are
converted to exact `Fraction` seconds at the public queue boundary. The default
clock is `time.time`; the host owns consistency across restarts.

## Withdraw a waiting submission

Use `scheduler.withdraw(id)` to remove one locally accepted submission from
consideration **before its first claim**, even behind a higher-priority item.
For example, with an open queue, a capability-bound runtime and two prepared
`execution.submit` commands whose IDs match the queue IDs:

```python
scheduler = Scheduler(DurableQueueAdapter(queue), lambda item: runtime.invoke(item["payload"]))
scheduler.admit("report-obsolete", obsolete_command, priority=0)
scheduler.admit("report-current", current_command, priority=10)
if not scheduler.withdraw("report-obsolete"):
    raise RuntimeError("Inspect the obsolete submission before starting")
scheduler.start()
try:
    current = scheduler.wait("report-current", timeout=30)
finally:
    scheduler.stop()
```

Only the current command reaches the callback. Check `scheduler.error`, the
callback result, the command receipt and the execution's native evidence
separately. After joining, close the runtime before reopening its workspace
with `WorkspaceServer`. `GET /api/telemetry` reads the retained execution
without bindings or resubmission; the withdrawn item has no execution.

Withdrawal serializes with local claims and shutdown. The adapter inspects the
ID, calls `queue.cancel(id, expected_revision=...)` once and checks the same
row for native `cancelled` state and empty attempts. Success returns `True`,
publishes a terminal observation and wakes waiters. The queue retains the ID,
payload and capacity charge; local history remains occupied until `forget`.
No callback, provider inspection or handle cancellation is requested.

- An untracked ID raises `KeyError`. A running or terminal observation returns
  `False`. Withdrawal of accepted work after shutdown starts raises `SchedulerClosed`.
  A missing adapter `withdraw(id)` raises `SchedulerError`, never a fallback claim.
- A competing claim or revision change can raise `item_not_editable` or
  `stale_revision`. Local acceptance is not evidence the item is still queued.
  Inspect `queue.inspect(id)` before deciding what to do; there is no automatic
  retry. Even an explicitly requeued earlier attempt cannot be withdrawn.
- On `SchedulerUnknown`, keep the original ID. If readback shows the same native
  cancelled row with no attempts, `scheduler.reconcile(id, outcome="cancelled")`
  confirms it without another write. Missing or mismatched evidence leaves the
  unknown observation in place. Do not resubmit to resolve uncertainty.

## Policy-head cancellation

The existing `cancel(id)` can cancel only the current durable policy head; a
non-head request raises visibly without changing the queue. Shutdown cancellation
visits pending work in policy order. For compatibility the adapter claims without
calling the worker, then settles `failed` with the reserved evidence
`{"scheduler": "cancelled_before_callback"}`. Readback projects this exact marker
as cancelled, including after reopen. This is two commits: a crash or lost
acknowledgement between them leaves an unknown lease requiring host reconciliation.
It never establishes that a running callback was cancelled.

A host must coordinate other queue users during shutdown. In particular, a newly
admitted higher-priority head can block a previously captured drain scope. Work
outside that scope is not claimed; remaining work stays queued for the next host.
A queue/claim error remains visible rather than widening the shutdown scope.

## Reconciliation and restart

`recover()` is allowed before `start()` while no admission is in progress. Startup
also recovers interrupted/unknown work, including an unexpired lease from an exited
host. Recovery consumes and validates every selected adapter recovery source into
detached local observations before publishing the complete merged history. Existing
observation order is preserved; newly observed identities follow source order.
Duplicate identities across recovery and unknown snapshots count once. Existing
terminal observations remain unchanged. A recovered accepted item becomes unknown
while retaining its callback value and recorded errors.

The total resulting retained history must fit `max_history`, including existing
observations absent from the recovery sources. An over-budget read raises
`SchedulerCapacityError`; malformed records raise `SchedulerError`, and adapter
read errors or interruptions propagate. Any such failure preserves the complete
local history as it was before the call: order, IDs, statuses, items, callback
values and recorded errors. Recovery never truncates or evicts history, claims or
settles a lease, authorizes retry, or invokes a callback. This is local publication,
not a transaction spanning separate adapter reads or other queue users.

After a failed explicit `recover()`, the same idle scheduler can recover again
after the host corrects the read failure or explicitly reconciles enough durable
attempts to fit the unchanged budget. Alternatively, construct a new scheduler
with enough capacity for all retained and recovered identities. Confirmed terminal
local observations can be explicitly forgotten when appropriate. Never reconcile
a live worker's attempt merely because another handle sees it.

If recovery fails during `start()`, no worker threads are created and history is
preserved, but the scheduler enters its stopped, nonrestartable lifecycle. Correct
the underlying failure or capacity issue, then construct a new scheduler to start.
A successful recovery publishes unknown fences; subsequent startup does not retry
those effects. Only explicit reconciliation can resolve them.

After checking the external effect and prior-worker/remote quiescence, call
`reconcile(id, outcome="completed" | "failed" | "queued", evidence={...})`.
A retry needs nonempty evidence establishing that another attempt is appropriate.
Unknown work is never made eligible merely by a restart or a timeout.

For completed, failed and cancelled outcomes, reconciliation first reads the
independent durable state. A matching observation releases the local unknown
fence without a queue mutation or callback. Original callback and acknowledgement
errors remain available, and `forget(id)` can then free the history slot. Cancelled
readback must confirm cancellation; it cannot turn an uncertain callback into a
cancelled one. A read failure or malformed result preserves unknown and raises
`SchedulerError` without a reconciliation mutation.

For a lost admission acknowledgement, `reconcile(id, outcome="queued")` instead
checks that the independent queued record matches every originally submitted field
and has `attempts=[]`. This restores accepted state while retaining the original
acknowledgement error, without enqueueing again or authorizing a retry. Missing,
mismatched or already-attempted records preserve the unknown fence and raise
`SchedulerError`. This path applies only to local admission uncertainty; queued
readback alone cannot authorize replay of an unknown callback or claim.

If explicit retry authorization commits but loses its acknowledgement, the local
item stays unknown. Calling `reconcile(..., outcome="queued", evidence=...)` again
with the original evidence first checks queued readback and that evidence. A
match restores accepted state without repeating the mutation. Different evidence
or an unconfirmed queued authorization does not release the fence. A new host can
consume a durably authorized queued retry; no callback is replayed from an unknown
lease. A fresh attempt always uses a fresh store token.

Successful queued reconciliation invalidates earlier worker scans, whether it
confirms admission, confirms a committed retry, or acknowledges a new retry.
If draining shutdown then captures that accepted work, workers recheck the queue
before exiting. Readback restores eligibility without repeating the admission or
retry mutation.

## Shutdown

`stop(cancel_pending=False)` fences admission and drains a finite snapshot of
pending work, plus admissions already in flight through this scheduler. Later
external admissions belong to another run. `stop(cancel_pending=True)` fences
callback claims immediately and durably cancels pending work without callbacks.
Missing cancellation support, capacity refusals and acknowledgement loss are
visible. Both options join every started worker and let running callbacks finish;
trusted Python is never force-killed. Joining also waits for admissions that were
already in flight when shutdown began.

An admission acknowledged after the cancellation fence attempts its own durable
cancellation. If acknowledgements arrive out of policy order, cancellation can
be refused because another in-flight item is still the queue head. The admission
caller receives that refusal and `scheduler.error` retains it before joining
finishes. The item remains accepted and durably queued. A lost cancellation
acknowledgement instead leaves the local item unknown and exposes
`SchedulerUnknown` through both paths. Joining does not retry these cancellations;
check `scheduler.error` and the retained observations after joining, then inspect
the queue and explicitly finish cancellation or reconcile uncertainty before
handing it to a new host.

An unresolved queued policy head can block the finite drain after an admission or
retry acknowledgement is lost. The scheduler preserves ordering and the unknown
fence, joins its workers and exposes the incomplete drain through `scheduler.error`.
Accepted work behind that head remains durably queued. Check `scheduler.error`
after joining; resolve the uncertainty before handing the queue to a new host.
This differs from a temporary reservation by an active worker, which may finish
and allow draining to continue.

`wait=False` requests shutdown without joining; call `stop()` later to join. A
later default stop preserves a cancellation fence. Stopping before `start()`
creates no threads: default draining leaves accepted work queued for a future
host. A stopped scheduler cannot restart. Callbacks cannot join or wait for
unfinished work in their own scheduler.

A claim or queue-read failure also halts draining, but does not request
cancellation. A later default `stop()` joins workers while preserving the
original `scheduler.error` and unclaimed queued work. Admissions acknowledged
after that failure remain accepted. Only an explicit `cancel_pending=True`
request authorizes shutdown cancellation, including for late acknowledgements.

## Custom adapters and verification

Custom queue adapters may implement the same normalized operations as
`DurableQueueAdapter`: `enqueue(record)`, `ordered(now=..., aging_seconds=...)`,
`claim(id, claimant=..., lease_seconds=..., now=..., lease_id=...)`,
`complete`/`fail`/`mark_unknown(id, lease_id=..., evidence=...)`, `recover()`,
`inspect(id)` or filtered `snapshot(status=...)`, `cancel(id)`, `withdraw(id)` and
`reconcile(id, outcome=..., evidence=...)`. Returned records carry matching `id`
and `status`; claims also carry matching `lease.id`. A bridge may supply a separate
`lease.token` for settlement. Custom adapters own persistence and atomicity;
in-memory doubles establish no durability. Filtered snapshots must contain only
well-formed matching-status records; failures during iteration preserve unknown.
Admission readback additionally requires the original record fields and an empty
`attempts` list; adapters without that evidence cannot clear an admission fence.
Withdrawal acknowledgements and cancellation readback for an uncertain withdrawal
must include `state="cancelled"`, `attempts=[]` and the original identity,
payload, sequence and enqueue time. A projected legacy cancellation is insufficient.

From the combined checkout containing the durable queue prerequisite:

```powershell
python -B -m pytest tests/test_scheduler.py tests/test_durable_queue.py tests/test_queue_policy.py tests/test_execution.py tests/test_package.py -q -o pythonpath=src -p no:cacheprovider --basetemp C:/tmp/plaina-scheduler-tests
node --test tests/browser/test_components.mjs
```

Tests use real temporary SQLite stores, file-writing callbacks, controlled thread
interleavings and a child that exits after writing a report but before settlement.
They cover reopen cancellation, unknown recovery, lost acknowledgements, fresh
attempt tokens, concurrency and both admission bounds. Fault injection occurs
after real queue commits. Other focused tests use an in-memory adapter to isolate
lifecycle/readback failures. A cold subprocess verifies that import and workspace
opening start no scheduler thread, process or network operation. Missing durable
queue code fails the persistent checks rather than substituting a fake or skip.
These checks do not establish remote exactly-once effects or power-loss behavior.
