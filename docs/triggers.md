# Caller-driven trigger planning

`plaina.triggers` turns a supplied clock reading, selected event hints, manual
requests and caller-owned state into a deterministic plan. It does not start a
timer, poll, subscribe, create a thread, save state or run the planned work.
Applications decide when to call the planner and own delivery.

## Compose a proposed plan

`trigger_definition(code)` declares an ordinary pure leaf with empty instance
state, no effects, a `run` input action of type null, a required `request` input
value and a `value` output. `code` is the usual retained `Code` record: capture
reference, source SHA256 and installed artifact SHA256. The factory selects
`execute_plan`; public `definition.put` and the existing `load_leaf` boundary
validate and load the retained source. Publishing a definition does not execute
it. Existing direct planner/checkpoint APIs and declarations retain their meaning.

The request port takes exactly a tagged JSON object. For example:

```json
{"kind":"json","value":{
  "triggers":[{"kind":"interval","id":"a-clock","scope":"s",
    "every":{"numerator":2,"denominator":4},
    "start":{"numerator":2,"denominator":6},"missed":"coalesce"}],
  "now":{"numerator":1,"denominator":3},
  "event_batch":{"changes":[],"cursor":"cursor-1","reset":false},
  "state":{"version":1,"claimed":[],"cancelled":[],"interval_through":[]},
  "manual_requests":[],"max_occurrences":1024
}}
```

All six request fields are required; extra fields are rejected. `triggers` is an
array of strict records, with these exact fields:

| `kind` | Required fields |
| --- | --- |
| `manual` | `kind`, `id`, `scope` |
| `interval` | `kind`, `id`, `scope`, `every`, `start`, `missed` |
| `event` | `kind`, `id`, `scope`, `selector` |

Scope/ID pairs must be unique. `selector` and `event_batch` use the existing
strict public event contracts. `manual_requests` is an array of
`[scope, trigger_id, request_id]` triples. The version-1 `state` object must pass
the checkpoint codec and `State` validation; malformed checkpoints never become
empty state. Even cancelled definitions and unused requests must be valid.

`now`, `start` and `every` accept built-in JSON integers or exact
`{"numerator": integer, "denominator": positive_integer}` objects. Booleans,
floats, extra rational fields and nonpositive denominators are rejected. Values
convert directly to `Fraction`; `now`/`start` must be nonnegative and `every`
positive. The output always reduces rational scheduled times, including integers
as denominator 1. The same bounds apply: 256 definitions, 64 event hints, 1024
manual request triples and `max_occurrences` from 1 through 1024.

The example produces this exact tagged result:

```json
{"kind":"json","value":{
  "occurrences":[{
    "id":"bfd1a9062cc44628e6b5920910a7ff070fb02e5646a765efabb5b74dee366ed1",
    "scope":"s","trigger_id":"a-clock","kind":"interval",
    "cause":"slot:0@1/3","scheduled_at":{"numerator":1,"denominator":3},
    "interval_slot":0,"event":null
  }],"skipped_through":[]
}}
```

The result has exactly `occurrences` and `skipped_through`. Each occurrence has
exactly the eight fields shown. Manual and event times/slots are null; `event`
is null except for selected-event occurrences, which retain the exact detached
hint. Skips are ordered `[scope, trigger_id, slot]` triples. Output order and
identity are those of `due`, including duplicate-hint collapse, reset,
cancellation and all/coalesce/skip policy. `max_occurrences` is the planner's
existing proposal window; codec or observation overflow refuses the whole
result rather than returning a smaller successful plan.

For a planner-to-JSON-consumer composition, publish `trigger_definition(code)`,
`node_library.node_definition(data_code, "select")` and
`node_library.node_definition(data_code, "encode_json")` with `definition.put`.
Here `code` captures `plaina.triggers` bytes and `data_code` captures
`plaina.node_library` bytes; obtain each with ordinary `file.reference` and
`source.capture` calls, the source digest and `runtime.describe()`'s artifact
digest. Place the three definitions with a revision-checked `graph.edit`:

```python
# root is an existing composition; these are published DefinitionRef records.
# request is the untagged six-field object above.
edits = [
    {"kind": "add", "child": {"key": "plan", "definition": plan_definition,
        "settings": {"request": {"kind": "json", "value": request}}}},
    {"kind": "add", "child": {"key": "select", "definition": select_definition,
        "settings": {"path": {"kind": "json", "value": ["occurrences"]}}}},
    {"kind": "add", "child": {"key": "encode", "definition": encode_definition,
        "settings": {}}},
]
for source, target in [("plan", "select"), ("select", "encode")]:
    edits.append({"kind": "connect", "binding": {
        "source": {"child": source, "port": "value"},
        "target": {"child": target, "port": "input"},
        "order": 0, "read": "current"}})
receipt = runtime.invoke({"id": "compose-plan", "op": "graph.edit", "args": {
    "composition": root,
    "expected_revision": runtime.inspect(root)["body"]["graph_revision"],
    "edits": edits}})
assert receipt["error"] is None, receipt
nodes = receipt["refs"]
preview = runtime.evaluate({"node": nodes["encode"], "port": "value"})
assert "error" not in preview, preview
# preview["value"] is tagged text containing the occurrence array's JSON.
```

Publication, placement, connections and repeated current evaluation create no
execution records and deliver no proposed occurrence. To retain a proposal,
explicitly submit the planner action and read its saved output:

```python
from plaina.runtime import open_workspace

command = {"id": "capture-plan-1", "op": "execution.submit", "args": {
    "target": {"node": nodes["plan"], "port": "run"},
    "expected_definition": runtime.inspect(nodes["plan"])["body"]["definition"]["revision"],
    "inputs": {}, "parent": None}}
receipt = runtime.invoke(command)
assert receipt["error"] is None, receipt
execution = receipt["refs"]["execution"]
assert runtime.inspect(execution)["body"]["status"] == "succeeded"
read = {"kind": "execution_output", "execution": execution, "port": "value"}
saved_plan = runtime.read(read)
consumed_request = runtime.inspect(execution)["body"]["inputs"]["request"]
runtime.close()  # End the foreground host before reopening the same workspace.
with open_workspace(workspace_path) as reopened:
    assert reopened.read(read) == saved_plan
    assert reopened.inspect(execution)["body"]["inputs"]["request"] == consumed_request
    assert reopened.invoke(command) == receipt
```

The explicit planner occurrence legitimately persists its proposed output,
consumed request, definition/source evidence and receipt. It does not claim the
proposals, adopt a checkpoint or dispatch delivery. Replaying the accepted
command returns its original receipt without creating another occurrence.
For an editable request producer, connect its tagged object output to `request`;
publish its changed definition and use `graph.edit`'s `adopt` edit with the
current graph revision. Current evaluation and a new explicit capture consume
the new request; old saved inputs and outputs remain unchanged after reopen.
Use the exact request port schema for a connected producer, since graph
connections require identical declared schemas.

The complete request is validated and detached before one `due` call. No clock,
file polling, change fetching, claim or delivery runs inside the planner leaf,
and it manufactures no next checkpoint. The caller may explicitly claim with
the direct API and supply that resulting checkpoint in a later request. Only
that supplied state suppresses claimed/cancelled proposals.

Requests/results use the existing bounded JSON codec (1 MiB, 64 container levels,
100,000 values) plus checkpoint/event budgets and Runtime's observation and
cumulative retention limits. Refusals expose payload-free public errors:
`invalid_selection` for invalid planner requests and `size_limit` for codec
budgets. Runtime can reject malformed tagged envelopes earlier with
`invalid_command` or `invalid_result`. Failed accepted executions retain their
failure and inputs but have no successful plan output. Keep the caller's
checkpoint, correct the request through an ordinary edit, inspect current
evaluation, then submit a new explicit command if a saved result is wanted.
Replaying a failed command preserves that failure; it does not rerun corrected
inputs. None of these recovery steps delivers an occurrence automatically.

## Compose a proposed checkpoint

