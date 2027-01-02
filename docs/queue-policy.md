# Queue ordering and explicit release plans

`plaina.queue_policy` separates pure ordering and finite release selection from
raw queue storage and atomic claims. Use it directly in Python or declare the
planner as a pure node. Releasing a plan requires an explicit call and a queue
adapter. Browser queue controls and continuous operation are not implemented by
this module.

## Use the library

```python
from plaina.queue_policy import Item, Policy, order, plan

items = [Item("ordinary", 0, 0, 0), Item("urgent", 1, 30, 1)]
ordered = order(items, now=30, policy=Policy(aging_seconds=30))
frozen = plan("batch", ordered, batch_size=2)
assert frozen == ("ordinary", "urgent")
```

An `Item` is a detached policy projection with an ID, priority, enqueue time,
insertion sequence and eligibility flag. The raw queue remains authoritative for
availability and claims. Its adapter must derive eligibility from current queue
status; the policy does not reinterpret unknown, leased or completed states.
Priority and enqueue time are policy inputs, not new raw queue fields or storage.
Payloads, reply destinations, claim tokens and resource accounting stay with their
existing owners.

The score is exactly `priority + (now - queued_at) / aging_seconds`, descending.
Ties use ascending insertion sequence, then lexicographic ID (Python string
ordering). Input list order is irrelevant, even if sequences collide. Only
eligible items enter the result; IDs must be unique across the entire snapshot.
Negative priorities are allowed. Each aging period adds one priority point
continuously, without rounding or discrete steps. A waiting ordinary item can
overtake a fresh higher-priority arrival. A fixed set ages at the same rate, so
its relative scores do not change. This is not a starvation guarantee against
unbounded new priorities.

Priorities, times and the positive aging period accept `int` or `Fraction` only.
Floats, booleans, negative clocks and timestamps later than `now` are refused with
`ValueError`. All times use seconds in the same caller-selected clock domain.
The stateless policy detects future enqueue times; it cannot detect every clock
regression between separate calls. The caller owns clock consistency.

The durable scheduler passes its clock to `DurableQueueAdapter` for ordering and
claim selection. The adapter samples it after reading the durable snapshot, so
concurrent admission at a later time does not invalidate an earlier time sample.
Direct adapter calls may still supply an explicit numeric `now`; future enqueue
times remain invalid for both numeric times and clocks. Use the same clock domain
for admission, selection and settlement.

`Policy.max_items` defaults to 1024, with an absolute limit of 4096. Ordering
consumes at most that limit plus one item before refusing an oversized iterable,
including an infinite one. Validation includes ineligible items. Sorting takes
O(n log n) comparisons with O(n) retained items; rational arithmetic cost also
depends on integer bit lengths.

`plan(action, ordered_ids, batch_size=1)` returns a tuple detached from its inputs:

| Action | Captured scope |
| --- | --- |
| `next` | First eligible ordered ID, or empty |
| `batch` | Up to `batch_size` IDs |
| `drain` | All IDs in this bounded snapshot |

Every action validates the entire input before slicing. Batch size must be an
integer from 1 to 4096 even for `next` and `drain`. Duplicate/empty/non-string IDs
and more than 4096 IDs are refused. A late arrival, changed priority or newly
eligible item requires another explicit order/plan call. Planning does not read
the queue, claim anything, submit executions or call a model.

## Explicit claims and partial failures

`release(frozen_ids, claim)` is a caller-triggered library composition helper. It
validates and freezes all IDs before invoking the injected port once per ID, with
a one-element tuple of selected IDs. It stops at the first refusal. It does not
substitute another candidate to fill a batch.

The host supplies a claim adapter for its raw queue's atomic update operation.
There is no `plaina.queue` module.
A production adapter must bind the queue owner, claimant, command identity,
timestamp and lease, and return the actual public `Receipt` for that update.

This runnable helper example simulates acknowledgements only. It creates no
queue, lease, execution or durable receipt:

```python
from plaina.queue_policy import release

frozen = ("ordinary", "urgent")
owner = {"workspace": "example", "object": "queue"}
commands = {item_id: "run-42/" + item_id for item_id in frozen}
calls = []

def claim_selected(ids):
    calls.append(ids)
    return {"command_id": commands[ids[0]], "disposition": "accepted",
            "refs": {"instance": owner}, "cursor": str(len(calls)), "error": None}

result = release(frozen, claim_selected, command_ids=commands, owner=owner)
assert result.claimed == ("ordinary", "urgent")
assert calls == [("ordinary",), ("urgent",)]
```

