# Durable explicit queue admission

Use `plaina.durable_queue.DurableQueue` to retain explicitly enqueued, caller-owned
work across process exit. The adapter owns queue identity, insertion sequence,
revision, attempts, leases and settlement evidence. Payloads are detached JSON
records, typically references to caller-owned inputs. The caller owns workspace
definitions, execution, effect verification and dispatch. This file does not store
another copy of workspace executions. Opening, inspecting or closing a queue
executes no work and calls no callbacks.

## Admit and claim work

```python
from plaina.durable_queue import DurableQueue, Record

with DurableQueue("queue.sqlite3") as queue:
    revision = queue.enqueue([
        Record("export-1", {"workspace": "notes", "node": "export"}, queued_at=0),
    ], expected_revision=queue.snapshot().revision)
    claimed = queue.claim(expected_revision=revision, claimant="foreground",
                          now=0, lease_seconds=60)
    item = claimed.items[0]
    lease_token = item["attempts"][-1]["token"]
    # The caller performs the work and establishes its outcome outside the store.
    revision = queue.settle(item["id"], expected_revision=claimed.revision,
        token=lease_token, outcome="completed", now=1,
        evidence={"receipt": "export-receipt-1"})
```

Run this example against a new queue; identities remain reserved. The receipt in
the example is caller-supplied evidence, not a claim that an export ran. Queue
acceptance establishes only the local durable queue record. The adapter neither
dispatches work nor validates a remote receipt.

`Record(id, payload, priority=0, queued_at=0)` is the admission schema. Extra or
missing constructor fields are refused by Python; enqueue accepts `Record`
instances only. Payloads accept the strict built-in JSON values supported by
[serialization](serialization.md), including null, finite floats and string-keyed
objects. Cycles, unsupported types, invalid Unicode and non-finite numbers are
rejected. IDs and claimant names must contain 1–256 UTF-8 bytes without control
characters. Duplicate item IDs, including identities of terminal items, are
rejected rather than treated as acknowledgement of an earlier enqueue.

`snapshot()` returns a detached `Snapshot(revision, items)` in insertion order.
Each item contains `id`, `payload`, `priority`, `queued_at`, `sequence`, `state` and
`attempts`. `enqueue` returns the committed queue revision. Every mutating method
requires `expected_revision`; a mismatch raises `QueueError("stale_revision")`
without changing any item. The revision covers the entire queue, so an unrelated
item's mutation also invalidates it. After a conflict or lost acknowledgement,
inspect the identified item with `inspect(item_id)` and reconcile the intended
operation before deciding whether to make another explicit call.

`claim(..., batch_size=1, policy=None)` orders all retained items through the
existing pure [queue policy](queue-policy.md), projecting only `queued` items as
eligible. It admits at most `batch_size` items and returns `Claims(revision,
items)` in policy order. The ordering and every claim publish in one transaction;
concurrent claimers cannot publish two leases for the same queued attempt. An
empty selection leaves the revision unchanged. A supplied `Policy` must admit the
entire retained snapshot within its `max_items` bound.

Priority, enqueue time, `now` and lease duration accept integers or `Fraction`
values, with numerator and denominator bounded to 256 bits. Priority may be
negative. Times are nonnegative seconds in one caller-owned, restart-stable clock
domain; floats and booleans are refused. The policy rejects enqueue times later
than `now`. The caller must preserve clock consistency across processes and
restarts; the store checks regression against the affected attempt's last update
and requires a retry claim's time to reach its persisted reconciliation time.
It cannot detect every clock change. No clock runs inside the adapter.

## Inspect one retained item

`inspect(item_id)` returns a frozen `ItemSnapshot(revision, item)`. Its complete
item dictionary matches that item's entry in `snapshot()`, including exact
`Fraction` values, insertion sequence, current state and ordered original attempts
with their separate reconciliation evidence. It reads the queue revision and only
the identified row in one SQLite read transaction; unrelated work and attempt
payloads are not decoded. No storage format or mutation interface changes.

For example, after a lost settlement acknowledgement, observe the retained item
before deciding whether reconciliation is needed:

