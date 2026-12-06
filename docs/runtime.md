# Explicit graph execution

`from plaina.runtime import open_workspace` opens one foreground workspace host.
Text, ordered Join and explicit Output work without a conversational harness.
Opening, editing, previewing and reopening never play an explicit producer.

This implementation consumes the accepted `plaina.local/1` record contract,
interface SHA256 `e30c041e48703339a64c84fc817d5ed79d9ce14004eb0f98ff8e048f7c88dfa3`.
It implements a bounded subset, not every capability described by the pin.
`describe()` reports available operations, limits and disabled capabilities.
`require_capabilities(runtime, interface_sha256, operations)` rejects a mismatched
pin or unavailable required operation before author code runs.

## Run the example

Install a wheel containing the package author's `plaina.text`, the separately
owned `plaina.sources` and these runtime modules in a local virtual environment.
Run from the repository with that environment's Python and no sibling imports:

```powershell
python examples/graph.py ./scratch-graph
python examples/graph.py ./scratch-graph --play p1
python examples/graph.py ./scratch-graph --play p1
python examples/graph.py ./scratch-graph --play p2
```

Every command previews `alphabeta`. The first creates no output file. The next
three leave exactly two `alphabeta` lines in `scratch-graph/output.txt`: the
second `p1` invocation retrieves its saved receipt without rereading upstream
values or appending again. Each invocation above is a fresh Python process.
The example uses real package Text/Join leaves through a declaration adapter;
Output is an ordinary Python leaf captured from the example's own source.

An installed local wheel's pip `direct_url.json` supplies its artifact SHA256.
An editable/source distribution reports `artifact_sha256=None`; it does not
pretend to establish a wheel pin. Python definitions in an installed wheel host
must name that actual artifact. The example requires this installed provenance.
This identifies the host wheel, not every dependency or an isolated environment.
Reopened code requiring a different host artifact refuses before loading it;
automatic dependency/environment restoration is not implemented.

## Public operations

Methods accept detached JSON records (or the small dataclass records from
`plaina.api`) and return the pinned dictionaries. `encode`/`decode` use strict
UTF-8, finite JSON, unique object keys, bounded bytes/depth and closed record
fields. Failures have `{error: {code, message, refs, evidence}}`; rejected commands
carry the Error directly in their Receipt. A receipt acknowledges durable local
acceptance, not terminal execution or remote acknowledgement.

| Method | Behavior |
| --- | --- |
| `inspect(ref)` | Detached object, immutable definition/closure, File/capture or execution snapshot and committed change cursor. |
| `evaluate(port, frame=None)` | Current pure/read values, with transitive declaration checks before leaf code. An explicit dependency always needs activation, even after a prior success. |
| `read(request)` | Current declared state, current File, retained capture or saved execution output. Saved output never recomputes a producer. |
| `invoke(command)` | Definition publication, composition creation, graph edits, one-cell state CAS, rename, explicit submit and available File commands. |
| `changes(cursor=None, limit=100)` | At most 1,000 hints per call; invalid/foreign/future cursors request reset and reinspection. Hints are not a trigger or durable delivery promise. |

`composition.create` returns an empty editable composition. `definition.put`
returns an immutable definition ref; inspect it to obtain its revision.
`graph.edit` supports add/connect/route/adopt only. Added instances appear in the
Receipt's named refs and the composition snapshot's children map. Connections
use explicit unique `order` values at each input. A `many` input is passed to a
leaf as one Observation: a tagged JSON list of the ordered tagged Values, with
their combined sources. `Port.type` validates each element. Explicit submission
of a `many` input is currently unsupported; use graph bindings. Many output
ports are refused at declaration time in this slice.

Each instance snapshot exposes `metadata_revision`, `state_revision`, and, for
compositions, `graph_revision`. Use the corresponding token for rename, state
CAS and graph edits; the general Snapshot revision and change cursor are not
interchangeable with these tokens. Rename changes the accepted name only. A Text
instance owns its own `{text}` state/draft. State replacement cannot rename an
object or replace its graph, settings, definition or another owner's state.

Definitions must declare behavior, effects, state schema and initial state.
Unknown effects/schema keywords and invalid defaults/initial states reject before
loading Python. Schema references are local and self-contained; the supported
vocabulary is the interface's bounded draft 2020-12 subset. Graph binding schemas
must be structurally equal unless the target schema is `{}`; equivalent but
differently written schemas can therefore be conservatively refused. Adoption
validates retained state and connections; it never resets state to make an
incompatible definition fit. Nested edits update the enclosing authored
definition references for subsequent roots while active closures stay immutable.

## Leaves, frames and limits

The trusted leaf ABI is `execute(context, inputs) -> outputs`. Context supplies
the public Runtime, instance ref, nullable execution ref and captured definition
ref. A leaf evaluated inside a running composition receives that frame's
execution ref, so it can inspect public ancestor snapshots; an unframed preview
receives null. Inputs are Observations; outputs are tagged Values or Observations keyed by
declared output port. Input sources and the definition revision propagate into
saved outputs. Output/schema errors fail the occurrence; arbitrary exception
payloads are not persisted, because they can contain sensitive request data.

