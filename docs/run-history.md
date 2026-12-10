# Query execution history

`plaina.run_history.RunHistory` exports read-only JSON-compatible summaries from
an already open `Workspace`. Use it with the workspace owned by your foreground
`Runtime`:

```python
import json
from plaina.run_history import RunHistory
from plaina.runtime import open_workspace

with open_workspace("./scratch-graph") as runtime:
    history = RunHistory(runtime.workspace)
    page = history.page(limit=25)
    print(json.dumps(page, allow_nan=False))
    while page["next_cursor"] is not None:
        page = history.page(limit=25, cursor=page["next_cursor"])
        print(json.dumps(page, allow_nan=False))
```

This example queries whatever executions already exist. An empty workspace
returns no records. Creating nodes, editing, previews and autosave do not create
history entries. The adapter never invokes a node, retries a command, recovers a
host, creates tables, maintains a cache or closes its borrowed workspace. Each
query uses a short SQLite read transaction with writes disabled on its connection.
The caller owns opening and closing the host. Opening through `open_workspace`
can itself interrupt unfinished executions under the runtime's recovery rules;
the history adapter only observes those published facts.

## Python API

| Call | Result |
| --- | --- |
| `RunHistory(workspace)` | Borrow an actual open `plaina.workspace.Workspace`. |
| `page(limit=100, cursor=None, status=None, target=None, parent=None, target_port=None)` | `{records, next_cursor, through}`; at most 1,000 records, newest creation first. |
| `get(execution)` | One current summary for an execution Ref. |
| `receipt(command_id)` | One persisted command receipt summary, or `None` if absent. |

`status` matches exactly one of `accepted`, `running`, `succeeded`, `failed` or
`interrupted`. `target` is an exact instance Ref (`{workspace, object}`), not a
node name or a port. Roots and child executions each have their own records;
`parent` retains the child's execution/edge/iteration slot. There is no implicit
aggregation of a composition into its children or a “last output” lookup.

For example, `history.page(limit=10, status="failed", target=node_ref)` selects
failed executions on that instance. Continue with both the returned cursor and
the same filters. The page size may change between calls.

`target_port` selects the exact captured action input name. Omitted or `None`
leaves ports unrestricted. A selection must be a nonempty built-in Python `str`
containing strict Unicode, within the existing JSON codec byte limit. Matching
is case-sensitive and literal: there is no trimming, Unicode normalization,
substring search or wildcard interpretation. For example, `"run"`, `"Run"` and
`" run.%_雪🚀 "` are distinct names. Unknown valid names return an empty page.

```python
# Find this action across all instances, or restrict it to one instance.
all_sends = history.page(target_port="send")
failed_sends = history.page(target=node_ref, target_port="send", status="failed")
```

Selection reads immutable execution targets, without consulting the current
declaration. After `graph.edit` adopts a definition that renames or removes an
action input, the old name still selects its original occurrences and captured
definition revisions. New occurrences of the replacement action stay distinct.

`parent` selects captured execution relationships:

- Omitted or `None`: all executions, including roots and children.
- `"root"`: only executions whose captured parent is `null`.
- An execution Ref: only that occurrence's direct children.

For example, browse top-level runs and then open one occurrence:

```python
roots = history.page(limit=10, parent="root")
if roots["records"]:
    execution = roots["records"][0]["ref"]
    children = history.page(limit=10, parent=execution)
    if children["next_cursor"] is not None:
        children = history.page(limit=10, parent=execution,
                                cursor=children["next_cursor"])
```

Pass a child's execution Ref as `parent` to open its own direct children.
Siblings, grandchildren and other root occurrences are excluded. Repeat body
occurrences keep their distinct captured edge/iteration slots, even when they
target the same node. `history.page(parent=execution, status="failed",
target=node_ref)` combines all three filters with AND. A parent's status never
determines a child's status; a failed repeat can have successful body executions.

Port selection combines with status, instance and parent using AND. A composition
can route to both `"send"` and `"cancel"` on the same child instance; each child
occurrence keeps its own target, parent slot, receipt and outcome:

```python
root_sends = history.page(parent="root", target_port="send")
children = history.page(parent=execution, target=child_node_ref,
                        target_port="send", status="succeeded", limit=10)
if children["next_cursor"] is not None:
    children = history.page(parent=execution, target=child_node_ref,
                            target_port="send", status="succeeded", limit=25,
                            cursor=children["next_cursor"])
```

A failed `"cancel"` occurrence or enclosing composition does not make a
`"send"` occurrence failed. Root selection excludes children, and an execution
Ref selects only that occurrence's direct children, including repeated routes
to the same port with distinct edge/iteration slots.

`get` takes the execution Ref returned by `execution.submit` in
`receipt["refs"]["execution"]`. Its record shape is the same as a page entry.
The adapter returns detached dictionaries/lists; changing them does not change
the workspace.

## Records and evidence

Each execution summary contains:

