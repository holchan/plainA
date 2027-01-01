# Select events and explicitly trigger a node

`plaina.events` reads bounded change hints, selects them and offers one synchronous
explicit tick. Opening, editing and current-value evaluation submit no work.
A caller can explicitly retain one observation, or supply selected sources and
exact authorized commands to Tick.
There is no polling loop, background process or automatic continuation.

## Run the example

Use Python 3.13+ with an installed wheel containing `plaina.events`, the runtime,
Text and File modules. From the repository root:

```powershell
python examples/events.py ./scratch-events
python examples/events.py ./scratch-events --edit alpha
python examples/events.py ./scratch-events --tick p1
python examples/events.py ./scratch-events --tick p1
python examples/events.py ./scratch-events --edit beta
python examples/events.py ./scratch-events --tick p2
```

The first two commands create no `output.txt`. The next two leave exactly one
`alpha` line. Editing beta adds no line; the final explicit tick appends beta.
Each command starts a fresh process. A new occurrence requires a caller-chosen
identity and a matching current hint. A tick without one may only advance the
cursor. A receipt acknowledges submission; inspect the referenced execution and
read its saved output to establish the outcome.

The example creates ordinary Text, Output, Select, Match, Project, Inspector and
Tick instances through public commands. Opening their definitions shows the
actual Python entrypoints, retained source capture/digest, installed wheel hash,
ports, effect declaration and state schema. Output writes to a local file.
Tick calls the trigger library and submits targets as separate root executions.
Composition descendant budgets do not cover these submissions; the adapter
applies its own bounds.

## Selection and current truth

`match(event, selector)`, `project(event, fields)` and `select(batch, selector)`
are pure functions. A selector has unique exact `refs` and `kinds`, both nonempty.
There is no wildcard, executable predicate or implicit target discovery.
Projection accepts unique names from `ref`, `revision`, `kind`, `command_id` and
returns detached raw values. Recovery hints may have `command_id=null`.
Selection preserves raw hint order, duplicates, cursor and reset flag; it never
fabricates an occurrence or rewrites the input.

`event_definition(code, operation)` declares `select`, `match`, `project`,
`inspect`, `changes` or `tick` using the ordinary `execute(context, inputs) -> outputs` ABI.
Value inputs and `value` outputs declare the same tagged JSON type. For example,
Project can select all four hint fields and connect its `value` to Match's
`event` through an ordinary current-value binding. Evaluation resolves that
connection without submitting work. The three pure leaves return a
JSON Value on `value`. Inspector declares `read/local_read`, accepts `ref`, and
returns the public snapshot without evaluating the inspected producer. Tick
has an explicit `run` action and JSON `request` input. Its conservative effects
are `local_read`, `local_commit`, `inference`; only those closed runtime effect
kinds are supported. Installed event source must match the retained declaration
digest, and the runtime enforces its installed artifact binding.

New Select, Match, Project and Inspector declarations append a `run` input
action (cardinality one, null schema) after their existing value ports. Submit
`execution.submit` to that action to retain just that operation's exact result
and consumed input observations. Select/Match/Project stay pure; Inspector stays
`read/local_read`. Their defaults and empty state are unchanged. A capture does
not tick, claim work, advance a cursor, submit a connected consumer or execute
the inspected object. A connected explicit sink still needs its own authorized
submission. The capture's own closure and execution records are legitimate new
workspace observations.

Persisted value-only declarations keep their original ports and still preview.
Submitting `run` to one returns `missing_port`. To enable capture, publish an
additive declaration and explicitly adopt it with `graph.edit`, using the current
graph revision. Adoption preserves the instance and its compatible state; it
does not rewrite historical definitions or saved observations.

## Compose Changes with Select

Changes has empty state, `read` behavior, `local_read` effects, a `run` action,
one required tagged JSON `request`, and the same tagged JSON `value` output as
Select. The request contains exactly `cursor` and `limit`:

```python
request_value = {"kind": "json", "value": {"cursor": None, "limit": 32}}
# A successful value output (inside the runtime's Observation envelope):
result_value = {"kind": "json", "value": {
    "changes": [{"ref": {"workspace": "workspace-example", "object": "text-example"},
                 "revision": "state-example", "kind": "state", "command_id": "edit-1"}],
    "cursor": "workspace-example:42", "reset": False,
}}
```

