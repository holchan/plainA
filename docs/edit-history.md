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
`1.0` are distinct). `undo()` and `redo()` return `None` at their respective
ends. `current`, `edits`, and all snapshot results are fresh copies; mutating
inputs or returned snapshots never changes the retained history.

The first `before` supplied to `record` establishes the initial state when the
history was constructed without an initial snapshot. JSON `null` is also a
valid snapshot; pass it explicitly as `EditHistory(None)` when it is the
starting state. Use `has_current` to distinguish that state from a new empty
history, since `current` returns `None` in both cases. A successful undo or redo
can also return JSON null: check `can_undo` or `can_redo` before navigating when
null snapshots are possible.

Snapshots may be any strict JSON value. This module does not enforce a graph
schema, calculate node deletions or repair connections. The caller supplies
complete before/after snapshots, including removed nodes and their incident
connections, so undo restores them together.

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
group and its current preview unchanged. An invalid final snapshot or label
passed to `end_group` cancels the group, restores its start and raises
`EditHistoryError`. Cancellation changes only the history's current snapshot;
the host must also restore its displayed preview.

## Branches and bounds

Recording a changed edit after `undo()` removes every redo step after the
current point. No-ops, cancelled groups and rejected edits preserve the redo
branch. A changed group removes it only when committed.

`max_edits` is a positive integer (100 by default), counting retained
transitions across undo and redo together. It discards the oldest undo steps
once full. Each snapshot crosses the product's strict JSON codec with limits
of 1 MiB of encoded UTF-8 JSON, 64 nested containers and 100,000 value
occurrences (including object keys). Labels are optional strings of at most
256 UTF-8 bytes. Limits apply to individual payloads, not an exact process
memory budget; stored before/after snapshots and returned copies also consume
memory. Sets, custom objects and subclasses, tuples, bytes, non-finite numbers,
invalid Unicode, cycles and non-string keys are rejected rather than converted.

## Inspection and errors

`max_edits`, `current`, `has_current`, `can_undo`, `can_redo`, `undo_count` and
`redo_count` are read-only properties. Counts and navigation flags refer to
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
| `invalid_label` | Supply null or a valid Unicode string within 256 UTF-8 bytes. |
| `missing_initial` | Supply an initial snapshot before starting a group. |
| `group_active` | Finish or cancel the active group before navigating or starting another. |
| `no_group` | Begin a group before updating, ending or cancelling it. |
| `unsupported_type`, `unsupported_key`, `non_finite_number`, `invalid_unicode`, `cyclic_value` | Supply plain JSON values with valid strings and string keys. |
| `byte_limit`, `depth_limit`, `value_limit`, `number_limit` | Reduce the snapshot or integer size. |

Failed record/begin/update operations leave retained entries, the current
snapshot and the redo branch unchanged. A failed `end_group` restores the group
start and clears the group, while retaining committed entries and the redo branch.

## Ownership and limits

The history is in memory and has no persistence, thread safety or multi-writer
coordination. One editor owns it and serializes calls. Construct a new history
when replacing its document or accepting an unrelated external graph revision.
The host owns saving the graph, applying returned snapshots, and reporting any
failure to apply one. Changing the history cursor and applying a snapshot to an
external store are separate operations. There is no automatic browser wiring,
autosave, runtime command dispatch or transactional workspace rollback here.
The host must not map undo/redo to execution rollback or imply that an external
side effect was undone.

From the checkout, with the project importable in the active Python environment,
run `python -m pytest tests/test_edit_history.py tests/test_serialization.py -q`.
The history tests include a real child process that writes a file once; recording,
undoing and redoing the node's deletion leave that file unchanged.
