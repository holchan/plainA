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

`Telemetry(history).snapshot(limit=100, cursor=None, status=None, target=None, parent=None,
labels=None)` returns `{executions, next_cursor, through}`. It makes one
`RunHistory.page` query. Returned objects are detached and JSON-compatible.

- `limit` is an integer from 1 to 1,000. Empty selections return an empty
  `executions` array and a null continuation.
- Rows follow stable newest **creation** order, including individual composition
  children. Completion order does not reorder rows.
- `status` is an exact canonical status; `target` is an exact instance Ref.
  Both follow RunHistory validation. This differs from the dashboard's local
  search and status grouping, which only filter the supplied page.
- `parent` omitted or null includes roots and children. `"root"` selects only
  executions whose captured parent is null. An execution Ref selects precisely
  its direct children, excluding siblings, grandchildren and other occurrences
  of the same composition. A leaf's child selection is empty. Parent, status
  and target combine with AND; parent status does not determine child outcomes.
  Selection uses captured records, never current topology or recursive totals.
- Continuation cursors retain the workspace, filters and committed event
  boundary. Pass them unchanged with the same parent/status/target. New executions and
  later completions cannot enter or change an existing traversal. A fresh query
  without a cursor observes current history. Page size and display labels may
  change during continuation.
- Unrestricted calls retain version-1 cursors. Parent-filtered calls use
  RunHistory's existing version-2 cursor; telemetry adds no cursor format.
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

## Compose a snapshot read node

`telemetry_definition(code)` declares an ordinary retained-source Python leaf.
Capture the actual `plaina.telemetry` module bytes in FileStore and supply their
SHA-256, capture Ref and installed wheel `artifact_sha256` in `code`, as for other
[retained Python definitions](runtime.md). The helper selects `execute_snapshot`;
`definition.put` validates the source and artifact pins. Absolute public imports
allow the captured module to load through the existing `load_leaf` mechanism.

The node has empty state and defaults, `behavior="read"`, and only the
`local_read` effect. Its ports are:

| Port | Direction | Envelope |
| --- | --- | --- |
| `run` | action input | One null occurrence, submitted explicitly |
| `request` | required value input | `{"kind":"json","value":{...}}` |
| `value` | value output | `{"kind":"json","value":{"executions":[],"next_cursor":null,"through":"workspace:sequence"}}` |

The request object permits only `limit`, `cursor`, `status`, `target`, `parent` and
`labels`, with the direct API's defaults above. `{}` requests the default current
page. `labels` is null or an object of string labels. The Runtime passes each
value input in an Observation, so the retained entrypoint receives:

```python
inputs = {"request": {
    "value": {"kind": "json", "value": {"limit": 25, "status": "failed"}},
    "sources": []}}
# execute_snapshot returns a port map of tagged Values; Runtime adds provenance.
```

For example, place the snapshot node with the following settings, then connect
its `value` output to the existing `node_library` Select node's `input`, with
Select's `path` set to `{"kind":"json","value":["executions",0,"status"]}`.
Connect Select's `value` to Encode JSON's `input` to obtain JSON text:

```python
settings = {"request": {"kind": "json", "value": {"limit": 25}}}
# Snapshot.value -> Select.input -> Encode JSON.input
# For an empty page, select ["executions"] instead of indexing its first row.
```

The output uses the same generic tagged JSON schema as those consumers. A
request source wired to `request` must declare the same tagged object schema
as that port, following Runtime's conservative schema compatibility rule.

Browse roots, then explicitly select one occurrence's children:

```python
roots = telemetry.snapshot(parent="root", limit=25)
if roots["executions"]:
    occurrence = roots["executions"][0]["ref"]  # Choose an observed root.
    children = telemetry.snapshot(parent=occurrence, status="succeeded", limit=1)
    if children["next_cursor"] is not None:
        rest = telemetry.snapshot(parent=occurrence, status="succeeded",
                                  cursor=children["next_cursor"])
    # An exact target instance further narrows the direct-child selection.
    if children["executions"]:
        child_instance = children["executions"][0]["target"]["node"]
        selected = telemetry.snapshot(parent=occurrence, status="succeeded",
                                      target=child_instance)

    # An ordinary request producer emits the same selectors in tagged JSON.
    root_request = {"kind": "json", "value": {"parent": "root", "limit": 25}}
    child_request = {"kind": "json", "value": {
        "parent": occurrence, "status": "succeeded"}}
    # Edit the producer's request state, then evaluate or explicitly run the query.
```

Malformed parent shapes fail before history access. Valid-shaped missing,
foreign and non-execution references retain RunHistory's visible reference
errors. Changed, malformed or foreign continuations fail; correct the request
and reuse the original unchanged cursor to resume its historical boundary.

Existing persisted declarations keep their original request schema and reject
`parent` until explicitly adopted. Publish a new `telemetry_definition(code)`
with the retained candidate source/artifact pins, then use the existing
revision-checked `graph.edit` `adopt` edit for that child. For a wired request
producer, adopt a matching output schema through the same graph edit. There is
no automatic migration. Instance identity and historical outputs survive adoption.

Each read detaches and bounds its request before delegating exactly once to
`Telemetry(RunHistory(context.runtime.workspace)).snapshot`. It borrows the
already open workspace. It never reopens it, refreshes sources, submits work,
collects usage, replays effects or infers completion. Malformed envelopes and
unknown request fields fail before delegation; invalid selections, foreign or
changed cursors and storage failures propagate visibly. Request and response
JSON each use the serialization budgets: 1 MiB UTF-8, 64 container levels and
100,000 value occurrences (including object keys). Budget violations report
`size_limit`; other codec refusals report `invalid_selection`. Runtime's own
Observation and explicit-retention bounds also apply. Oversized results fail
without truncation or an empty-page substitute. The direct Python API retains
its existing row bound and compatibility.

The caller owns continuation: preserve the cursor **object** unchanged, along
with its parent/status/target filters. It remains bound to its original event boundary
across workspace reopen; a fresh request without a cursor observes new work.
Current evaluation is an unsaved observation. Only explicit `run` submission
retains the result as an execution output. Later work and changed request inputs
affect current/new observations; the saved output survives close/reopen and
command replay unchanged. Retaining this observation does not publish a file or
archive. Publication remains a separate explicit operation.

An unfiltered explicit query can include its own accepted/running record. Its
saved snapshot cannot observe the future completion of that occurrence; inspect
a later current page for that newer evidence. Target filters may select separate
producers without suppressing records implicitly. Receipt acceptance, execution
status, dispatch, parent evidence and unknown metrics keep their independent
meanings described above.

## Verification

From the repository root, build and install the candidate wheel into dedicated
temporary wheel/target directories as described in [development](development.md).
Use that installed target on `PYTHONPATH`; do not install into a shared dependency
cache. The retained-node suite requires the installed artifact identity:

```powershell
python -B -m pytest tests/test_telemetry_node.py tests/test_telemetry.py tests/test_run_history.py -q -s -p no:cacheprovider
node --test tests/browser/test_dashboard.mjs
```

The node suite retains actual installed module bytes, composes JSON consumers,
compares all persisted rows and independent effects across repeated and invalid
reads, continues pages across reopen, and checks saved output and command replay.
It also observes real child-process crash recovery without replaying the effect.
Its transparent query counter delegates to real RunHistory storage/validation.
The existing Python telemetry suite uses real temporary workspaces, persisted commands,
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
claim of a production host telemetry route.