`cursor` is null or a nonempty string of at most 256 characters. `limit` is a
built-in Python integer from 1 through `MAX_BATCH` (64); booleans and floats,
including `1.0`, are refused. Missing/extra fields, invalid selections and
oversized JSON fail before any `runtime.changes` call. Each valid read delegates
once with the supplied cursor and limit. Responses must have exactly `changes`,
`cursor` and `reset`, valid raw hints, no more hints than requested, and at most
262144 encoded JSON bytes. Malformed or oversized boundary responses and runtime
failures remain visible errors; they never become successful empty batches.

Using retained event `code` as in the example setup, publish Changes and Select
with `event_definition(code, "changes")` and `event_definition(code, "select")`.
Place them in the same composition with these settings and binding (the
`*_definition` values are published `{ref, revision}` references):

```python
edits = [
    {"kind": "add", "child": {
        "key": "changes", "definition": changes_definition,
        "settings": {"request": request_value},
    }},
    {"kind": "add", "child": {
        "key": "select", "definition": select_definition,
        "settings": {"selector": {"kind": "json", "value": {
            "refs": [text_ref], "kinds": ["state"],
        }}},
    }},
    {"kind": "connect", "binding": {
        "source": {"child": "changes", "port": "value"},
        "target": {"child": "select", "port": "batch"},
        "order": 0, "read": "current",
    }},
]
```

Apply `edits` with the ordinary `graph.edit` command and the composition's current
graph revision. Evaluating Select now resolves a fresh Changes page through the
binding. Evaluation creates no execution, workspace commit or delivery and does
not advance a Tick checkpoint. Publishing/placing nodes remain ordinary workspace
edits. The direct equivalent is `changes(runtime, {"cursor": cursor, "limit": 32})`
followed by `select(batch, selector)`.

The caller owns cursor progression. Pass the returned cursor to read the next
page; reuse an earlier cursor to read that range again. Empty pages are valid.
Selection preserves the page cursor even when it removes every hint, so advance
using the returned cursor rather than a selected hint's position. Changes stores
no cursor, dedupe ledger, observation state or subscription.

Foreign, malformed and future cursor strings within the string bound reach
Runtime unchanged and retain its empty reset response with the current cursor.
Changes and Select preserve `reset`, order, duplicates and nullable `command_id`
even if a boundary returns reset with hints. They synthesize no work and inspect
no selected objects. A caller handles reset explicitly, for example by separately
inspecting current objects and choosing a new observation baseline. Hints identify
possible changes; their revisions are historical observations, not proof of
current truth or authorization to execute anything.

An explicit `execution.submit` to Changes' `run` with a caller-chosen identity
saves that occurrence's batch. Later edits, close/reopen and replay of the same
command preserve the saved observation; a fresh read can see later hints. The
explicit reader itself legitimately adds closure and execution hints, including
its accepted/running records before the read and its terminal record afterward.
Those hints remain in the stream. Explicit capture does not tick or deliver work.

## Retain a filtered batch and reopen it

After publishing the Changes and Select definitions above, apply `edits` and
retain the selected page through Select's ordinary action. Here `runtime` is an
open workspace host, `composition_ref` is the composition containing the nodes,
and `workspace_path` is its directory:

```python
from plaina.runtime import open_workspace

placed = runtime.invoke({"id": "place-filtered-reader", "op": "graph.edit", "args": {
    "composition": composition_ref,
    "expected_revision": runtime.inspect(composition_ref)["body"]["graph_revision"],
    "edits": edits,
}})
assert placed["disposition"] == "accepted", placed
selected_instance = placed["refs"]["select"]
command = {"id": "retain-filtered-page-1", "op": "execution.submit", "args": {
    "target": {"node": selected_instance, "port": "run"},
    "expected_definition": runtime.inspect(selected_instance)["body"]["definition"]["revision"],
    "inputs": {}, "parent": None,
}}
receipt = runtime.invoke(command)
assert receipt["disposition"] == "accepted", receipt
execution = receipt["refs"]["execution"]
assert runtime.inspect(execution)["body"]["status"] == "succeeded"
saved = runtime.read({"kind": "execution_output", "execution": execution, "port": "value"})
assert saved["value"]["kind"] == "json"
assert all(hint["ref"] == text_ref and hint["kind"] == "state"
           for hint in saved["value"]["value"]["changes"])
consumed = runtime.inspect(execution)["body"]["inputs"]["batch"]
runtime.close()

with open_workspace(workspace_path) as reopened:
    assert reopened.invoke(command) == receipt  # Replay creates no new read or occurrence.
    assert reopened.read({"kind": "execution_output", "execution": execution,
                          "port": "value"}) == saved
    assert reopened.inspect(execution)["body"]["inputs"]["batch"] == consumed
```

