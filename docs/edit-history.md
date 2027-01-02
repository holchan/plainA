# Local graph edit history

`plaina.edit_history.EditHistory` stores a bounded sequence of detached JSON
snapshots owned by one canvas editor. It is presentation/edit state: `undo()` and
`redo()` return a snapshot for the host to display or apply. They do not call a
node, tool, process, runtime command, or external service, and therefore do not
claim to reverse an effect that has already happened.

## Basic use

```python
from plaina.edit_history import EditHistory

history = EditHistory({"nodes": [], "edges": []}, max_edits=50)
before = history.current
after = {"nodes": [{"id": "n1", "x": 120, "y": 40}], "edges": []}

history.record(before, after, label="place node")
canvas_graph = history.undo()  # the empty graph
canvas_graph = history.redo()  # the placed node

assert canvas_graph == after
assert (history.undo_count, history.redo_count) == (1, 0)
```

`record(before, after)` returns `True` when it creates an edit and `False` for
a no-op. `before` must equal the current history state; a different value
raises `EditHistoryError` with code `stale_before`. This check prevents a stale
view from overwriting a newer local edit. Equality ignores object key insertion
order, preserves list order and distinguishes scalar types (`True`, `1` and
`1.0` are distinct). Built-in floating `0.0` and `-0.0` are distinct at every
nested location; same-sign zeros and equal finite nonzero floats remain equal.
This equality rule applies to saved comparisons, stale-before checks, records,
group previews, commits and no-op coalescing. `undo()` and `redo()` return `None` at their respective
ends. `current`, `edits`, and all snapshot results are fresh copies; mutating
inputs or returned snapshots never changes the retained history.

The first `before` supplied to `record` establishes the initial state when the
history was constructed without an initial snapshot. JSON `null` is also a
valid snapshot; pass it explicitly as `EditHistory(None)` when it is the
starting state. Use `has_current` to distinguish that state from a new empty
history, since `current` returns `None` in both cases. A successful undo or redo
can also return JSON null: check `can_undo` or `can_redo` before navigating when
null snapshots are possible.

## Comparing with an acknowledged save

A new history has `has_saved == False` and `is_dirty == True`, including when
an initial snapshot was supplied. After independently establishing that a save
was accepted, the host calls `history.mark_saved(submitted_snapshot)` with the
complete presentation it saved. This validates and detaches the snapshot and
returns another detached copy. It only records a local acknowledgement; it does
not write a file, request autosave, execute anything or establish workspace truth.
Mutating either the input or returned copy cannot change the marker.

`has_saved` distinguishes no acknowledgement from an acknowledged JSON null:
`mark_saved(None)` is valid. `is_dirty` is false exactly when a current snapshot
exists and strictly equals the acknowledged value. A history without current
remains dirty even if a marker has been supplied. Object key order is ignored;
list order, scalar types and floating zero signs are preserved at every depth.

For acknowledged A, recording A to B is dirty, undoing to A is clean and redoing
to B is dirty. If acceptance of submitted A arrives after the editor has advanced
to B, call `mark_saved(A)`: current stays B and dirty. The call does not change
entries, labels, navigation counts, redo or transition bytes. Returning exactly
to the saved value is clean even when the original edit has been evicted.
Each successful call replaces the single previous marker.

`restore_saved()` returns `True` when it records one edit back to the last
acknowledged snapshot, even if the original edit was evicted. Read `current`
to display it. Like a changed `record()`, it replaces any redo branch. Undo
returns to the unsaved presentation; redo restores the acknowledgement again.
Without a current snapshot or marker, or when already clean, it returns `False`.
An oversized transition raises `history_byte_limit`. Neither refusal changes
the current snapshot, marker, retained edits or redo branch.

Restore does not read or write `ViewStateStore`, request autosave or execute
work. Keep the accepted storage revision separately: a clean local editor may
still be behind another writer. Reconcile a revision conflict before saving.

`is_dirty` includes the current group preview. Cancelling restores the prior
comparison; committing creates one ordinary transition. During an active group,
`mark_saved()` and `restore_saved()` raise `group_active` without changing the
preview, marker or history. End or cancel the group first.

The marker independently obeys `SNAPSHOT_LIMITS`: 1 MiB of encoded JSON,
64 nested containers and 100,000 value occurrences. Invalid Unicode, non-finite
numbers, cycles, unsupported values and limit excess raise `EditHistoryError`
and leave both the previous marker and history intact. Correct the snapshot
and explicitly call `mark_saved` again. The marker survives ordinary edits and
navigation, but `reset` clears it; a loaded document needs its own explicit
acknowledgement after the host establishes save acceptance.

## Resetting after a separately accepted load