Use a new occurrence prefix for a deliberate new release. Keep the same command
identities when inspecting or reconciling that occurrence. Retain the raw queue's
claim tokens for settlement. An execution submission receipt alone does not
establish a claim; the adapter must return the receipt for the actual queue
state update.

Before interpreting disposition, `release` validates the complete public
`Receipt`, including nested `Ref` and `Error` records. Extra fields, invalid refs,
unknown error codes, an accepted receipt with an error, and a rejected receipt
with nonempty refs are invalid. A command already confirmed for another item
cannot confirm a later item.

Optional `command_ids` maps every planned item to a unique, nonempty built-in
`str` command ID containing only Unicode scalar values (strict UTF-8 encodable).
Supplementary characters and IDs longer than 256 characters are valid; the
unrelated hint length limit does not apply. Lone high/low surrogates and manually
assembled surrogate pairs are refused with the fixed, payload-free
`ValueError("Command IDs must be strict-Unicode strings")`.
Optional `owner` is the queue's public `Ref`. When supplied, each receipt must
match the expected command, and an accepted receipt must have exactly
`refs={"instance": owner}`. These inputs are copied and validated before any
claim, across the whole batch: an invalid later expected identity prevents even
the first claim. This visibly tightens compatibility for mappings previously
accepted by the type/nonempty checks; correct such identities before release.
Valid direct iterable contracts, count limits and release results are unchanged.
Without these arguments, the adapter must check command and owner
correlation itself; schema validity alone cannot establish them. A receipt
cannot independently prove that the adapter submitted the selected item.

For example, continuing with the simulated `claim_selected` adapter above:

```python
frozen = ("ordinary", "urgent")
calls.clear()
commands = {"ordinary": "run-43/ordinary", "urgent": "run-43/\ud800"}
try:
    release(frozen, claim_selected, command_ids=commands, owner=owner)
except ValueError:
    # Local preflight refusal: neither command was attempted.
    assert calls == []
    commands["urgent"] = "run-43/urgent-\U0001f680"

# Correction sends nothing; explicitly release using the still-unused first ID.
assert calls == []
result = release(frozen, claim_selected, command_ids=commands, owner=owner)
assert result.claimed == ("ordinary", "urgent")
assert calls == [("ordinary",), ("urgent",)]
```

This local preflight refusal is not an unknown outcome and creates no
`ClaimError`. Once a callback is invoked, a malformed acknowledgement (including
a surrogate-containing command ID), identity mismatch or exception still means
the attempted item's outcome is unknown; correcting an expected mapping does
not reconcile that attempt.

`ReleaseResult` exposes confirmed IDs, detached accepted receipts, remaining IDs,
and the first rejection receipt if any. A rejection leaves all earlier claims
intact and stops before later IDs. No automatic rollback or retry occurs.
Runtime/adapter exceptions, malformed receipts and identity mismatches raise
`ClaimError`:
`error.result` retains the confirmed prefix and `error.unknown_item` identifies
the attempted item whose outcome needs inspection. `remaining` includes that
unknown item and the unattempted suffix; it is **not** automatic retry permission.
The original exception remains the cause. No claim payload is placed in the
wrapper error message.

The caller owns stable command IDs per explicit occurrence/item, the receipts,
raw queue reconciliation and any subsequent dispatch. Retain the result before
dispatching work. Reconcile an unknown attempt against the raw owner before
creating a new command. Reusing the same full plan with new claim commands is
not an idempotency guarantee. Process death inside this helper can lose its
in-memory result: inspect the raw durable owner/receipts, rather than replaying
the plan blindly. The helper stores no durable continuation or scheduling state.

## Use the planner as a node