Raw Changes returns an unfiltered hint page. This retained derived observation
contains only the selected raw hints, preserving their duplicates, order, cursor
and reset flag. Its saved input retains the original page and ordinary source
evidence. Hint revisions do not become current object authority. Later producer
state edits affect new previews and fresh command IDs; the original inputs and
outputs stay unchanged. Inspector's current preview observes the target now;
an Inspector `run` saves the exact snapshot read on that occurrence, including
its revision and body. Neither observation authorizes delivery: explicit Tick
separately checks current objects and submits only caller-authored commands.

Wrong tagged inputs and missing required inputs are refused before admission.
Well-typed invalid selectors, duplicate projection fields, malformed/oversized
batches and missing inspected references can instead produce an accepted
execution marked `failed` with no outputs. Inspect that execution, correct the
producer state or inputs, and use a fresh command ID to capture again. Replaying
the old ID returns its original receipt and preserves its failure evidence.

## Explicit Tick

The tick request is:

```python
request = {
    "selector": {"refs": [text_ref], "kinds": ["state"]},
    "authorizations": [{
        "source": text_ref,
        "command": {
            "id": "output-occurrence-1",
            "op": "execution.submit",
            "args": {
                "target": {"node": output_ref, "port": "run"},
                "expected_definition": output_definition_revision,
                "inputs": {}, "parent": None,
            },
        },
    }],
    "bounds": {"milliseconds": 30000},
}
```

The same implementation can be called directly as
`tick(runtime, owner_ref, selector, authorizations, bounds=...)`. The owner must
have `STATE_SCHEMA` and `initial_state()` in its declared state cell.
Use the Tick instance as its owner when executing through a node.

A tick first checks runtime interface compatibility and required commands,
calls `changes(cursor, limit)` once, then reinspects selected refs. State
and graph hints compare against their corresponding cell revisions, rather than
the general object revision. Stale hints cannot authorize a submission. Before
each fresh submission, the adapter reinspects the source and target definition.
A source changed since inspection is ignored; a changed target definition
refuses with `conflict`. The runtime validates action ports and submission
inputs. These separate reads do not make source checking and target execution
an atomic transaction. Runtime input resolution still reads at consumption.

Reset reinspects **all** selected refs and records the returned cursor without
submitting anything, even if the reset response carries hints. Absent or
truncated hints never mean a known source, attempt or effect disappeared.
Observations merge into the owner cell; the adapter does not infer deletions,
historical replay obligations or durable wake delivery from the hint stream.

## State, dedupe and failure windows

The caller owns one version-1 cell containing `cursor`, bounded `observed`
reference/revision stamps and a `commands` map. A command record contains its
full-command SHA256 fingerprint, status and nullable receipt. IDs come from
the caller, never from event order, cursor or a guessed occurrence count.
Changing the contents of an existing identity gives `command_conflict`.

Every command key is a nonempty strict-Unicode identity. The 256-character hint
field bound does not apply to command identities; the whole cell must still fit
within 64 KiB. Fingerprints remain 64 lowercase hexadecimal characters. At each
owner-cell read and before every state publication, Tick checks **all** entries,
including IDs absent from the current authorizations:

- `pending` requires `receipt=null`.
- `accepted` and `rejected` require a valid public `Receipt`, with `command_id`
  exactly equal to the enclosing command key and `disposition` exactly equal to
  the entry's status.
- Receipt rules still apply: an accepted receipt has `error=null` and valid
  reference values; a rejected receipt has a valid nonnull public Error and an
  empty `refs` map. Missing, empty or malformed receipts cannot settle an entry.

An inconsistent ledger raises `invalid_state` with the fixed message
`Trigger command ledger is inconsistent; inspect and correct the owner state`.
No command IDs, receipt payloads or diagnostic paths appear in that error.
On the initial owner inspection, this refusal precedes changes retrieval, cursor
or observation publication and target submission. Tick neither repairs nor
discards evidence. A later read also refuses contradictions introduced while a
tick is running; earlier committed observations or effects remain evidence.
Malformed fresh invocation acknowledgements still leave the reservation pending
and produce `dispatch_unknown`.

