# Queue ordering and explicit release plans

`plaina.queue_policy` separates pure ordering and finite release selection from
raw queue storage and atomic claims. It implements a Python library boundary and
a pure planner leaf declaration. Raw queue composition, installed combined
qualification, browser Play controls and continuous operation are pending.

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

The port binds the prerequisite queue function
`claim(runtime, owner, ordered_ids, claimant, command_id, now, lease_seconds)`.
It returns the raw public **claim receipt**, after checking the requested item's
committed claim where necessary. An execution submission receipt alone does not
establish a claim. The port must preserve original claim tokens in the raw owner
state and must not return accepted for a missing/unclaimed item. The exact return
extraction from the prerequisite remains an adapter obligation until that source
is available. Tests and the example inject a receipt fixture, not a queue store.

`ReleaseResult` exposes confirmed IDs, detached accepted receipts, remaining IDs,
and the first rejection receipt if any. A rejection leaves all earlier claims
intact and stops before later IDs. No automatic rollback or retry occurs.
Runtime/adapter exceptions and malformed acknowledgements raise `ClaimError`:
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

## Ordinary leaf and pending composition

`definition(code)` declares the pure planner with one JSON `request` value input
and JSON `plan` value output, no effects and empty declared state.
`execute(context, inputs)` uses the accepted leaf ABI and never accesses context.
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
bindings. No synthetic source ref or placeholder digest establishes provenance.
This module does not add a runtime operation or import the raw queue privately.
Changing a declaration or planning inputs does not release work.

The intended ordinary explicit composition connects this pure plan to the raw
queue's explicit local-commit claim leaf. That combined graph/source/artifact
witness is pending the prerequisite queue and corrected package foundation.
The declaration and direct ABI tests alone are not installed runtime-node proof.
Auto mode, background ticks, durable wake, Work, interrupt/resume and cross-owner
queue/resource atomicity are unavailable. A caller may explicitly recompute a
plan later; this creates no controller or unbounded drain.

## Run the focused checks

From the repository root, Python 3.13 with pytest 9.1.1:

```powershell
python -m pytest tests/test_queue_policy.py -q -o pythonpath=src
```

The tests use independent literal ordering expectations, bounded iterators and an
injected claim port. They cover adjacent priorities above float precision, exact
age boundaries, rational scores, deterministic ties, invalid clocks, eligibility,
finite plans, late arrivals, rejection and lost acknowledgements. They establish
library/fixture behavior, not raw CAS durability or browser actions.

For the source-only example in this seed checkout:

```powershell
$env:PYTHONPATH = (Resolve-Path src).Path
python examples/queue_policy.py
```

It prints plan `('ordinary', 'urgent')`, zero planning claim calls, one fixture
confirmation, one fixture refusal, and new next plan `('late',)`. With this module
included by the package owner in an installed package, the example can run from
outside the checkout without `PYTHONPATH`. No package metadata is changed here.

## Developer source bindings and qualification limits

This slice implements the assigned bounded contract, not wholesale semantics
from the inherited requirement map. The frozen dialogue distinguishes:

- M064 / R069: user acceptance of the priority-with-aging principle; the exact
  formula and tie rules here are explicit implementation choices.
- M069 / R035-R036: user requirement for queue Play and inspectable code; menu
  rendering and continuous operation are outside this library witness.
- M074: user asks for raw coordination with composed/openable policy. Proposed
  automatic behavior is not treated as a currently supported capability.

Source pins (Engineering research is not a runtime dependency):

| Source | Immutable binding |
| --- | --- |
| Frozen `conversation.verbatim.json` | SHA256 `f99450d8e39045037c663fbc4c28cfe795cb7dbe70a7749aeb18ab4f62218146` |
| Inherited `requirements.json` locator | SHA256 `43b71937f78404434a1b220b759db541b707d0d7218925cca3b456dce7232f92` |
| Accepted interface | SHA256 `e30c041e48703339a64c84fc817d5ed79d9ce14004eb0f98ff8e048f7c88dfa3` |
| Prototype policy reference | Engineering commit `236b398e26e27a420b1968ae6b0abc676d66f491`, `experiments/plaina/queue_runtime.py` |
| Core source reference | plainA commit `f95e102aa6d83034adb89fab0897ae4f52160c0a` |
| File source reference | plainA commit `e5e23aca2c6faf4b20c64bd459bdb80119b1224a` |
| Original package provenance, held for correction | plainA commit `81449a00b65ca14216f10a031326c178efa7358f` |

The prototype informs exact scoring and preserving partial admissions. Its
SQLite scheduler/resource store is not adopted. Raw queue prerequisite
`cc239697d94f4caeb266f65b7cffcc50` owns the actual CAS implementation. Foundation
successor `b752a48c9332434d8c6969dc193fc633` must be independently accepted before
combined qualification/integration; the original foundation is held, not approved.
Actual installed merged-pair, explicit release graph, fresh-process queue
durability and browser tests remain required with their owners. Requested model
and effort are not proof of observed execution provenance.
