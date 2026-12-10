# Caller-driven trigger planning

`plaina.triggers` turns a supplied clock reading, selected event hints, manual
requests and caller-owned state into a deterministic plan. It does not start a
timer, poll, subscribe, create a thread, save state or run the planned work.
Applications decide when to call the planner and own delivery.

## Define and plan

```python
from plaina.triggers import State, claim, due, interval, manual, selected_event

source = {"workspace": "board", "object": "editor"}
triggers = [
    manual("run-now"),
    interval("refresh", every=60, start=0, missed="coalesce"),
    selected_event("on-edit", {"refs": [source], "kinds": ["state"]}),
]
events = {"changes": [], "cursor": "cursor-1", "reset": False}

plan = due(triggers, now=130, event_batch=events, state=State(),
           manual_requests=[("default", "run-now", "click-17")])
selected, next_state = claim(plan, State())
```

Definitions are immutable `Manual`, `Interval` and `SelectedEvent` values. The
`manual`, `interval` and `selected_event` helpers construct them. IDs are unique
within their `scope`; equal IDs in separate scopes are independent. A manual
request is an explicit `(scope, trigger_id, request_id)` tuple. No request means
no manual occurrence. Changing a definition or planning it again never
automatically dispatches work.

Selectors and occurrence event evidence are captured as immutable JSON bytes.
Reading `SelectedEvent.selector` or `Occurrence.event` returns a fresh detached
dictionary, including nested lists and references. Editing those views changes
neither the definition nor the evidence retained under an occurrence ID.

`due(triggers, now, event_batch, state, *, manual_requests=(),
max_occurrences=1024)` returns an immutable `Plan`. Times are nonnegative integer
or `Fraction` values in one caller-selected unit and clock domain. The event
batch uses `plaina.events`' public `changes`, `cursor`, and `reset` contract;
selected-event definitions use that module's exact reference/kind selector.
Hints are matched as supplied, duplicate identical hints collapse, and reset
batches yield no event occurrences. A changed hint can produce a new event
occurrence. The planner does not read current source objects or treat hints as
proof of current state.

## Interval and missed occurrences

An interval is anchored at `start`, with slots at `start + n * every` for
nonnegative integer `n`. The caller supplies `now`; no wall clock is read.
After a time jump, `missed` makes the decision explicit:

| Policy | Plan |
| --- | --- |
| `all` | Each unclaimed due slot, up to the per-call occurrence bound. |
| `coalesce` | One occurrence for the latest due slot. |
| `skip` | No occurrence when multiple due slots were missed; claim records the latest skipped slot so the same gap is not proposed again. |

Unclaimed `all` slots beyond the occurrence bound remain eligible on a later
call. Coalescing identifies the latest slot, rather than the time the caller
happened to poll. A caller should preserve progress returned by `claim` before
planning again.

Progress never moves backwards when the supplied clock does. Reconfiguring an
interval with the same scope and ID retains that slot progress; use a new ID
for a deliberately independent schedule. Definitions do not revoke old plans;
cancel the old scope/ID before replacing it when pending proposals must be fenced.

## Claim, cancellation and persistence

`claim(plan, state, occurrence_ids=None)` selects planned proposals once and
returns `(occurrences, new_state)`. The new state records occurrence IDs and
interval progress; the original state is unchanged. Passing IDs can claim a
subset, leaving other proposals available. For an `all` interval, a selected
subset must be a prefix of its currently eligible due slots so claiming a later
slot cannot skip earlier work. Claims recheck the supplied current state's
cancellation, claimed IDs and interval progress. Slots at or below that progress
are excluded from both delivery and prefix validation, including delayed plans
superseded by coalescing or skipping. `State.cancel(trigger)` returns a
state that suppresses future planning and claims for that `(scope, id)`;
`State.resume(trigger)` enables it again. Cancellation does not undo any
delivery already accepted elsewhere.

Occurrence IDs are opaque 64-character SHA256 hashes of trigger scope, trigger
ID, trigger kind and the cause (including the event hint for event triggers).
They are useful for deduplicating repeated plans and delivery attempts. This module's
claim is an in-memory state transformation, not an atomic persistent claim or
exactly-once delivery guarantee. If delivery must survive process failure,
persist state and a durable outbox/delivery record in the same transaction using
the application's storage boundary. Reconcile uncertain delivery outcomes
before retrying; a generated ID alone cannot make an external effect
idempotent.

The planner accepts at most 256 definitions, the existing event batch limit,
and 1,024 planned occurrences by default. Scope, trigger and manual request IDs
are nonempty UTF-8 strings of at most 256 characters. State holds up to 65,536
claimed IDs and 256 entries each for cancellation and interval progress;
capacity exhaustion refuses the transformation without evicting history.
Invalid time values, selectors, definitions, event batches, state progress and
bounds raise `ValueError` (event
selection can also raise the public `plaina.api.ApiError`). There is no native
timer service, background scheduling, durable wake, cross-process locking,
automatic retries or event-history recovery.