`definition(code)` declares the pure planner with a `run` action input (one null
occurrence), one JSON `request` value input and JSON `plan` value output, no
effects and empty declared state. Current-value evaluation remains available.
Only an explicit `execution.submit` targeting `run` retains an execution, its
resolved request Observation, captured code/topology and plan output. Publication,
placement, connection and evaluation create no executions or claims.
`execute(context, inputs)` uses the leaf ABI and never accesses context.
The input is an Observation whose JSON value must be a built-in `dict` containing
exactly `items`, `now`, `aging_seconds`, `max_items`, `action` and `batch_size`.
`items` must be a built-in `list`. Every row must be a built-in `dict` containing
exactly `id`, `priority`, `queued_at`, `sequence` and `eligible`. Missing or extra
fields, other containers and container subclasses are refused without coercion.
JSON rationals use a built-in `dict` with exactly `numerator` and `denominator`,
such as `{"numerator": 1, "denominator": 3}`. Both components must be built-in
integers (not booleans), and the denominator must be positive. Integers remain
plain JSON integers. Item and policy semantics are the same as the library API:
nonempty string IDs, exact numbers, nonnegative clocks and integer sequences,
boolean eligibility and bounded counts. Validation covers every row within
`max_items`, including ineligible rows and rows beyond a `next` or `batch`
selection, before ordering. The output preserves detached input source observations.

A genuine `items=[]` request or a valid list with every row ineligible produces
the successful literal JSON plan `[]` for `next`, `batch` and `drain`. In contrast,
`items={}`, `items=""`, `items=null` and scalar items are malformed requests and
produce no plan. Structural refusals raise `ValueError` with fixed corrective
messages that never echo supplied field names or values.

This is an explicit compatibility tightening of structural validation: documents
with ignored extra fields or non-list empty containers must now be corrected.
Valid requests, declaration port schemas, ordering, retained declarations and
historical saved plans keep their existing contracts. The direct Python
`order`, `plan` and `release` APIs still accept their documented iterables.

The caller supplies the actual `Code` binding: a retained source capture ref,
its byte SHA256 and the installed wheel artifact SHA256. The factory selects
entrypoint `execute`. Use existing `file.reference`/`source.capture`,
`definition.put`, `graph.edit` and `evaluate` operations; the runtime validates
bindings. Changing a declaration or planning inputs does not release work.

Previously persisted declarations retain their original ports and topology. A
value-only planner does not gain `run` when this factory changes. Publish a new
declaration and deliberately place or adopt it through a revision-checked graph
edit if explicit capture is wanted; no migration or automatic adoption occurs.

### Capture, read and reopen

Run this example once in a directory with no existing `queue-planning` workspace,
using an installed wheel. It captures the actual installed source and saves one
planning decision without invoking a claim adapter or downstream node:

```python
import hashlib
from pathlib import Path

from plaina import queue_policy
from plaina.runtime import open_workspace


def accepted(runtime, identity, operation, args):
    receipt = runtime.invoke({"id": identity, "op": operation, "args": args})
    assert receipt["error"] is None, receipt
    return receipt


with open_workspace("queue-planning") as runtime:
    root = accepted(runtime, "page", "composition.create", {"name": "Queue plans"})["refs"]["composition"]
    source = Path(queue_policy.__file__)
    file = accepted(runtime, "source", "file.reference", {
        "owner": root, "path": str(source)})["refs"]["file"]
    capture = accepted(runtime, "capture", "source.capture", {"file": file})["refs"]["capture"]
    body = queue_policy.definition({"source": capture,
        "sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
        "artifact_sha256": runtime.describe()["artifact_sha256"]})
    ref = accepted(runtime, "definition", "definition.put", {"body": body})["refs"]["definition"]
    request = {"items": [
        {"id": "ordinary", "priority": 0, "queued_at": 0, "sequence": 0, "eligible": True},
        {"id": "urgent", "priority": 1, "queued_at": 30, "sequence": 1, "eligible": True}],
        "now": 30, "aging_seconds": 30, "max_items": 10, "action": "batch", "batch_size": 2}
    node = accepted(runtime, "place", "graph.edit", {"composition": root,
        "expected_revision": runtime.inspect(root)["body"]["graph_revision"],
        "edits": [{"kind": "add", "child": {"key": "planner",
            "definition": {"ref": ref, "revision": runtime.inspect(ref)["revision"]},
            "settings": {"request": {"kind": "json", "value": request}}}}]})["refs"]["planner"]
    assert runtime.evaluate({"node": node, "port": "plan"})["value"]["value"] == ["ordinary", "urgent"]
    command = {"id": "plan-1", "op": "execution.submit", "args": {
        "target": {"node": node, "port": "run"},
        "expected_definition": runtime.inspect(node)["body"]["definition"]["revision"],
        "inputs": {}, "parent": None}}
    receipt = runtime.invoke(command)
    assert receipt["error"] is None, receipt
    execution = receipt["refs"]["execution"]
    assert runtime.inspect(execution)["body"]["status"] == "succeeded"
    read = {"kind": "execution_output", "execution": execution, "port": "plan"}
    original = runtime.read(read)
    assert original["value"]["value"] == ["ordinary", "urgent"]

with open_workspace("queue-planning") as runtime:
    assert runtime.read(read) == original  # Saved output never recomputes.
    assert runtime.invoke(command) == receipt  # Same command, no new execution.
    assert runtime.inspect(execution)["body"]["inputs"]["request"]["value"]["value"] == request
```