When a host has separately loaded or accepted another presentation, it can
reuse this history object by explicitly calling `history.reset(snapshot)`. The
required snapshot must be a complete strict-JSON value. Reset validates and
detaches it under the same per-snapshot byte, depth and value limits before
changing history. On success it clears every undo and redo entry and any saved
marker, installs the accepted snapshot as current, and returns another detached
copy. It preserves
`max_edits` and `max_history_bytes`. It reports `has_saved == False` and
`is_dirty == True` until explicitly acknowledged. Resetting to the current value
is still an explicit baseline change and clears both branches.

`history.reset(None)` establishes JSON null as the current snapshot, so
`has_current` is true even though `current` and the returned copy are both
`None`. Mutating the caller's input, the returned value, a later `current`
result, or an older detached `Edit` result cannot change the stored baseline.
Invalid Unicode, cycles, unsupported values, non-finite numbers and snapshots
over the existing limits raise `EditHistoryError` without changing the current
snapshot, entries, counts, byte total or redo branch.

Reset is rejected with `group_active` while a gesture is open. The host must
explicitly end or cancel that group before resetting; a refusal leaves its
preview and group intact. Reset and navigation only change local presentation
history. They do not save, execute, invoke a callback, or reconcile external
effects, and they do not roll back execution.

Snapshots may be any strict JSON value. This module does not enforce a graph
schema, calculate node deletions or repair connections. The caller supplies
complete before/after snapshots, including removed nodes and their incident
connections, so undo restores them together.

A sign-only edit is reversible even though Python's `==` equates the zeros:

```python
from math import copysign

zeros = EditHistory({"value": 0.0})
assert zeros.record({"value": 0.0}, {"value": -0.0}, label="zero sign")
assert copysign(1.0, zeros.undo()["value"]) == 1.0
assert copysign(1.0, zeros.redo()["value"]) == -1.0
assert (zeros.undo_count, zeros.redo_count) == (1, 0)
```

## Grouping a drag

Use a group when several pointer positions represent one user action:

```python
history.begin_group(label="drag node")
history.update_group({"nodes": [{"id": "n1", "x": 121}], "edges": []})
history.update_group({"nodes": [{"id": "n1", "x": 180}], "edges": []})
history.end_group()

assert history.undo_count == 2  # Placement, then the entire drag.
```

The sequence above continues the basic example and creates one edit from the
state at `begin_group` to the final state. `current` exposes the latest preview.
`record(before, after)` may also be used while a group is active; each call
updates that same group and returns whether the preview changed. The history
entry is created only by `end_group()`. `update_group` has the same change
result. `end_group(after, label=...)` can supply a final snapshot and override
the group label. Otherwise the label comes from `begin_group`, or the first
non-null label recorded during the group.

A group whose final state equals its start is coalesced. `cancel_group()`
returns the starting snapshot without creating an edit. The `group()` context
manager yields the history, commits on normal exit and cancels on an exception:

```python
with history.group(label="drag node") as drag:
    drag.update_group({"nodes": [{"id": "n1", "x": 200}], "edges": []})
    drag.update_group({"nodes": [{"id": "n1", "x": 240}], "edges": []})
```

Choose either explicit begin/end/cancel or the context manager for a gesture;
the context manager owns its group's lifecycle. Groups cannot nest, and undo
and redo are rejected while a group is active. An invalid update leaves the
group and its current preview unchanged. An invalid final snapshot or label,
or a final transition exceeding the history byte budget, cancels the group,
restores its start and raises
`EditHistoryError`. Cancellation changes only the history's current snapshot;
the host must also restore its displayed preview.

## Branches and bounds

Recording a changed edit after `undo()` removes every redo step after the
current point. No-ops, cancelled groups and rejected edits preserve the redo
branch. A changed group removes it only when committed.

`max_edits` (100 by default) and `max_history_bytes` (16,777,216 bytes by
default) are keyword options requiring positive built-in integers, excluding
booleans. They count committed transitions across undo and redo together.
On a changed record or group commit, the redo branch is discarded and the
oldest undo transitions are evicted until both budgets hold. A single proposed
transition larger than `max_history_bytes` raises `history_byte_limit` before
changing any committed entries, current state or redo history. A refused
`end_group` restores its starting snapshot and clears the group, preserving
committed history and redo. No-ops and cancelled groups consume no budget.

`retained_bytes` is the sum, for every retained `Edit`, of:

- Strict compact UTF-8 JSON bytes for `before`.
- Strict compact UTF-8 JSON bytes for `after`.
- UTF-8 bytes for `label`, without JSON quotes or escaping (zero for `None`).

JSON syntax and escaping count. Equal snapshots count again in each transition;
there is no deduplication discount. Undo/redo only moves the cursor, leaving
`retained_bytes` unchanged. Empty history reports zero. Group previews count
only when their one final transition commits. The saved marker is separately
bounded by `SNAPSHOT_LIMITS` and never included in `retained_bytes`.