## Explicit state checkpoints

`encode_state(state: State) -> bytes` and `decode_state(data: bytes) -> State`
convert caller-owned planning state to and from strict UTF-8 JSON. They perform
no file I/O, delivery, timer startup or runtime submission. Decoding returns a
new validated snapshot; it neither updates an existing state nor loads trigger
definitions, event hints, clock readings or delivery records.

Wire version 1 has exactly these four required fields:

```json
{"version":1,"claimed":[],"cancelled":[],"interval_through":[]}
```

`claimed` is an array of occurrence ID strings. `cancelled` contains
`[scope, trigger_id]` pairs; `interval_through` contains
`[scope, trigger_id, nonnegative_integer_slot]` triples. Encode sorts the two
set fields in Unicode lexicographic order (scope then trigger ID for pairs).
Progress record order is preserved exactly. Decode accepts any set order but
rejects duplicate IDs, cancellation pairs and progress keys, even if duplicate
progress records have different slots. It never merges, truncates or evicts
history. The same `State` validation and cardinality limits apply. Booleans
and floats are not integer versions or slots; empty/overlong identities and
negative slots are invalid. Version 1 preserves Python integer precision;
other consumers must avoid rounding large slot numbers.

Both functions use [the repository serialization boundary](serialization.md)
with inclusive fixed budgets: 1,048,576 bytes, three nested JSON container levels
and 70,000 value occurrences, including object keys. Byte limits include input
whitespace and output JSON escapes. These budgets are additional to `State`
limits: a valid in-memory state with long IDs can exceed the checkpoint byte
budget and is refused in full.

Failures raise `plaina.serialization.SerializationError`, a `ValueError` whose
`.code` and message contain no supplied payload. `invalid_trigger_state` reports
wrong shapes, extra/missing fields or invalid state; an unknown integer version
reports `unsupported_trigger_state_version`. Codec errors retain their codes,
including `unsupported_type` (decode requires bytes), `invalid_json`,
`duplicate_key`, `invalid_utf8`, `invalid_unicode`, `non_finite_number`,
`number_limit`, `byte_limit`, `depth_limit` and `value_limit`. Invalid UTF-8 and
lone surrogate escapes are rejected without replacement. On refusal, retain
the existing state and surface the error; do not substitute `State()`.

The host explicitly chooses its storage and load boundary. For example, after
the earlier plan/claim example:

```python
from pathlib import Path
from plaina.serialization import SerializationError
from plaina.triggers import decode_state, encode_state

checkpoint = Path("planner.json")
checkpoint.write_bytes(encode_state(next_state))  # Host-owned checkpoint write.

# In a later process, explicitly read and validate before adopting the snapshot.
# Do not catch a refused load and silently create empty planning state.
try:
    restored = decode_state(checkpoint.read_bytes())
except SerializationError as error:
    raise RuntimeError(f"Planner checkpoint refused: {error.code}") from None
state = restored
```

This simple file example does not promise a crash-safe save transaction. Saving
a checkpoint separately from a delivery record does **not** establish atomic
claim/delivery: a crash between the writes can lose work or repeat an effect.
The host must provide its own atomic storage protocol where that guarantee is
needed. Restoring a checkpoint submits nothing, and uncertain effects still
require reconciliation before retrying. There is no automatic recovery policy.

From the repository root, with the package and pytest available, run
`python -m pytest tests/test_triggers.py tests/test_events.py tests/test_serialization.py -q`. The real
runtime checks require an installed wheel; see [development](development.md)
for isolated installation. The trigger tests cover forward/backward time jumps,
retired proposals, current prefix selection, independent scopes, cancellation,
duplicate hints and requests, maximum-length Unicode identities and detached
event evidence. The real runtime scenario observes no writes after editing,
preview, planning or claiming, then one Unicode line after explicit dispatch and
no second write after reopen and command replay. The caller retains planner
state through an explicitly written checkpoint and restores it in a fresh
interpreter. The tests independently observe unchanged sink bytes, effect count
and persisted execution evidence during restoration and repeated planning.
Other fresh-process cases verify manual/event dedupe, cancelled scope fences,
selective resume, backwards clocks and retained interval backlog under each
missed-run policy. Wire fixtures and rejection cases check schema, Unicode,
duplicates and resource limits. Planning, claiming and checkpoints establish no
delivery outcome.

When delivering through `plaina.host`, overload returns 503 while rejection
cleanup capacity is available. Cleanup runs separately from admitted handlers
and the HTTP listener, with at most `MAX_CONNECTIONS` cleanup workers, a 1 MiB
input bound and a one-second overall deadline. Further connections close
immediately when cleanup capacity is full; they are not guaranteed a 503.
Shutdown interrupts rejected-peer draining while still waiting for accepted
operations. This transport cleanup does not execute or retry trigger work.