```python
observed = queue.inspect("export-1")
item = observed.item
if item["state"] == "unknown":
    # The caller first checks the actual effect and establishes worker quiescence.
    # These example findings are caller evidence, not checks performed by the queue.
    revision = queue.reconcile(item["id"], expected_revision=observed.revision,
        resolution="retry", now=100,
        evidence={"readback": "effect absent", "prior_worker": "stopped"})
# A retained completed state/evidence can instead acknowledge the earlier commit.
# Only a subsequent deliberate claim can start a permitted retry.
```

This is a live observation at one revision, not a reservation or permission for
a later consequence. Another caller may change any item immediately afterwards;
using the old revision for a mutation still raises `stale_revision`. Read again
and reassess the current record. Original evidence remains retained through
explicit reconciliation and later attempts; inspection does not reinterpret it
as a new governing decision. An expired lease still reads as stored `leased`
and remains ineligible for ordinary claim until explicit reconciliation.

The outer result is frozen, but its nested JSON dictionaries/lists are mutable.
They are detached from storage, earlier results and full snapshots. Editing a
returned payload or evidence changes only that local result. Inspection samples
no clock, advances no revision, executes no work and neither renews nor revokes a
lease, recovers work, claims work or reconciles an outcome.

IDs use the same strict identifier rules as admission and are validated before
opening a transaction. A malformed ID raises `invalid_identity`; a valid absent
ID raises `missing_item`. Correct the ID and explicitly read again. A closed
handle raises `closed`; reopen explicitly if needed. Native contention and read
failures remain `busy` or `storage_error`, with their SQLite cause, rather than
an empty successful observation. Resolve the storage problem and explicitly
retry the read. Successful, missing and failed reads publish no queue or external
effect changes and grant no retry authority.

## Observe stored queue occupancy

`counts()` returns a frozen `QueueCounts(revision, total, counts)` without reading
or decoding record or attempt bodies. `total` counts every retained item, including
terminal items. The detached `counts` dictionary always contains all six stored
states: `queued`, `leased`, `completed`, `failed`, `unknown` and `cancelled`, with
zero for absent states. An empty queue has total zero and six zero counts.
Editing this dictionary affects only that result, never storage or later reads.

```python
observed = queue.counts()
queued = observed.counts["queued"]
retained = observed.total
revision = observed.revision
```

The revision and SQL aggregate share one SQLite read transaction. This is one
coherent observation, not a reservation: another caller can commit immediately
afterwards. Separate `counts()`, `query()` or `inspect()` calls may observe
different revisions; read again if they must agree. Use `expected_revision` for a
later mutation and handle `stale_revision` normally.

Counting reads stored states literally. It samples no clock and calculates no
lease expiry: an expired lease remains counted as `leased` until an explicit
mutation changes it. Opening, counting, closing and reopening a supported
format-2 queue invoke no work or callbacks, claim no items, reconcile no outcomes
and change neither rows nor revision. Counts do not establish worker liveness,
available capacity or remote effect completion. A closed handle raises `closed`;
native contention or read failure raises `busy` or `storage_error` with its SQLite
cause, never a successful zero count. Resolve the refusal, reopen if needed and
explicitly repeat the observation.

## Browse retained work by stored state

`query(*, state=None, offset=0, limit=50)` returns a frozen
`QueuePage(revision, items, total, offset, limit)`:

| Field | Meaning |
| --- | --- |
| `revision` | Queue revision shared by this page's count and items |
| `items` | Tuple of complete detached item dictionaries, matching snapshot entries |
| `total` | Number of all retained items matching the state, before pagination |
| `offset` | Requested number of matching items to skip |
| `limit` | Requested maximum number of returned items |

`state=None` selects all stored states. Otherwise supply exactly one built-in
string: `queued`, `leased`, `completed`, `failed`, `unknown` or `cancelled`.
State equality is applied before pagination; rows always follow ascending
insertion sequence, independent of priority or claim order. For stored items
`a` queued, `b` failed, `c` unknown and `d` queued, a queued page with `limit=1`
returns `a`; `offset=1` returns `d`. Retry-queued work may retain earlier attempts.

Offsets must be built-in nonnegative integers; limits must be built-in integers
from 1 through 100. Booleans and subclasses are refused. Invalid selectors raise
the fixed, payload-free `QueueError("invalid_selection")` before transaction
access. A valid state with no matches returns `total=0` and `items=()`; an offset
at or beyond the matching total returns an empty tuple, including arbitrarily
large valid Python integer offsets.