`trigger_claim_definition(code)` declares a separate ordinary pure leaf using
retained `plaina.triggers` source. It selects `execute_claim`, with empty instance
state, `effects=[]`, one null-schema `run` action, one required tagged JSON object
`request` input and one generic tagged JSON `value` output. Publication, wiring,
editing and current evaluation submit nothing. Explicitly running this leaf
captures only its own proposal occurrence; value connections do not activate
downstream delivery nodes.

The request envelope has exactly three required fields:

```json
{"kind":"json","value":{
  "plan":{"occurrences":[],"skipped_through":[["s","clock",2]]},
  "state":{"version":1,"claimed":[],"cancelled":[],"interval_through":[]},
  "occurrence_ids":[]
}}
```

`plan` is the complete untagged `execute_plan` result described above. `state`
is a caller-supplied version-1 checkpoint. `occurrence_ids` is either null,
selecting all currently eligible proposals, or an array of unique IDs present
in this plan (at most 1024). An empty array selects no occurrences. Skip progress
still advances as `claim` specifies, except for currently cancelled scope/ID
pairs. The example returns exactly:

```json
{"kind":"json","value":{
  "occurrences":[],
  "state":{"version":1,"claimed":[],"cancelled":[],"interval_through":[["s","clock",2]]}
}}
```

Chosen occurrences retain their complete eight-field wire evidence in planner
order, regardless of selection-array order. The resulting checkpoint sorts its
set fields and progress as the existing `claim` and checkpoint codec specify.
The complete request and observation are strictly validated and detached before
one `claim` call. All occurrences, including unselected or cancelled ones, must
have canonical identities, kind-specific evidence, reduced nonnegative rational
times and canonical order. Intervals must have consistent cause/time/slot
evidence and cadence; skips require unique ordered scope/ID keys without an
overlapping occurrence scope/ID. Invalid fields, duplicate selections, unknown
IDs and inconsistent evidence fail visibly; nothing is reordered, repaired,
truncated or replaced with empty state.

Compose planner `value` into an ordinary `object` node with text key `plan`.
Merge that object with a tagged JSON object containing `state` and
`occurrence_ids`, then connect the merge output to the claim leaf's `request`.
The ordinary `merge` operation always produces an object; declare its output
using the same tagged-object schema as `request` for Runtime's exact-schema
wiring. Connect the claim `value` to ordinary `select` with path `["state"]`,
then `encode_json` to inspect or explicitly capture the checkpoint text. Retain
the library source and publish these leaves through the same public
`definition.put`/`graph.edit` commands used in the planner example. A state-bearing
request producer may read its own ordinary state and return that observation's
sources; changing it with `state.compare_set` changes fresh observations while
saved claim inputs/results remain original evidence.

The supplied checkpoint governs eligibility now: previously claimed manual/event
IDs, stale interval slots and current cancellations remain fenced even for a
saved older plan. Selected eligible interval slots must form a prefix; stale
slots do not block that prefix. This is a **proposal from supplied data**. The
node does not read an authoritative checkpoint, use a clock, adopt Runtime
state, perform compare-and-set, tick, call callbacks, claim a queue or deliver
work. A host must separately read current authoritative state, arrange atomic
adoption with its delivery/outbox record where needed, and reconcile unknown
delivery outcomes. Merely encoding or saving the proposed checkpoint does not
establish atomic delivery.

Both input and complete output use the strict JSON codec limits above, plus
Runtime observation/cumulative limits. The proposed `State` is encoded and
decoded through the checkpoint codec before success. Invalid evidence/checkpoints
report sanitized `invalid_selection`; codec budgets report `size_limit`.
Wrong tagged or missing inputs can fail before admission. A well-typed invalid
request can be accepted as explicit work and then retain status `failed` with
null outputs and its original consumed inputs. Keep the authoritative checkpoint,
correct the request through ordinary public edits, inspect its current error or
value, and submit a fresh command ID to capture recovery. Reopen and accepted
command replay preserve the old result or failure without reevaluation,
new occurrences or effects. Host persistence/restoration is a separate explicit
action; feed a validated adopted checkpoint to a later planner request for dedupe.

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

## Compose cancellation and resume checkpoints