This tightens compatibility for malformed retained cells without changing the
version-1 schema, ports or direct helper APIs. Existing consistent ledgers retain
their behavior. Structural consistency does not authenticate caller-supplied
receipts against another authority or prove that an external effect completed.

Each fresh attempt crosses these separate commits. Compare-and-set (CAS)
requires the state revision read by the caller to still be current:

1. CAS the cursor and merged observations. This records inspection only.
2. CAS a `pending` command fingerprint before calling `invoke`.
3. Invoke the exact authorized `execution.submit` command once.
4. Validate that the receipt names the submitted command, then CAS its
   accepted/rejected receipt into the same cell.

A CAS conflict stops; there is no blind overwrite or internal retry. Accepted,
rejected and pending IDs all fence later tick submissions, including duplicate
or reordered hints. Accepted does not mean the target succeeded. Another owner
cell is another dedupe scope; this is not a global or remote exactly-once claim.
Callers must preserve the cell and identities across reopen. The ledger never
silently evicts entries. Do not clear it to retry an unknown effect.

### Inspect, correct and retry

The host owns repair. First inspect the owner cell, actual command receipts,
referenced execution records, saved outputs and the sink. Retain the original
evidence. For example, suppose the host has independently recovered a valid
accepted `confirmed_receipt` for `settled_id`, and inspection established that
only that entry's stored receipt/status is contradictory:

```python
from plaina.api import detached, validate_record
from plaina.events import tick

snapshot = runtime.inspect(owner_ref)
corrected = detached(snapshot["body"]["state"])
validate_record("Receipt", confirmed_receipt)
assert confirmed_receipt["command_id"] == settled_id
assert confirmed_receipt["disposition"] == "accepted"
execution = runtime.inspect(confirmed_receipt["refs"]["execution"])
# Inspect execution["body"], read its saved output if succeeded, and check the
# actual sink before deciding what evidence the host can retain.
corrected["commands"][settled_id]["status"] = "accepted"
corrected["commands"][settled_id]["receipt"] = detached(confirmed_receipt)
repair = runtime.invoke({"id": "correct-tick-cell-1", "op": "state.compare_set", "args": {
    "instance": owner_ref,
    "expected_revision": snapshot["body"]["state_revision"],
    "value": corrected,
}})
assert repair["disposition"] == "accepted", repair
result = tick(runtime, owner_ref, selector, authorizations,
              bounds={"milliseconds": 30000})
```

Preserve every valid command identity and fingerprint. Correct every inconsistent
entry; an unrelated later entry still blocks the next tick. Leave genuinely
unresolved pending records pending. The revision check prevents overwriting a
concurrent owner edit; inspect again after a conflict. Repair itself submits no
target. A separate tick can observe again, but pending and corrected settled IDs
remain fenced. A deliberately authorized fresh ID requires a fresh eligible
source hint to dispatch. An empty command key is itself invalid and cannot be
made valid while preserving that key; it requires an explicit host decision.

An explicit Tick `run` may be accepted before it inspects the cell. A contradictory
ledger at its initial owner inspection raises the public `DispatchRefused`
subclass of `ApiError`: the accepted outer occurrence is retained as `failed`,
`not_dispatched`, with null outputs and the fixed `invalid_state` error above.
Only its ordinary closure, execution and receipt evidence can be added; the owner
cell and target effects stay unchanged. Inspect that occurrence, repair the owner
cell and choose a fresh outer Tick command ID. Replaying the old outer command
keeps its original receipt and failure evidence; saved successful observations
remain readable after repair and reopen.

Only the initial ledger validation establishes this definite refusal. If a later
owner read or publication finds a contradiction after a cursor update or possible
target dispatch, it remains an ordinary `ApiError`; an effectful outer occurrence
retains `interrupted/dispatch_unknown` with null outputs. The direct helper still
reports the fixed `invalid_state` ledger error. Earlier commits and effects are
not rolled back. Inspect owner state, canonical receipts, executions and the sink
before deciding what happened; an outer unknown error alone is not proof of
target admission or completion.

Crash windows remain visible:

- After cursor commit but before pending: an opportunity may be lost. There is
  no durable schedule; inspect current truth and deliberately authorize any
  further occurrence. Cursor advancement never proves work was submitted.
