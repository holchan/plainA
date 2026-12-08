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

The port binds the raw queue function
`claim(runtime, owner, ordered_ids, claimant, command_id, now, lease_seconds)`.
That function returns a dictionary containing `receipt`, `snapshot` and `claims`;
the port returns its `receipt` field. Convert the selected tuple to a list for
the raw queue. For example, with an existing runtime, queue owner, claimant and
caller-selected timestamp:

```python
from plaina import queue
from plaina.queue_policy import release

commands = {item_id: "run-42/" + item_id for item_id in frozen}

def claim_selected(ids):
    outcome = queue.claim(runtime, owner, list(ids), claimant,
                          commands[ids[0]], now, lease_seconds=60)
    return outcome["receipt"]

result = release(frozen, claim_selected, command_ids=commands, owner=owner)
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

Optional `command_ids` maps every planned item to a unique, nonempty command ID.
Optional `owner` is the queue's public `Ref`. When supplied, each receipt must
match the expected command, and an accepted receipt must have exactly
`refs={"instance": owner}`. These inputs are copied and validated before any
claim. Without these arguments, the adapter must check command and owner
correlation itself; schema validity alone cannot establish them. A receipt
cannot independently prove that the adapter submitted the selected item.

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

`definition(code)` declares the pure planner with one JSON `request` value input
and JSON `plan` value output, no effects and empty declared state.
`execute(context, inputs)` uses the leaf ABI and never accesses context.
The input is an Observation whose JSON value contains `items`, `now`,
`aging_seconds`, `max_items`, `action` and `batch_size`. Each item explicitly
contains `id`, `priority`, `queued_at`, `sequence` and `eligible`.
JSON rationals use `{"numerator": 1, "denominator": 3}` with integer components
and a positive denominator. Integers remain plain JSON integers. The output
preserves detached input source observations.

The caller supplies the actual `Code` binding: a retained source capture ref,
its byte SHA256 and the installed wheel artifact SHA256. The factory selects
entrypoint `execute`. Use existing `file.reference`/`source.capture`,
`definition.put`, `graph.edit` and `evaluate` operations; the runtime validates
bindings. Changing a declaration or planning inputs does not release work.

The planner declaration does not install a release graph. Connect the plan to
the raw queue's explicit local-commit claim leaf to perform claims through nodes.
An installed planner/queue graph is not provided by this module.
Auto mode, background ticks, durable wake, Work, interrupt/resume and cross-owner
queue/resource atomicity are unavailable. A caller may explicitly recompute a
plan later; this creates no controller or unbounded drain.

## Run the focused checks

From a source checkout containing the public `plaina.api` module, with Python
3.13 and pytest:

```powershell
python -m pytest tests/test_queue_policy.py -q -o pythonpath=src
```

The tests use independent literal ordering expectations, bounded iterators and an
injected claim port. They cover adjacent priorities above float precision, exact
age boundaries, rational scores, deterministic ties, invalid clocks, eligibility,
finite plans, late arrivals, complete receipt validation, identity mismatches,
rejection and lost acknowledgements. The claim ports are simulated; these tests
do not exercise durable queue storage or browser actions.

To run the example from that checkout:

```powershell
$env:PYTHONPATH = (Resolve-Path src).Path
python examples/queue_policy.py
```

It prints plan `('ordinary', 'urgent')`, zero planning claim calls, one simulated
confirmation, one simulated refusal, and new next plan `('late',)`. It does not
create or modify a queue. When using an installed package that includes this
module, omit `PYTHONPATH`.
