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
Missing/blank `status` is displayed as `Unknown`. Only the fields documented below
are recognized. There are no callbacks or submission controls for this read-only view.

The component copies displayed fields without modifying or freezing caller data.
Mutations to a supplied object become visible only after `setState`. Invalid
arrays or IDs raise `TypeError`; a rejected refresh leaves the prior snapshot
visible. Each mount appends and owns its section, listeners and elapsed-time
interval. Existing container children are preserved. `destroy()` removes those
resources; repeated destruction and later `setState` calls do nothing.

## Captured execution details

Open **Execution details** in a row's Execution cell with a pointer, or focus its
native summary with Tab and press Enter. The six table columns remain unchanged.
Each captured field appears as a labeled list item inside the disclosure,
separate from the dashboard's summary counts:

| Label | Supplied field |
| --- | --- |
| Command ID | `command_id` |
| Target workspace | `target.node.workspace` |
| Target node | `target.node.object` |
| Action port | `target.port` |
| Definition workspace | `definition.ref.workspace` |
| Definition ID | `definition.ref.object` |
| Definition revision | `definition.revision` |
| Parent workspace | `parent.execution.workspace` |
| Parent execution | `parent.execution.object` |
| Parent edge | `parent.edge` |
| Parent iteration | `parent.iteration` |
| Execution error code | top-level `error_code` |

Nonempty strings display literally, including whitespace, case and HTML-looking
text. Empty, missing or malformed string fields display **Unknown**. Nested
containers must be objects, not arrays or scalars; unavailable members remain
**Unknown** independently. Parent iteration accepts a built-in nonnegative integer
number, including zero; strings, booleans, negative and noninteger numbers display
**Unknown**. An explicitly supplied `parent: null` displays **Root execution**
for all four parent fields. A missing or malformed parent displays **Unknown**;
the view never infers a root from absent evidence.

An absent, null, empty or malformed top-level `error_code` displays
**No error code recorded**, which makes no success claim. `receipt.error_code`,
arbitrary error objects/messages/stacks, inputs, outputs and closures do not supply
these details. Labels, status, local receipts and dispatch remain independent
observations. References are displayed without following them or looking up
current names, topology or definition contents.

All recognized nested evidence is detached when the snapshot is adopted, even
while details are closed. Later caller mutation is invisible until a successful
`setState`. Disclosures start collapsed and retain their native open state locally
to each mount by execution ID across refresh, reorder and filtering away and back.
Refresh updates evidence in place, retaining the details/summary DOM and focus.
Removing an ID discards its open state; reintroducing it starts collapsed.
Rejected replacements leave the accepted disclosures and controls usable.

Opening details is read-only presentation. It does not fetch, save, submit, run,
retry or reconcile anything. Native toggling of retained DOM after `destroy()`
cannot reactivate the disposed mount. Captured summaries do not establish provider
completion, canonical readback or current runtime state.

## Direct children of one execution

Choose **Show direct children** in the execution row, or Tab to the button and
press Enter. For example, after running the same report twice, select the first
run to see its `invoke` and `retain` actions. Open **Execution details** to check
each command ID, parent edge and iteration. A successful local action does not
establish that a provider finished its work.

The button requires a captured `ref` with nonempty string `workspace` and
`object` members. Both must match the child's `parent.execution` literally,
including case and whitespace. The filter never substitutes a row ID, label or
target. It follows one level only; select a child's button to inspect that
child's own actions. The selected Ref stays visible across `setState`, even if
the parent row drops out of the page. A page with no matching parent references
does not rule out children elsewhere in history. Navigation fetches no pages.

Focus moves to **Remove parent filter**, which keeps other filters and returns
focus to the parent action if visible, or to search otherwise. **Clear filters**
returns to the entire supplied page. Neither action changes the chosen order.

## Compare runs of one placed action

Choose **Same action** on an invocation row to compare runs before and after a
provider change. Open **Execution details** on each match to compare captured
definition revisions alongside the local receipt and dispatch observation.
If you started in **Show direct children**, remove the parent filter to see
matches from other reports.

The button requires nonempty strings for `target.node.workspace`,
`target.node.object` and `target.port`. All three must match literally, including
case and whitespace. A shared title or definition does not identify a placement.
The selection survives `setState` even if the original row disappears. An empty
result describes only the supplied page; the dashboard never requests more history.

Tab to **Same action** and press Enter. Focus moves to **Remove action filter**.
Removing it preserves other filters and order, and returns focus to the original
button if still visible for that action, or to search otherwise.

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

Search matches supplied nonempty strings in `id`, `label`, `status` and these
captured execution fields:

- `command_id`
- `target.node.workspace`, `target.node.object`, `target.port`
- `definition.ref.workspace`, `definition.ref.object`, `definition.revision`
- `parent.execution.workspace`, `parent.execution.object`, `parent.edge`
- top-level `error_code`

The query is trimmed and matched as a case-insensitive literal substring against
each field independently. Punctuation such as `[x].*` is literal; adjacent fields
are never joined to manufacture a match. For example, a captured command ID can
identify one occurrence among rows with the same label, while a shared definition
revision substring can find several occurrences.

