# Execution telemetry dashboard

The dashboard displays caller-supplied execution snapshots. It does not load data,
run nodes, dispatch work or change executions. Import the ES module and load its
stylesheet from the packaged `plaina/web` assets using your own static host:

```html
<link rel="stylesheet" href="/assets/dashboard.css">
<div id="telemetry"></div>
<script type="module">
  import { mountDashboard } from '/assets/dashboard.js';

  const dashboard = mountDashboard({
    container: document.querySelector('#telemetry'),
    state: { executions: [
      { id: 'archive-1', label: 'Export archive', status: 'accepted',
        receipt: { disposition: 'accepted' }, dispatch: 'not_dispatched' },
      { id: 'summary-1', label: 'Compose summary', status: 'succeeded',
        receipt: { disposition: 'accepted' }, dispatch: 'observed',
        startedAt: '2026-12-09T10:00:00Z', finishedAt: '2026-12-09T10:00:02Z',
        usage: { inputTokens: 42, outputTokens: 18 } },
    ] },
  });

  // The host supplies later observations; this replaces the snapshot.
  dashboard.setState({ executions: [] });
  // When closing the view:
  dashboard.destroy();
</script>
```

## API and ownership

`mountDashboard({container, state, now?})` returns `{setState(state), destroy()}`.
`container` is a DOM element. `state.executions` is an array of JSON objects with
unique, nonempty string `id` values. `label` is optional and defaults to `id`.
Missing/blank `status` is displayed as `Unknown`. Additional execution fields are
ignored. There are no callbacks or submission controls for this read-only view.

The component copies displayed fields without modifying or freezing caller data.
Mutations to a supplied object become visible only after `setState`. Invalid
arrays or IDs raise `TypeError`; a rejected refresh leaves the prior snapshot
visible. Each mount appends and owns its section, listeners and elapsed-time
interval. Existing container children are preserved. `destroy()` removes those
resources; repeated destruction and later `setState` calls do nothing.

## Telemetry semantics

Rows show Execution, Status, Local receipt, Dispatch, Elapsed and Usage columns.
The status column preserves the supplied text. Counts and the status filter group
case-insensitive, trimmed statuses as follows:

| Group | Statuses |
| --- | --- |
| Queued | `accepted`, `queued`, `pending` |
| Active | `running`, `active` |
| Finished | `succeeded`, `completed`, `finished`, `failed`, `cancelled`, `canceled`, `interrupted` |
| Other | All other statuses, including missing/unknown status |

Finished counts execution terminal states, including failure; it does not claim
that a user's broader objective succeeded. Counts always cover the entire
supplied snapshot. They do not represent unseen work or global runtime capacity.

Local receipt displays a nonempty string `receipt.disposition` verbatim. An
explicit `receipt: null` displays **No receipt recorded**; absence of a recorded
receipt does not establish rejection. An absent or malformed receipt (including
an array), or a missing, empty or non-string disposition, displays **Unknown**.
An explicitly supplied `rejected` disposition remains `rejected`.

Dispatch displays a nonempty string `dispatch` verbatim, including `observed`,
`unknown` and `not_dispatched`. Missing, null, empty or non-string dispatch
displays **Unknown**. Both columns preserve supplied spelling and whitespace;
they never infer an observation from execution status or from each other.
Only execution status determines counts, groups and the status filters:

| Status | Local receipt | Dispatch |
| --- | --- | --- |
| `interrupted` | `accepted` | `unknown` |
| `succeeded` | `accepted` | `observed` |
| `accepted` | `accepted` | `not_dispatched` |

An `accepted` receipt records local durable acceptance. `observed` records the
runtime's dispatch observation. Neither proves an external effect completed or
the user's objective succeeded. Unknown dispatch can follow a crash after an
effect; reconcile that effect before retrying through the host. Displaying or
refreshing these observations does not dispatch or replay work.

`startedAt` and `finishedAt` accept epoch **milliseconds** or ISO timestamps with
an explicit `Z` or numeric timezone offset. Finished durations use both supplied
timestamps. Active executions without a finish use the current clock and update
once per second. Optional `now()` returns epoch milliseconds (default `Date.now`)
for deterministic clocks. The clock should not throw. Durations are truncated
to whole milliseconds below one second, otherwise whole seconds, with minutes
and hours as needed. Missing/invalid timestamps, finish before start, and a future
start relative to the clock display `Unknown`. Non-active executions without a
finish also display `Unknown`. A malformed supplied finish is never replaced by
the current clock. These are wall-clock differences, not measured CPU time or
monotonic runtime measurements; clock skew can make them unavailable.