At the root, a transition between `0.0` and `-0.0` costs seven bytes
(`b'0.0'` plus `b'-0.0'`), plus any UTF-8 label bytes.

For example, numeric snapshots have costs equal to their decimal JSON lengths:

```python
bounded = EditHistory(0, max_edits=10, max_history_bytes=5)
bounded.record(0, 1)       # 1 + 1 = 2 bytes
bounded.record(1, 22)      # 1 + 2 = 3 bytes; total equals the budget
assert bounded.retained_bytes == 5
bounded.record(22, 333)    # 2 + 3 = 5 bytes; evicts both earlier transitions
assert len(bounded) == 1 and bounded.retained_bytes == 5
assert bounded.undo() == 22
assert bounded.undo() is None
assert bounded.redo() == 333
```

Each snapshot crosses the product's strict JSON codec with limits
of 1 MiB of encoded UTF-8 JSON, 64 nested containers and 100,000 value
occurrences (including object keys). Labels are optional strings of at most
256 UTF-8 bytes. The aggregate is an encoded committed-payload budget, with
bounded current/group snapshots in addition; those live previews still obey
the per-snapshot limits even when they cannot fit as a transition. It does not
measure Python heap size, metadata or detached copies held by callers.
Sets, custom objects and subclasses, tuples, bytes, non-finite numbers,
invalid Unicode, cycles and non-string keys are rejected rather than converted.

## Inspection and errors

`max_edits`, `max_history_bytes`, `retained_bytes`, `current`, `has_current`,
`has_saved`, `is_dirty`, `can_undo`, `can_redo`, `undo_count` and `redo_count` are
read-only properties.
Counts, retained bytes and navigation flags refer to
committed entries even while a group previews an edit. `len(history)` counts
all retained transitions. `history.edits` and iteration yield detached
`Edit(before, after, label)` records in chronological order, including the redo
branch. `GraphEditHistory` is an alias for `EditHistory`.

Rejections raise `EditHistoryError`, a `ValueError` with a stable `.code` and
no snapshot contents in its message:

| Code | Recovery |
| --- | --- |
| `stale_before` | Read `current` and reconcile the local edit before recording again. |
| `invalid_max_edits` | Supply a positive integer, excluding booleans. |
| `invalid_max_history_bytes` | Supply a positive built-in integer, excluding booleans. |
| `history_byte_limit` | Reduce the proposed transition/label, or create a new history with a larger budget. A refused group is cleared; restore the displayed preview from `current` before starting another. |
| `invalid_label` | Supply null or a valid Unicode string within 256 UTF-8 bytes. |
| `missing_initial` | Supply an initial snapshot before starting a group. |
| `group_active` | Finish or cancel the active group before navigating, starting another, resetting, marking or restoring a save. |
| `no_group` | Begin a group before updating, ending or cancelling it. |
| `unsupported_type`, `unsupported_key`, `non_finite_number`, `invalid_unicode`, `cyclic_value` | Supply plain JSON values with valid strings and string keys. |
| `byte_limit`, `depth_limit`, `value_limit`, `number_limit` | Reduce the snapshot or integer size. |

Failed record/begin/update operations leave retained entries, the current
snapshot and the redo branch unchanged. A failed `end_group` restores the group
start and clears the group, while retaining committed entries and the redo branch.

## Ownership and limits

The history and its optional save marker are in memory and have no persistence,
thread safety or multi-writer coordination. One editor owns it and serializes calls.
The host chooses when a
separately accepted load or unrelated external graph revision establishes a new
baseline, then explicitly calls `reset`; loading alone does not reset this
object. The host owns saving the graph, applying returned snapshots, and
reporting any failure to apply one. Changing the history cursor or baseline and
applying a snapshot to an external store are separate operations. There is no
automatic browser wiring, autosave, runtime command dispatch or transactional
workspace rollback here. The host must not map undo/redo to execution rollback
or imply that an external side effect was undone.

From the checkout, with the project importable in the active Python environment,
run `python -m pytest tests/test_edit_history_restore.py tests/test_edit_history_saved.py tests/test_edit_history.py -q`.
The history tests include a real child process that writes a file once; recording,
byte eviction, undo and redo leave that file unchanged. The guide's executable
examples also run against an isolated installed wheel. The saved-marker host
scenario writes and reads a scratch presentation before acknowledging it, then
checks that marking and navigation cause no further file write or execution.

For a standalone restore example, run this from the root of a fresh disposable
source export without a `.git` file or directory at its root:
`python -B -m pytest tests/test_edit_history_restore.py::test_restore_saved_after_eviction -q -o pythonpath=src`.
The relative selector with the explicit `-o pythonpath=src` override prints
`restored=10 undo=30 redo=10` and exports the acknowledged `presentation.json`
without overwriting an existing file. Checkout runs, suite runs and focused
runs without that override keep the presentation in pytest scratch.