Only supplied strings are indexed when a snapshot is successfully adopted.
Missing or malformed fields, display placeholders (including **Unknown**,
**Root execution** and **No error code recorded**) and field labels supply no
search evidence. A string explicitly supplied with that text remains searchable.
Parent iteration, receipts, dispatch observations, usage and arbitrary nested
payloads are not indexed. Search uses detached values, including while disclosures
are closed; caller mutation becomes searchable only after successful `setState`.
A rejected refresh preserves the prior search results and query. This is local
snapshot filtering; it adds no host request or runtime filtering.

Search combines with the **Execution status** group selector, **Exact execution
status**, **Exact dispatch observation** and the optional parent and action filters using AND:
a row must satisfy every active predicate. For example, exact `failed` excludes succeeded and
interrupted executions even when their labels or captured identities contain
`failed`. Captured identities do not change either status predicate.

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

Clear filters resets all three selectors, search and both parent and action filters, restores all rows and
focuses the search field. It retains the independent **Execution order** choice.
All controls have visible labels and keyboard access.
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
Rows retain DOM identity by execution ID. **Execution order** defaults to
**Supplied order**, preserving the exact accepted array order. Choose **Started
oldest first** or **Started newest first** to order the supplied observations by
`startedAt`. Both modes retain supplied relative order for equal instants and
place missing or invalid starts last, also in supplied relative order. Zoned
timestamps compare by represented instant; zero milliseconds is a known start.
Local dates, numeric strings, impossible calendar dates and nonfinite numbers
remain unknown under the existing timestamp rules. Labels, IDs, finishes,
elapsed time, receipts and dispatch do not determine order. Elapsed-time ticks
never reorder rows.

The order choice belongs to each mount, survives successful refresh, empty or
filtered-out snapshots and Clear filters, and is never persisted. A refresh
recomputes ties from its new supplied sequence without sorting caller arrays.
Rejected replacements preserve the prior rows, filters and order. Reordering
retains row/disclosure DOM, open details, focus and table scroll where geometry
permits. Ordering composes with all filters; summary totals still
cover the entire snapshot and Showing still counts matching rows. Changing order
does not query history, infer missing starts or invoke host commands.

The host controls snapshot delivery cadence; there is no polling, fetching,
model call, event subscription, execution cancellation or persistence.
All supplied rows are rendered, so hosts
should provide a bounded history rather than an unbounded event log.

## Browser verification

From the repository root, with Node.js 22+ (built-in `WebSocket`) and Chrome,
Chromium or Edge installed:

```powershell
node --test tests/browser/test_dashboard_order.mjs tests/browser/test_dashboard.mjs tests/browser/test_dashboard_search.mjs
python -B -m pytest tests/test_workflow_dashboard_children.py::test_direct_actions_of_one_report -q -p no:cacheprovider
python -B -m pytest -q -p no:cacheprovider tests/test_dashboard_placed_action.py::test_follow_action_across_adoption
```

Set `PLAINA_BROWSER` to an executable path if it is outside the known platform
locations. `PLAINA_COMPONENT_ASSETS` optionally names an authoritative asset
directory containing `dashboard.js` and `dashboard.css`; missing assets fail
without falling back to checkout files. The suite creates an ephemeral loopback
static host and an isolated headless browser profile,
uses real mouse/keyboard events and checks rendering, filtering, missing metrics,
receipt/dispatch distinctions, clock updates, refresh stability, state ownership,
captured identity/error search, excluded placeholders and payloads, native
disclosure input, hostile strings and cleanup. Search scenarios also observe zero
network requests and host submission callbacks. Order scenarios cover native
pointer and Tab/arrow/Enter selection, stable ties and unknown starts, equivalent
timezone offsets, frozen and rejected refreshes, filters, returning snapshots,
retained disclosures/focus/scroll and independent mount cleanup with no requests.
Test diagnostics identify Node/Chromium versions, asset paths and served JS/CSS
SHA-256 hashes.
Missing prerequisites fail visibly; no browser scenarios are silently skipped.
The direct-children check runs two reports with deterministic provider bindings,
reopens the workspace through `WorkspaceServer`, and explicitly supplies one
`/api/telemetry` page to `mountWorkspace` via `setState`. It checks the visible
children against `RunHistory.page(parent=...)` and verifies that navigation leaves
persisted records and fixture calls unchanged. This is not a live provider test or
automatic telemetry delivery by the workspace shell.
The placed-action check runs the installed example with two fixture providers,
reopens the installed host and supplies one telemetry page to the workspace view.
It compares the two visible invocations with persisted history and checks that
filtering sends no requests and changes neither SQLite rows nor the fixture ledger.
The standalone browser suite supplies synthetic snapshots. The
[telemetry checks](telemetry.md#verification) also deliver canonical snapshots
from persisted succeeded executions and a child-process crash/reopen scenario
to the real dashboard. They verify literal `succeeded / accepted / observed` and
`interrupted / accepted / unknown` evidence, retaining unknown timing and usage.
The crash check compares persisted workspace records and independently read file
bytes before and after browser delivery to confirm the effect remains exactly
one. This is explicit fixture delivery; it does not establish a production host
transport or installed-wheel asset inclusion.