`trigger_state_definition(code)` selects `execute_state` in a retained capture
of `plaina.triggers`. It declares the same ports, empty state/defaults and pure,
effect-free behavior as the planner. The required tagged JSON request has
exactly `state`, `trigger` and `operation`:

```json
{"kind":"json","value":{
  "state":{"version":1,"claimed":["kept"],"cancelled":[["other","clock"]],
    "interval_through":[["s","clock",3]]},
  "trigger":{"id":"clock","scope":"s"},"operation":"cancel"
}}
```

`trigger` has exactly `id` and `scope`, validated through `Manual(id, scope)`;
this identity carrier creates no occurrence. Cancellation uses only `(scope,id)`
across manual, interval and selected-event triggers. `operation` is exactly
`cancel` or `resume`. The output payload is the canonical complete version-1
checkpoint, directly, with no enclosing `state` field. The example adds
`["s","clock"]` after `["other","clock"]`; claimed IDs and interval progress
are preserved. Repeated cancellation is idempotent. Resume removes only the
selected cancellation; resuming an enabled trigger changes nothing. Unicode
identities are exact, without normalization.

The complete Observation, including source evidence, is detached and validated.
Checkpoint codec and `State` limits apply even to a no-op resume, in addition
to unchanged Runtime observation/evaluation budgets. Missing/extra fields,
unknown operations or trigger `kind` fields, duplicate/malformed checkpoints,
invalid identities and exhausted state capacity return payload-free
`invalid_selection`; byte, depth, value or number budget overflow returns
`size_limit`. Refusal returns no partial checkpoint and never substitutes empty
state. A schema-valid request may be accepted as a Run and then fail: inspect
status/error and null outputs, correct the producer, and submit a fresh command
ID. The original failed evidence remains readable.

Run this example from a scratch directory using an installed wheel. It captures
the installed source bytes through real Files, publishes an editable request
producer, and wires `request -> control -> select -> encode`. An empty selection
path preserves the whole checkpoint. Preview creates no execution; the explicit
Run retains a proposal, and the producer edit deliberately supplies it for resume.