Current evaluation cannot submit workspace commands through Context's Runtime.
A pure declaration cannot use its public File reader for a live read. These are
API guards for trusted authors, not Python isolation: direct OS calls/imports
remain possible and declarations do not prove functional purity or tenant safety.

Python source must already be an immutable retained UTF-8 capture with the
declared digest. The runtime stores its exact bytes before publishing the
definition and loads modules lazily, outside writer transactions. Modules cache
by source/environment artifact per host process; placements can share globals
and imported dependency modules. Fresh processes reset globals. Only the
declared, independently copied state cells persist. Running closures retain old
callables/topology while later consumption boundaries read current state.

Compositions run acyclic action routes from `$entry/<action>` and
`child/$succeeded`. Optional pure equality gates choose routes. A result binding
selects the child execution in that exact running composition frame; it cannot
select a last result or start a child. Conditional exposed outputs must select
exactly one source. No implicit cyclic pull/action graph is accepted.

`repeat` is the native generic loop, identified by a capture of this runtime's
source and entrypoint `repeat`. It owns one body composition with
`run(carry, index) -> step`; `step` is `again(carry)` or `done(value)`. It contains
no model, tool or conversation policy. Child acceptance atomically reserves its
declared parent/edge/iteration slot and charges ancestor budgets. A duplicate
command returns its old occurrence first; another command for the same slot
fails `child_conflict`. Forged or non-running parents fail `invalid_child`.

Host ceilings are two iterations, eight descendants, four execution/containment
levels, 128 captured instances, 1 MiB retained values and 30 seconds for new
admission. A repeat can tighten its limits. These limits stop new work; trusted
Python and already dispatched calls cannot be forcibly interrupted by this
synchronous runtime. There is no background scheduler, automatic continuation
or implicit retry.

## Persistence and recovery

The canonical database is `.plaina/workspace.sqlite3` (SQLite WAL, FULL sync).
Separate object/state/graph revisions, code bytes, receipts, child slots,
execution budgets and targeted history rows replace whole-workspace JSON saves.
An OS lock permits one foreground host per workspace; threads can submit/CAS
through that host. One-owner CAS and child acceptance use short SQLite writer
transactions. Source reads, retention through FileStore, module loading and all
leaf work happen outside runtime writer locks.

`plaina.sources.FileStore(root, workspace_id)` is discovered when installed.
The internal binding calls its `handle(op, args, operation_id=...)`,
`inspect(ref) -> (revision, body)`, `read(request)` and `retain(bytes, ...)` methods.
Runtime owns owner validation, command identities, receipts and change cursors;
FileStore owns File/capture publication and recovery in that same database.
Its derivation refs are captures only; execution Observations separately retain
state and definition sources. No second File service or chat store is supplied.
Without that module, describe omits File operations and calls refuse explicitly.
Tests may bind an explicit in-memory source operation port; that is unit evidence.

Text inputs are retained as exact bytes through FileStore before occurrence
acceptance, with their capture sources attached to the consumed Observation.
Unreachable captures may remain if acceptance subsequently fails. File creation
and runtime receipt publication are separate recoverable commits. A reserved
command fingerprint prevents reuse for another operation across that gap;
FileStore's stable operation id recovers its original result before a new live
read. This is not a multi-owner transaction or send-and-schedule atomicity.

An accepted execution transitions to running and then succeeded/failed/interrupted.
Saved outputs publish only after validation and retention. Inference/local-commit
Python leaves record possible dispatch before loading/calling user code. A lost
acknowledgement or process exit remains interrupted/unknown. Reopening marks
unfinished local executions interrupted and sends nothing. Inspect/reconcile
unknown effects explicitly; using a new id may duplicate a real consequence.

Streams, steer, Work/wake, external write effects, interrupt/resume, deletion of
retained artifacts, mutable file append, multi-owner transactions and cross-owner
draft clearing are unsupported. Their absence does not prevent Text/output.

## Verification scope

With the complete wheel installed, run sequentially:

```powershell
python -m pytest tests/test_definitions.py tests/test_runtime.py tests/test_workspace.py -q
```

The tests cover strict declarations/codecs, external sink observations, real
SQLite CAS races, child slots/budgets, source edits during active execution,
fresh-process retry/crash/reopen, real package Text adaptation and real File
retention/selection. The File tests require the actual installed File module;
missing prerequisites are failures, not skipped evidence. Generic execution
fixtures use simulated leaves/operation ports, not a live provider.

Disposable source assemblies and local wheel/example checks do not qualify a
merged plainA/plainO pair. Independent merged-tree, consumer, browser, live
provider and long-history/performance qualification remain separate work.