`usage` is an optional flat object of metric names to nonnegative finite numbers.
Names and values are displayed verbatim, for example `bytes: 128` or
`costUsd: 0.02`; the host defines the units through those names. Explicit numeric
zero is available telemetry. Nulls, strings, booleans, negative values and nested
metrics display `Unknown` for that metric. Missing/null/empty usage displays
`Unknown`. No token, cost or duration estimate and no aggregate usage total is
invented from partial observations. Nested provider reports need an explicit host
projection to flat numeric metrics.

## Filtering and refresh

Search matches ID, label or status as a case-insensitive literal substring. It
combines with the **Execution status** group selector, **Exact execution status**
and **Exact dispatch observation** selectors using AND: a row must satisfy all
four predicates.
For example, exact `failed` excludes succeeded and interrupted executions even
when their labels or IDs contain `failed`. Receipts and dispatch observations do
not participate in either status predicate or search.

Exact execution status defaults to **All execution statuses**, which adds no
restriction. Its options are the distinct observed execution statuses, trimmed
and lowercased just like group classification, in deterministic character order.
Missing/blank statuses and explicit `unknown` match the **Unknown** option.
Custom Unicode statuses and literal `all` are ordinary exact values; `all` is
distinct from **All execution statuses**. Statuses are literal text, never markup
or group aliases. The Status cells retain their original supplied spelling and
whitespace (or the existing `Unknown` display for missing/blank status).

Exact dispatch observation defaults to **All dispatch observations**, which adds
no restriction. Options come from the complete detached supplied snapshot,
independently of the other filters, in deterministic character order. Dispatch
strings are trimmed and lowercased for exact matching. Missing, null, non-string,
empty and whitespace-only values, as well as explicit `unknown`, match **Unknown**.
Arbitrary nonempty custom Unicode values remain literal observations; `all` is
distinct from **All dispatch observations**. The Dispatch cells keep their
existing verbatim text and fallback behavior, including whitespace-only strings.
Status, receipt, label and ID text never supplies a dispatch match. Dispatch does
not change execution status classification or summary counts.

Clear filters resets all three selectors and search, restores all rows and focuses
the search field. All four controls have visible labels and keyboard access.
The summary counts always cover the full supplied snapshot; **Showing** and the
no-match explanation describe the result of all active predicates.
An empty snapshot and a filter with no matches have distinct explanations.
Caller strings are assigned with `textContent`, including receipt dispositions,
dispatch observations and metric names.

`setState` preserves search, both selected statuses, the normalized dispatch
selection, focus and the table scroll position where the remaining content
permits it. If a selected exact status or dispatch observation disappears, its
option stays selected and the filter matches no rows; a later snapshot containing
that value shows matching rows without another selection, subject to the other
filters. This also applies while the supplied snapshot is empty.
A rejected replacement leaves the accepted snapshot, options and filters usable.
Rows retain DOM identity by execution ID
and follow the supplied array order. The host controls snapshot ordering and
delivery cadence; there is no polling, fetching, model call, event subscription,
execution cancellation or persistence. All supplied rows are rendered, so hosts
should provide a bounded history rather than an unbounded event log.

## Browser verification

From the repository root, with Node.js 22+ (built-in `WebSocket`) and Chrome,
Chromium or Edge installed:

```powershell
node --test tests/browser/test_dashboard.mjs
```

Set `PLAINA_BROWSER` to an executable path if it is outside the known platform
locations. `PLAINA_COMPONENT_ASSETS` optionally names an authoritative asset
directory containing `dashboard.js` and `dashboard.css`; missing assets fail
without falling back to checkout files. The suite creates an ephemeral loopback
static host and an isolated headless browser profile (under `C:/tmp` on Windows),
uses real mouse/keyboard events and checks rendering, filtering, missing metrics,
receipt/dispatch distinctions, clock updates, refresh stability, state ownership,
hostile strings and cleanup.
Missing prerequisites fail visibly; no browser scenarios are silently skipped.
The standalone browser suite supplies synthetic snapshots. The
[telemetry checks](telemetry.md#verification) also deliver canonical snapshots
from persisted succeeded executions and a child-process crash/reopen scenario
to the real dashboard. They verify literal `succeeded / accepted / observed` and
`interrupted / accepted / unknown` evidence, retaining unknown timing and usage.
The crash check compares persisted workspace records and independently read file
bytes before and after browser delivery to confirm the effect remains exactly
one. This is explicit fixture delivery; it does not establish a production host
transport or installed-wheel asset inclusion.