Each call reads revision, matching count and selected rows in one existing read
transaction. Only returned work and attempt envelopes are decoded; counting can
still scan stored metadata. Browsing samples no clock, executes no callback,
changes no state and grants no retry permission or external completion claim.
Expired stored leases remain `leased`. Nested payloads, attempts and reconciliation
evidence are mutable local copies; editing them cannot change storage or old pages.
Native contention/storage failures raise `busy`/`storage_error` with their causes,
and closed handles raise `closed`. Resolve the fault or explicitly reopen before
reading again; these failures are never presented as successful empty pages.

Offset pages are live observations, not a retained historical traversal. A later
page can observe another revision, changing membership, total and positions. If
the host needs one consistent revision, compare **every** page and discard/restart
the traversal when it changes:

```python
first = page = queue.query(state="failed", limit=20)
while True:
    for item in page.items:
        print(item["id"], item["attempts"])
    next_offset = page.offset + len(page.items)
    if next_offset >= page.total:
        break
    page = queue.query(state="failed", offset=next_offset, limit=first.limit)
    if page.revision != first.revision:
        raise RuntimeError("Queue changed; discard these pages and restart browsing")
```

Discover unknown IDs without decoding the whole queue, then inspect a chosen
item's current complete evidence:

```python
unknown = queue.query(state="unknown", limit=10)
if unknown.items:
    item_id = unknown.items[0]["id"]
    observed = queue.inspect(item_id)
    print(observed.item["state"], observed.item["attempts"])
```

Closing and reopening retains the same identity and evidence. Discovery and
inspection do not reconcile anything; the stored state may have changed since
the page was read. As a separate host action, after independently verifying the
actual effect and worker quiescence, the host can explicitly reconcile the
inspected item, for example when the effect is absent:

```python
revision = queue.reconcile(item_id, expected_revision=observed.revision,
    resolution="retry", now=100,
    evidence={"readback": "effect absent", "prior_worker": "stopped"})
# A fresh query observes the new revision and queued state; old pages stay detached.
# Only a later explicit claim can start a new attempt.
```

Those evidence values represent findings the host must actually establish.
Using an old page or inspection revision after any queue mutation still raises
`stale_revision`; read again and reassess rather than repeating a consequence.

## Correct priority before the first claim

`reprioritize(item_id, *, priority, expected_revision)` corrects the priority of
an admitted item only while it is `queued` and its `attempts` list is empty:

```python
from fractions import Fraction

snapshot = queue.snapshot()
revision = queue.reprioritize("export-1", priority=Fraction(3, 2),
                              expected_revision=snapshot.revision)
```

Use this before claiming `export-1`. The method returns the committed queue
revision. A changed priority publishes once. An exactly numerically equal
priority (including `1` and `Fraction(1, 1)`) returns the current revision without
writing or consuming capacity, after validating identity, revision and editability.
Only built-in `int` and `Fraction` values are accepted, under the same signed
256-bit numerator and positive 256-bit denominator bounds as admission; booleans,
floats, strings and numeric subclasses are refused with `invalid_number`.

The edit preserves identity, payload, enqueue time, insertion sequence, attempts,
other items and the next insertion sequence. It updates the current unclaimed
ordering input used by a subsequent claim. After any attempt exists, that work's
ordering inputs are immutable, even after explicit retry reconciliation returns
it to `queued`. Leased, completed, failed, unknown and previously attempted queued
items raise `item_not_editable`, including for equal-priority requests. A missing
identity raises `missing_item`; malformed identities and revisions raise
`invalid_identity` and `invalid_revision`. A mismatched queue revision raises
`stale_revision`. Claim and edit share the writer transaction: competing changes
with the same expected revision cannot both commit.

Before publication, the replacement compact UTF-8 work record is measured against
`max_record_bytes`; the aggregate cost replaces the old record's byte count with
the new count and is checked against `max_payload_bytes`. Inclusive boundaries
are permitted. `record_too_large`, `payload_budget` and storage refusals leave all
records and the revision unchanged. The existing storage format is retained.

