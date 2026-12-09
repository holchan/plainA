# Project execution telemetry

`plaina.telemetry.Telemetry` projects a bounded page of canonical
[RunHistory](run-history.md) into the [dashboard](dashboard.md) snapshot shape.
The host supplies an already open workspace and explicitly delivers each result:

```python
from plaina.run_history import RunHistory
from plaina.telemetry import Telemetry

# runtime is the foreground host already owned by the caller.
telemetry = Telemetry(RunHistory(runtime.workspace))
snapshot = telemetry.snapshot(limit=25, status="failed")
# Serialize snapshot as JSON and supply it to mountDashboard({container, state})
# or dashboard.setState(state) in the browser.
if snapshot["next_cursor"] is not None:
    continuation = telemetry.snapshot(
        limit=25, cursor=snapshot["next_cursor"], status="failed")
```

No query opens or recovers a workspace, writes records, invokes nodes, starts a
scheduler, polls, retries or installs a subscription. The adapter borrows
RunHistory and retains no snapshot, cursor, labels or dashboard state. The host
owns transport, explicit refresh and lifecycle. Opening a runtime can recover
unfinished executions; projection itself only observes the resulting records.

## Selection and snapshot contract

`Telemetry(history).snapshot(limit=100, cursor=None, status=None, target=None,
labels=None)` returns `{executions, next_cursor, through}`. It makes one
`RunHistory.page` query. Returned objects are detached and JSON-compatible.

- `limit` is an integer from 1 to 1,000. Empty selections return an empty
  `executions` array and a null continuation.
- Rows follow stable newest **creation** order, including individual composition
  children. Completion order does not reorder rows.
- `status` is an exact canonical status; `target` is an exact instance Ref.
  Both follow RunHistory validation. This differs from the dashboard's local
  search and status grouping, which only filter the supplied page.
- Continuation cursors retain the workspace, filters and committed event
  boundary. Pass them unchanged with the same status/target. New executions and
  later completions cannot enter or change an existing traversal. A fresh query
  without a cursor observes current history. Page size and display labels may
  change during continuation.
- `through` retains RunHistory's `workspace-id:sequence` correlation boundary.
  It is an event position, not a timestamp or a throughput measurement.

Each row retains the canonical `execution_id`, `ref`, `revision`, `command_id`,
`target`, `definition`, `parent`, `status`, `dispatch`, `error_code`,
`created_sequence`, `observed_sequence` and nullable `receipt` summary. Dashboard
`id` equals `execution_id`. The default `label` is that ID. Optional `labels`
maps execution IDs to caller-supplied strings; it does not look up current node
names or pretend those names are historical observations. Labels are literal
text, including markup characters. The browser's text rendering handles escaping.

An `accepted` receipt remains a local durable acceptance observation even when
execution status is `running`, `failed` or `interrupted`. `succeeded` preserves
the runtime's local result; it does not establish an external effect completed.
An interrupted execution with `dispatch="unknown"` and
`error_code="dispatch_unknown"` retains those facts. No receipt or dashboard
group promotes it to success. There is no aggregated completion claim.

## Unknown observations

The current RunHistory supplies null `accepted_at`, `started_at`, `finished_at`
and `duration_ms`, and supplies no usage observations. These remain explicit
nulls in `timings`, `startedAt`, `finishedAt` and `usage`. Consequently the real
dashboard displays elapsed time and usage as **Unknown**, even for succeeded
executions. Counts describe supplied rows only; no duration, cost, tokens,
capacity or throughput is inferred from them.

At the projection boundary, timestamp fields accept epoch milliseconds within
the browser date range or valid ISO calendar timestamps with an explicit timezone
and four-digit year 0001–9999. Missing, malformed, non-finite and timezone-free
values become null. If timings become available, they are copied individually;
`duration_ms` accepts an observed nonnegative finite number, including zero,
and is never calculated from timestamps. The dashboard independently formats
supplied timestamps using its documented wall-clock rules; it does not currently
consume `duration_ms`.

When a supplied non-null finish is invalid, `startedAt` is also null so the
dashboard keeps elapsed time **Unknown** instead of starting its live clock.
The normalized `timings.started_at` retains any valid start observation.
An absent or null finish still permits the dashboard's active clock when a
valid start is available.

An optional canonical `usage` dictionary is projected as flat metric names to
nonnegative finite numbers, preserving observed zero. Invalid values (including
booleans, strings and nested dictionaries) become explicit nulls. Missing or
non-dictionary usage is null. The adapter supplies no prices or unit conversions.
These normalization rules are covered with synthetic unit observations; current
persisted executions do not establish measured timing or usage support.

RunHistory errors propagate: invalid selections and changed/foreign cursors raise
`ApiError` with `invalid_selection`; foreign references raise `missing_reference`;
a closed workspace raises `interrupted`. Storage errors remain failures. Invalid
history types, label mappings/selected labels and non-string usage metric names
raise `TypeError`. Failures never become empty success snapshots.

Bounds apply to returned row count, not serialized bytes or query latency.
Metadata length varies, and RunHistory may scan history to select immutable
revisions. Input/output payloads and error messages remain excluded by its
summary contract. This module supplies no HTTP endpoint, collector, historical
name index or persistent derived telemetry store.

## Verification

From the repository root, using the configured Python dependency environment
with the checkout's `src` on `PYTHONPATH`:

```powershell
python -m pytest tests/test_telemetry.py tests/test_run_history.py -q -s
node --test tests/browser/test_dashboard.mjs
```

The Python telemetry suite uses real temporary workspaces, persisted commands,
host reopen, synchronized accepted/running observations and a child-process
crash with independent file-effect readback. Its browser integration fixture
appends a persisted-page scenario to an isolated copy of the existing dashboard
runner, using real Chromium input and the package's authoritative assets. It
checks stable pagination, literal hostile labels, filter/focus preservation,
unknown metrics and caller-state ownership. A separate synthetic timing fixture
passes valid starts with invalid finishes through the projection and real
dashboard, including a clock tick and absent/null/valid finish controls; it does
not establish persisted timing support. Node.js 22+ and a Chromium browser are
required; `PLAINA_BROWSER` can select its executable. Missing prerequisites
fail rather than skip. Browser delivery is explicit fixture delivery, not a
claim of a production host telemetry route or installed-wheel qualification.