For a later decision, resolve a corrected request and submit a new command ID.
The public graph editor supports add/connect/adopt, not in-place settings
replacement: for example, add an ordinary JSON decoder with corrected request
text in its input setting and connect its object output to `request`, overriding
the planner's fallback setting. Binding schemas must match structurally; narrow
the decoder's generic JSON output to the planner's object envelope. Current
evaluation observes that binding immediately; an explicit later occurrence saves
the new request and its source observations. The earlier execution's request,
plan, source binding and receipt remain unchanged after edits and reopening.
This correction also works after a failed planning occurrence: the failed record
retains its supplied consumed request and null outputs, while the fresh command
can save a successful nonempty plan. Replaying either accepted command ID returns
its original receipt without reevaluation, another occurrence, claims or sink
effects; it does not retry or replace a failed occurrence. Failed evidence and
corrected saved outputs remain readable after closing and reopening the workspace.

A saved plan is historical selection evidence. It is not queue admission, a
claim, a lease or permission to dispatch or retry an unknown release. Recheck the
raw queue's current conditions at the actual claim boundary. Reading or replaying
a planning command never releases its saved IDs.

Malformed structure, duplicate IDs (including ineligible items), future enqueue
times, invalid rational denominators and exceeded item/selection bounds fail
visibly. Current evaluation reports `invalid_result` without creating an execution
or changing persisted rows. An otherwise admissible explicit submission may be
locally accepted, then record status `failed`, error code `interrupted`, null
outputs and dispatch `not_dispatched`. Its accepted receipt is not planning
success. Correct the input and submit a distinct occurrence. There is no automatic
retry or success-shaped empty fallback.

The planner declaration does not install a release graph. Connect the plan to
the raw queue's explicit local-commit claim leaf to perform claims through nodes.
An installed planner/queue graph is not provided by this module.
Auto mode, background ticks, durable wake, Work, interrupt/resume and cross-owner
queue/resource atomicity are unavailable. A caller may explicitly recompute a
plan later; this creates no controller or unbounded drain.

## Run the focused checks

From a source checkout with Python 3.13 and pytest, first install the candidate
wheel into an isolated target and put that directory on `PYTHONPATH` as described
in [development](development.md). Then run:

```powershell
python -B -m pytest tests/test_queue_policy.py -q -p no:cacheprovider
```

The tests use independent literal ordering expectations, bounded iterators, an
injected claim port and a real temporary FileStore/Runtime. They cover explicit
capture, ordinary JSON consumption without submission, unchanged scratch effects,
malformed request refusal with independent SQLite/effect readback, failed and
corrected requests, reopen/replay, retained value-only declarations and source
digest refusal, as well as adjacent priorities above float precision, exact
age boundaries, rational scores, deterministic ties, invalid clocks, eligibility,
finite plans, late arrivals, complete receipt validation, identity mismatches,
rejection and lost acknowledgements. Expected-command preflight tests include
malformed later identities, valid Unicode scalars and long IDs. A real temporary
Runtime/FileStore scenario delegates claims to revision-checked `state.compare_set`,
compares complete SQLite rows and scratch effects after refusal, then verifies
corrected updates and receipts after reopening. This establishes the helper
boundary, not durable queue lease conformance. Other claim ports are simulated;
these tests do not exercise durable queue storage or browser actions. Run the
Runtime tests against an installed wheel in an isolated target directory on `PYTHONPATH` (see
[development](development.md)); source-only checks do not supply artifact identity.

To run the example from that checkout:

```powershell
$env:PYTHONPATH = (Resolve-Path src).Path
python examples/queue_policy.py
```

It prints plan `('ordinary', 'urgent')`, zero planning claim calls, one simulated
confirmation, one simulated refusal, and new next plan `('late',)`. It does not
create or modify a queue. When using an installed package that includes this
module, omit `PYTHONPATH`.