After a lost edit acknowledgement, explicitly call `inspect(item_id)` and
check the item's priority, state and attempts. If the intended priority is
present, do not infer that the edit failed or enqueue another identity. If it is
still different and the item remains unattempted and queued, decide whether to
issue another edit using that observation's revision. A later claim may already have
captured the committed priority; a stale revision is not evidence of a failed
edit. Reprioritizing executes no work or callbacks. It provides no cancellation,
payload editing, retry permission or scheduler integration.

## Withdraw work before the first claim

`cancel(item_id, *, expected_revision)` withdraws an identified `queued` item
only while its `attempts` list is empty. It can select any eligible identity,
including one behind the policy head:

```python
snapshot = queue.snapshot()
revision = queue.cancel("export-1", expected_revision=snapshot.revision)
```

Use this before claiming `export-1`. One writer transaction changes its state to
`cancelled` and returns the committed queue revision. Its exact retained work
record, payload, priority, enqueue time, insertion sequence and empty attempts
remain intact. Other items, persisted limits and the next admission sequence do
not change. Cancelled items survive reopening, remain inspectable in `snapshot()`
and are never eligible for claims or retry reconciliation. Their identity stays
reserved against duplicate enqueue, and they retain their item and work-byte
capacity charges. Cancellation does not delete work or reclaim capacity.

Repeating cancellation of an already cancelled, never-attempted item with the
current revision returns that revision without writing. Identity and revision
are still validated: a missing ID raises `missing_item`, malformed IDs or
revisions raise `invalid_identity` or `invalid_revision`, and a stale revision
raises `stale_revision`, even on repeat calls. Leased, completed, failed, unknown
and explicitly retry-queued attempted items raise `item_not_editable`. Any prior
attempt permanently crosses this cancellation boundary. Cancelled items also
reject priority edits.

Cancellation and claiming share the writer lock and revision check. When both
target the policy head with one starting revision, only one change can commit;
the loser receives `stale_revision`. Inspect a fresh snapshot before correcting
that request. If the item is leased, keep its token and attempt evidence and use
the normal lease/outcome/reconciliation operations. If it is cancelled, no claim
is needed. A conflict or lost acknowledgement does not itself authorize retry or
establish any effect outcome. Counter exhaustion or a storage refusal rolls back
the entire cancellation, including its state change and revision.

Queue withdrawal executes no callback and creates no dispatch attempt. It does
not stop an executing callback, interrupt attempted work or prove that an external
effect is absent. Hosts must manage those boundaries separately; this method
does not change the scheduler adapter.

## Lease, settlement and recovery

Each attempt records a unique bearer `token`, `claimant`, `claimed_at`,
`expires_at`, `updated_at`, `state`, original `evidence` and a separate
`reconciliation`. Keep tokens with the caller's active execution handles. Tokens
fence obsolete queue updates; they are not external idempotency guarantees.

| Current state | Explicit operation | Result |
| --- | --- | --- |
| `queued` | `claim` | New `leased` attempt |
| `queued`, no attempts | `cancel` | Retained `cancelled` record, no attempt |
| `cancelled`, no attempts | `cancel` with current revision | Unchanged no-op |
| Unexpired `leased` | `renew` with current token | Extended lease |
| Unexpired `leased` | `settle` with current token and evidence | `completed`, `failed` or `unknown` |
| Expired `leased` | `settle(..., outcome="unknown")` with current token | `unknown` |
| Expired `leased` or `unknown` | `reconcile` with evidence | `completed`, `failed` or explicit permission to retry |
| Directly settled `failed` | `reconcile(..., resolution="retry")` with evidence | `queued` |
| `completed` | Inspection | Retained terminal record; never retried |
| `cancelled` | Inspection | Retained withdrawn record; never claimed |

`renew(item_id, expected_revision=..., token=..., now=..., lease_seconds=...)`
sets expiry to `now + lease_seconds`. It must extend the current expiry and arrive
before it. At the exact expiry instant, the lease has expired. Completion or
failure received after expiry requires reconciliation. A stale token cannot settle
a later attempt, even if its external effect finishes late.

`settle(..., outcome=..., evidence=..., now=...)` requires a nonempty JSON object
as evidence. A known failure is distinct from a lost acknowledgement: use
`unknown` when an effect might have happened. Failure and uncertainty both remain
ineligible for ordinary claims.