- After pending but before/while invoking: the command may be unsubmitted,
  accepted, completed, or unknown. Reopen and later ticks do not retry it.
- After invoke but before receipt commit: the target may already have acted.
  A lost, invalid or mismatched acknowledgement leaves pending and returns
  `dispatch_unknown`; inspect actual executions and the sink before any retry.
  A valid receipt naming a different command cannot settle this attempt.
- After receipt commit: a later deadline/error can still interrupt the outer
  tick. The persisted command record and target execution remain authoritative.

To demonstrate the post-effect crash on a fresh scratch workspace:

```powershell
python examples/events.py ./scratch-events-crash --edit before-crash
python examples/events.py ./scratch-events-crash --tick c1 --crash
python examples/events.py ./scratch-events-crash
```

The crash command exits 23 after flushing one sink line. Reopening prints a
pending command and adds no line. The runtime marks unfinished executions
interrupted/unknown. Use `inspect`, bounded `changes`, and
`read(execution_output)` for succeeded executions to reconcile with independently
observed effects. Pending records have no execution reference until an
acknowledgement is saved. Automatic resume and atomic schedule/wake are not
supported; an unknown consequence cannot be retried automatically with safety.

## Bounds and recursion

| Bound | Default | Ceiling |
| --- | ---: | ---: |
| Change hints per tick | 64 | 64 |
| Authorized commands per tick | 16 | 32 |
| Cumulative encoded JSON bytes | 262,144 | 1,048,576 |
| Admission deadline, milliseconds | 1,000 | 30,000 |
| Synchronous nested tick depth | 1 | 4 |

The example chooses 30 seconds to allow durable disk writes. Bounds must be
positive integers. Pure selection separately limits batches to 64 hints and
262,144 encoded bytes. The cell has at most 64 observed refs, 128 command records
and 65,536 encoded bytes; capacity exhaustion is an explicit refusal.

Malformed selectors, hints, projection fields, authorizations and bounds use
the public `invalid_selection` error category with a message describing the
invalid input. Capacity errors use `size_limit`; admission timeouts use
`deadline`. Pure-node failures do not change state or submit work. Explicit
execution failures may be reported by the runtime as `dispatch_unknown` once
the leaf has started; inspect the saved execution and owner cell to recover.

Byte accounting includes requests and boundary results; it cannot prevent an
untrusted boundary from allocating an oversized response before returning it.
Time checks stop new admission between synchronous calls. Already dispatched
Python, filesystem or inference work cannot be forcibly interrupted. There is
no hard wall-time, Python sandbox or descendant-wide budget claim.

Selected refs must exclude the owner, active ancestor owners and every authorized
target. A target may not be an active owner. Reentering the same owner refuses;
the foreground depth guard also bounds cross-owner synchronous recursion.
The guard is shared by the installed library and captured leaves. Future
explicit calls are separate occurrences; these protections are not a durable
cross-process cycle detector. Ordinary runtime action graphs retain their own
acyclic declaration checks.

## Run the tests

From the repository root, with plainA and pytest installed:

```powershell
python -m pytest tests/test_event_capture.py tests/test_events.py tests/test_definitions.py -q
```

The tests count target calls under duplicate, reordered, stale and reset hints;
check bounds, state conflicts and public error records; and evaluate connected
event nodes through the installed runtime. Real file checks cover a failed sink
and injected mismatched receipts. A subprocess exits after a sink write to check
pending state and reopen without replay. The tests do not call a live inference
provider. Changes tests also compare complete persisted records and a real sink
sentinel across repeated evaluation, traverse ordered pages, check cursor reuse
and reset, count real boundary calls, and reopen/replay a saved explicit batch.
Capture tests retain exact derived results and inspected state, distinguish
refusal from failed accepted executions, recover through state edits, and adopt
a legacy value-only declaration explicitly. They check SQL records and real
sink bytes across previews, capture, close/reopen and command replay.
Stored-receipt tests persist contradictory cells through public revision-checked
CAS using real sink receipts and fingerprints, compare every SQLite row and sink
byte across repeated refusal and reopen, account for outer Tick evidence, and
exercise explicit host repair without replaying pending or settled targets.

Automatic scheduling, durable wake delivery, streaming, external writes,
interrupt/resume, multi-owner transactions and cross-owner draft clearing are
not supported.