<!-- trigger-state-example -->
```python
from copy import deepcopy
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory

from plaina import node_library, triggers
from plaina.runtime import open_workspace

def tagged(value):
    return {"kind": "json", "value": value}

with TemporaryDirectory() as directory, open_workspace(Path(directory)) as runtime:
    def command(identity, op, args):
        receipt = runtime.invoke({"id": identity, "op": op, "args": args})
        assert receipt["disposition"] == "accepted", receipt
        return receipt["refs"]

    root = command("root", "composition.create", {"name": "Trigger control"})["composition"]
    artifact = runtime.describe()["artifact_sha256"]
    assert artifact is not None, "Use an installed wheel"

    def capture(name, source):
        file = command(name + "-file", "file.create", {"owner": root,
            "relative_path": name + ".py", "content": source.decode("utf-8"),
            "encoding": "utf-8", "immutable": True})["file"]
        ref = command(name + "-capture", "source.capture", {"file": file})["capture"]
        return {"source": ref, "sha256": sha256(source).hexdigest(),
                "entrypoint": "execute", "artifact_sha256": artifact}

    control = triggers.trigger_state_definition(capture("triggers", Path(triggers.__file__).read_bytes()))
    library = capture("library", Path(node_library.__file__).read_bytes())
    checkpoint = {"version": 1, "claimed": ["kept"], "cancelled": [["other", "clock"]],
                  "interval_through": [["s", "clock", 3]]}
    request = {"state": deepcopy(checkpoint), "trigger": {"id": "clock", "scope": "s"},
               "operation": "cancel"}
    producer = deepcopy(control)
    producer["ports"] = [deepcopy(control["ports"][2])]
    producer["ports"][0]["type"] = control["ports"][1]["type"]
    producer["state"] = {"schema": {"type": "object", "required": ["request"],
        "additionalProperties": False, "properties": {"request": {"type": "object"}}},
        "initial": {"request": request}}
    producer["implementation"]["code"] = capture("producer", (
        "def execute(context, inputs):\n"
        "    state = context.runtime.read({'kind':'state_current','instance':context.instance})\n"
        "    return {'value': {'value': {'kind':'json','value':state['value']['value']['request']},"
        " 'sources':state['sources']}}\n").encode("utf-8"))
    bodies = {"request": producer, "control": control,
              "select": node_library.node_definition(library, "select"),
              "encode": node_library.node_definition(library, "encode_json")}
    edits = []
    for name, body in bodies.items():
        ref = command(name + "-definition", "definition.put", {"body": body})["definition"]
        definition = {"ref": ref, "revision": runtime.inspect(ref)["revision"]}
        edits.append({"kind": "add", "child": {"key": name, "definition": definition,
            "settings": {"path": tagged([])} if name == "select" else {}}})
    for source, target, port in [("request", "control", "request"),
                                  ("control", "select", "input"), ("select", "encode", "input")]:
        edits.append({"kind": "connect", "binding": {"source": {"child": source, "port": "value"},
            "target": {"child": target, "port": port}, "order": 0, "read": "current"}})
    nodes = command("graph", "graph.edit", {"composition": root,
        "expected_revision": runtime.inspect(root)["body"]["graph_revision"], "edits": edits})
    cancelled = runtime.evaluate({"node": nodes["control"], "port": "value"})["value"]["value"]
    assert cancelled == {**checkpoint, "cancelled": [["other", "clock"], ["s", "clock"]]}
    assert runtime.evaluate({"node": nodes["encode"], "port": "value"})["value"]["kind"] == "text"
    execution = command("retain-cancel", "execution.submit", {
        "target": {"node": nodes["control"], "port": "run"}, "inputs": {}, "parent": None,
        "expected_definition": runtime.inspect(nodes["control"])["body"]["definition"]["revision"]})["execution"]
    assert runtime.inspect(execution)["body"]["status"] == "succeeded"
    command("supply-for-resume", "state.compare_set", {"instance": nodes["request"],
        "expected_revision": runtime.inspect(nodes["request"])["body"]["state_revision"],
        "value": {"request": {**request, "state": cancelled, "operation": "resume"}}})
    assert runtime.evaluate({"node": nodes["control"], "port": "value"})["value"] == tagged(checkpoint)
    assert runtime.read({"kind": "execution_output", "execution": execution,
                         "port": "value"})["value"] == tagged(cancelled)
    assert request["state"] == checkpoint
print("Cancel/resume proposals retained; caller checkpoint unchanged.")
```

To compose with existing planners, wrap the control output using an ordinary
`object` node with key `state`, then `merge` it with the other five planner
request fields and connect to the planner's `request`. Use a separate producer
for those fields. For claims, merge that same state object with an object keyed
`plan` containing planner output and a supplied `occurrence_ids` field, then
connect the merged request to the claim node. Narrow each merge output declaration
to the planner's tagged-object request schema so wiring matches exactly.
Use `select` with path `[]` before encoding the control's complete checkpoint;
claim output instead requires path `["state"]`.

**Checkpoint adoption is explicit.** Inspecting, encoding or retaining a proposal
never replaces the producer's checkpoint, claims an occurrence or activates a
target. Only explicitly passing the proposed checkpoint as a later due/claim
request changes that request's eligibility. Cancelling `(s,clock)` leaves
`(t,clock)` eligible. Resume preserves claimed occurrence IDs and retired interval
slots: with progress through slot 3 and slot 4 already claimed, slot 5 remains
eligible. The host still owns durable state adoption, atomic claim/outbox storage
and explicit delivery. Cancellation does not undo earlier effects. Later producer
edits affect fresh previews and Runs; original retained inputs/results remain
unchanged across reopen. Replay the unchanged original command to recover its
receipt without evaluation; changed arguments under that ID return
`command_conflict`.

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
`python -m pytest tests/test_trigger_state_node.py tests/test_triggers.py tests/test_trigger_claim_node.py -q -p no:cacheprovider`. The real
runtime checks require an installed wheel; see [development](development.md)
for isolated installation. The claim composition scenarios share one retained
graph and replace both complete producer states through public commands for
each case; no proposed checkpoint is automatically adopted between cases.
SQLite snapshot readers close their connections after each comparison.
The trigger tests cover forward/backward time jumps,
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