`recovery(now=...)` returns `RecoverySnapshot(revision, items)` containing every
leased or unknown item. Each entry includes the full retained `item`,
`status="unknown"`, a `reason` (`lease_unsettled`, `lease_expired` or
`outcome_unknown`) and `reconcilable`. A reopened in-flight lease is therefore
observable as an unknown effect immediately, even before expiry. This is an
inspection projection; its stored state stays `leased` until an explicit change.
Inspection and opening another handle do not revoke a live worker's lease.

Expiry does **not** establish that a worker stopped or that its effect is absent.
Expired items stay ineligible for `claim`. Inspect the actual effect and establish
prior-worker/remote quiescence before calling:

```python
revision = queue.reconcile("export-1", expected_revision=revision,
    resolution="retry", now=100,
    evidence={"readback": "effect absent", "prior_worker": "stopped"})
# Only a subsequent explicit claim can start a new attempt.
```

`resolution="completed"` or `"failed"` instead publishes the reconciled outcome.
The adapter cannot verify the truth of external evidence. A reconciliation is
recorded once per attempt, preserving the original observation and its evidence.
Retry keeps the same item identity, payload, sequence and ordering inputs captured
at its first claim, and a later claim appends a fresh attempt/token. Final reconciled outcomes cannot
be revised again. Closing does not release leases. A crash after an external effect
but before settlement requires the same recovery inspection and reconciliation;
reopening never replays work.

## Budgets, atomicity and durability limits

`Limits` are persisted when a new dedicated store is created. Reopening without
limits loads them; reopening with different limits raises `limits_mismatch`.
There is no automatic resizing or eviction.

| Limit | Default | Maximum |
| --- | ---: | ---: |
| Retained items | 1024 | 4096 |
| Bytes per work record | 65,536 | 1,048,576 |
| Total work record bytes | 4,194,304 | 67,108,864 |
| Bytes per original/reconciliation evidence object | 4096 | 65,536 |
| Attempts per item | 16 | 64 |
| Seconds per lease/renewal | 86,400 | 604,800 |

All limits are positive integers. Work record bytes are the compact, strict UTF-8
JSON encoding of `{"id":...,"payload":...,"priority":...,"queued_at":...}` in
that field order. Integral rationals encode as integers; other rationals use
`{"numerator":...,"denominator":...}`. Count both existing records and the entire
new batch, or replace the selected record's cost when reprioritizing. Terminal
items, including cancelled items, retain their identity and budget until the
caller retires the whole store.
There is no per-item deletion API; the finite retention
budget provides explicit backpressure.

Attempts and evidence have separate bounds and do not consume the work-record
byte budget. Each attempt retains at most one original evidence object and one
reconciliation evidence object, plus bounded lease metadata. JSON work/evidence
is limited to 32 container levels and 100,000 value occurrences; persisted attempt
envelopes allow their additional nesting. SQLite indexes, journal, free pages and
filesystem overhead are outside the logical byte budgets. This is not a strict
database-file size quota or a full audit log of every renewal.

An enqueue batch is all-or-nothing. Validation, duplicate identity, count/byte
budgets, stale revisions or a storage refusal publish no prefix or consumed
sequence numbers. Enqueue consumes at most `max_items + 1` iterable elements before
rejecting an oversized batch. Claim batches also publish atomically.

The queue uses application format version 2 in SQLite with an application identifier, short local
transactions, `BEGIN IMMEDIATE` for writers and `synchronous=FULL`. A returned
revision means SQLite committed the records. Separate handles, threads and
processes use SQLite locking; lock contention waits at most five seconds before a
visible `busy` error. Close a handle after its calls finish. Process death releases
SQLite locks; the committed lease and evidence remain. Unsupported or foreign
databases are refused without replacement, leaving their file bytes unchanged.
Initialization checks every non-internal schema object, including
views. Only SQLite's literal `sqlite_` name prefix is excluded; `sqliteBackup`
is a foreign object. Do not pass a workspace database as the queue path.

### Upgrade from queue format 1

Close all old clients before opening an existing format-1 store with this version.
There is no mixed-version live-owner compatibility claim. Format 1's item-state
constraint and old readers cannot represent `cancelled`; new stores use format 2.