| Field | Meaning |
| --- | --- |
| `execution_id`, `ref` | Original persisted execution object ID and workspace Ref. |
| `revision` | Immutable revision of the execution observation being shown. |
| `command_id` | Command that accepted this occurrence; an idempotent retry retains it. |
| `target`, `definition`, `parent` | Captured target port, definition revision and nullable child slot. |
| `status`, `dispatch`, `error_code` | Published execution state, effect observation and nullable error category. |
| `created_sequence`, `observed_sequence` | First and selected execution event sequences in this workspace. |
| `receipt` | Persisted acceptance receipt summary, or `null` if absent. |
| `timings` | `accepted_at`, `started_at`, `finished_at`, `duration_ms`, all currently `null`. |

Receipt summaries contain `command_id`, `disposition`, `refs`, `cursor` and
nullable `error_code`. `receipt(command_id)` also works for persisted rejected
commands and edits. A rejection before execution acceptance has no execution
record. Commands rejected before durable registration need not have persisted
receipts; absence does not prove rejection, success or absence of an attempt.

An `accepted` receipt acknowledges local durable acceptance. The same execution
can still be running, failed or interrupted. In particular,
`status="interrupted"`, `dispatch="unknown"`, `error_code="dispatch_unknown"`
preserves a possible effect after a crash; it is not a successful or definitely
failed external effect. Querying or reopening does not replay it.

The current runtime records no wall-clock execution timestamps or elapsed
durations. Event sequences establish order, not time. Admission deadlines are
process-local monotonic limits and cannot establish start time or duration.
The adapter therefore leaves all timing fields unknown. It does not derive
token usage, cost, CPU time or throughput from command proposals or counts.

Input/output values, retained source bytes, error messages and closure bodies
are excluded from these exports. For detailed original execution observations,
use `runtime.inspect(ref)` or the runtime's saved-output reader deliberately.
Metadata and references are exported as recorded; this API does not redact
arbitrary text stored in identifiers.

## Pagination, errors and limits

The first page captures the current committed event sequence as `through`.
Continuation uses immutable execution revisions at that boundary, ordered by
their unique first event sequence descending. New runs cannot enter an existing
traversal, and later completions or reopen recovery cannot change its selected
statuses. `get` and a fresh page observe current committed state. Receipts are
immutable acceptance facts published with execution acceptance.

`next_cursor` is `null` at the end. Otherwise it is a JSON-compatible versioned
dictionary tied to the workspace, event boundary and filters. Pass it back
unchanged; it can survive host reopen while that history remains available.
Cursor versions preserve their original selection contracts:

- Version 1: `parent=None` and `target_port=None`; no parent or port field.
- Version 2: a root/direct-child parent selection with unrestricted ports;
  includes the parent field.
- Version 3: a non-null `target_port`; includes the port and an explicit parent
  field, even when parent is `None`.

Every version includes workspace, boundary and position sequences, status and
target. Existing version-1/version-2 cursors continue with unrestricted ports;
adding a non-null port selection is refused. Version 3 requires all fields and
exactly matching port/status/target/parent selections. Changing only a cursor's
version, dropping required fields, adding fields or using invalid sequences is
refused. Foreign or future continuations also fail visibly. Only page size may
change during continuation. Start without a cursor to change selections or see
later occurrences and settled revisions. A refused request does not consume or
modify a saved cursor: correct the arguments and reuse the original cursor, or
start a fresh valid traversal.
It is a continuation position, not a permission token. `through` uses the
workspace's `workspace-id:sequence` representation for correlation.

Invalid limits, statuses, malformed/foreign/future cursors or changed filters
raise `plaina.api.ApiError` with `invalid_selection`. Foreign Refs and missing
or non-execution Refs passed to `get` raise `missing_reference`. An exact target
Ref with no executions returns an empty page. A closed workspace raises
`interrupted`; storage failures propagate instead of becoming empty success.

Malformed port selections raise sanitized `invalid_selection` without echoing
the supplied value; text exceeding the strict codec bound raises `size_limit`.
These validations run before SQL. A successful, empty or refused history read
does not submit work, retry effects, load leaf code or change dispatch evidence.

Malformed parent selectors (including strings other than `"root"` and malformed
Refs) raise `invalid_selection` with a sanitized message. Foreign, missing or
wrong-kind parent Refs raise `missing_reference`. A real execution with no
children returns an empty successful page. Parent validation checks identity and
kind without loading the execution's retained inputs, outputs or closure.

Pages bound returned record count and project metadata in SQLite without
loading retained inputs/outputs into Python. This is not a fixed byte or query
latency guarantee: metadata length varies and selecting/filtering revisions
can scan the existing event history. No new index or execution database is
created. The adapter relies on the existing workspace events, revisions and
receipts schema; it supplies no HTTP route, browser dashboard, retention,
telemetry collector or background continuation.

Run its behavioral checks with `python -m pytest tests/test_run_history.py -q`.
They use real persisted runtime operations and FileStore captures, host reopen,
concurrent acceptance/completion boundaries and an actual child-process crash.
Root/direct-child checks include nested repeats, distinct iteration slots,
version-1/version-2 cursor compatibility, exact action ports on multi-action
instances, composition routes, port/parent-filtered continuation across completion
and reopen, declaration adoption, SQL payload projection, unchanged database dumps
and effect sentinels. This Python API does not add browser port filtering.