Opening a supported format-1 queue validates its application identity and stored
limits and requires exactly the `meta` and `items` tables, apart from SQLite's
internal objects. Extra tables, views, indexes or triggers cause
`unsupported_format` before migration, preserving the file bytes, schema and
records. The upgrade then rebuilds the items constraint and publishes format 2
in one SQLite writer transaction. It copies record and attempts BLOBs byte-for-byte,
preserving identities, sequences, existing states, original attempts and
reconciliation evidence, revision, counters, limits and application identity.
It dispatches or replays no work. A migration failure rolls back schema, version
and rows together; inspect the error and resolve the storage problem before an
explicit reopen. Mismatched or invalid limits are refused before migration.
Reopening a supported format-2 store leaves its schema and records unchanged.

Durability depends on SQLite, the local filesystem and storage honoring sync and
locking. Network filesystems, machine/storage failure, tampered stores and live
database copying are not qualified here. External effects and queue commits are
separate transactions. There is no exactly-once dispatch, scheduler, background
wake, automatic retry, workspace autosave hook or callback execution.

`QueueError.code` identifies failures without including record contents. Important
codes include `invalid_record`, `invalid_identity`, `invalid_revision`,
`invalid_number`, `invalid_selection`,
`duplicate_identity`, `record_too_large`, `item_budget`, `payload_budget`,
`missing_item`, `item_not_editable`, `stale_revision`, `lease_conflict`,
`lease_expired`, `lease_active`,
`clock_regression`, `attempt_budget`, `unsupported_format`, `busy` and
`storage_error`. Storage and serialization failures retain their exception cause.

## Verify the boundary

From the checkout with Python 3.13+ and pytest:

```powershell
$env:PYTHONPATH = (Join-Path (Get-Location) 'src')
python -B -m pytest tests/test_queue_counts.py tests/test_queue_query.py tests/test_durable_queue.py -q -p no:cacheprovider
```

Also run `tests/test_queue_policy.py` and `tests/test_scheduler.py` as consumer
regressions. The queue-policy suite includes installed-artifact assertions:
source-only imports do not satisfy those prerequisites. Follow the temporary
wheel installation instructions in [development](development.md) and run these
suites against that installation, retaining the source-run result separately.

The tests use real temporary SQLite files, separate concurrent handles, a native
transaction refusal and a child that calls `os._exit` after writing an independent
effect file. They verify reopen identity/order/lease/evidence, atomic rejection,
bounded admission, lease fencing and explicit reconciliation. They establish
local queue behavior, not remote provider behavior or power-loss guarantees.
Priority-edit tests also compare canonical rows through independent SQLite
connections, exercise exact rational/Unicode byte boundaries and race a claim
against an edit using two handles and a barrier. They retain attempted inputs and
evidence through settlement, recovery, reopening and explicit retry reconciliation.
Cancellation tests compare exact retained rows, verify capacity retention and
claim exclusion, and cover ordered and competing claim/cancel calls. Independently
authored format-1 stores and a delegating SQLite connection with a late injected
failure exercise byte-preserving migration and complete transactional rollback.
Point-inspection tests use independently authored multi-item SQLite stores,
literal and committed-row oracles, public state transitions and committed
acknowledgement loss. Delegated decoding/SQL observation checks selection without
replacing real reads or validation. Event synchronization forces a writer commit
between revision and item reads in WAL mode. Native read denial and lock contention,
complete row/sentinel comparisons and detached-result edits check visible errors,
no effects and explicit read recovery.
State-query tests create a closed interleaved seed through public mutations, then
use SQLite backup to give each case its own temporary queue. Complete meta/item
comparisons check each backup before use; mutations never target the shared seed.
This avoids repeating durable setup for every selector while retaining real
transactions, validation and per-test isolation. Tests compare literal page
membership and complete committed SQL records, including exact rationals and
retry evidence. Read-only selector matrices reuse a handle and check the complete
store/effect preimage after every selection. They observe delegated real SQL/decoding over
substantial unrelated bodies, synchronize a writer commit after the revision
read, and verify detached pages, unchanged meta/items/effect preimages, native
read failures, reopen discovery and a separate host-evidenced reconciliation.
Count tests use independently authored stored rows and literal SQL counts, deny
body-column reads and instrument decoding over large envelopes, and force a
second handle to commit between revision and aggregate reads using barriers.
They check complete row preservation, expired stored leases, native failures and
explicit reopen, and build a wheel into an isolated temporary target to exercise
the public observation through close/reopen outside the source checkout.
