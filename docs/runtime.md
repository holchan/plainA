# Explicit graph execution

`from plaina.runtime import open_workspace` opens one foreground workspace host.
Text, ordered Join and explicit Output work without a conversational harness.
Opening, editing, previewing and reopening never play an explicit producer.

The runtime provides the `plaina.local/1` interface.
`describe()` reports available operations, limits and disabled capabilities.
`require_capabilities(runtime, interface_sha256, operations)` rejects a mismatched
interface checksum or unavailable required operation before author code runs.
The optional composition entry action changes the interface checksum. This runtime
accepts previously supported pins for existing calls, including receipt recovery
with `309acdcc405f5bee0d0368679ba35f2f56acbbd718259024d3ed87d3d581e416`. Persisted
declarations need no migration. To require specific
edit commands, use `require_capabilities(runtime, INTERFACE_SHA256, ["graph.edit"],
graph_edits=["settings", "disconnect", "unroute"])`, importing `INTERFACE_SHA256` from
`plaina.api`. Missing edit capabilities return `unsupported_operation`.
`describe()["capabilities"]["graph_edits"]` lists supported edit kinds.

## Run the example

Install a plainA wheel containing `plaina.text`, `plaina.sources` and the runtime
in a local virtual environment. Run from the repository with that environment's
Python:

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
The example uses the package's Text/Join leaves through a declaration adapter;
Output is an ordinary Python leaf captured from the example's own source.

An installed local wheel's pip `direct_url.json` supplies its artifact SHA256.
An editable installation reports `artifact_sha256=None`. Python definitions in
an installed wheel host must name that actual artifact. The example requires
this installed provenance.
This identifies the host wheel, not every dependency or an isolated environment.
Reopened code requiring a different host artifact refuses before loading it;
automatic dependency/environment restoration is not implemented.

## Public operations

Methods accept detached JSON records (or the small dataclass records from
`plaina.api`) and return dictionaries. `encode`/`decode` use strict
UTF-8, finite JSON, unique object keys, bounded bytes/depth and closed record
fields. Failures have `{error: {code, message, refs, evidence}}`; rejected commands
carry the Error directly in their Receipt. A receipt acknowledges durable local
acceptance, not terminal execution or remote acknowledgement.

| Method | Behavior |
| --- | --- |
| `inspect(ref)` | Detached object, immutable definition/closure, File/capture or execution snapshot and committed change cursor. |
| `evaluate(port, frame=None)` | Current pure/read values, with transitive declaration checks before leaf code. An explicit dependency always needs activation, even after a prior success. |
| `read(request)` | Current declared state, current File, retained capture, saved execution output or local command receipt. Saved output never recomputes a producer. |
| `invoke(command)` | Definition publication, composition creation, graph edits, one-cell state CAS, rename, explicit submit and available File commands. |
| `changes(cursor=None, limit=100)` | At most 1,000 hints per call; invalid/foreign/future cursors request reset and reinspection. Hints are not a trigger or durable delivery promise. |

`composition.create` returns an empty editable composition. `definition.put`
returns an immutable definition ref; inspect it to obtain its revision.
`graph.edit` supports add/connect/disconnect/route/unroute/adopt/settings. Added instances appear in the
Receipt's named refs and the composition snapshot's children map. Connections
use explicit unique `order` values at each input. A `many` input is passed to a
leaf as one Observation: a tagged JSON list of the ordered tagged Values, with
their combined sources. `Port.type` validates each element. Explicit submission
of a `many` input is currently unsupported; use graph bindings. Many output
ports are refused at declaration time.

### Run a named action on an editable composition

Check `runtime.describe()["capabilities"].get("composition_entry_action", False)`
before using `entry_action`. With only `name`, a new composition has no ports.
An `entry_action` is a nonempty string and declares exactly one input action
with null type and cardinality `one`. It creates no routes. Submitting that
action follows only authored routes, never every node on the page.

For example, start with `title_definition`, a published Text DefinitionRef
(`{"ref": ref, "revision": runtime.inspect(ref)["revision"]}`). Send these
commands via `runtime.invoke` or post the same records to `/api/command`:

```python
created = runtime.invoke({"id": "report", "op": "composition.create",
                          "args": {"name": "Report", "entry_action": "build"}})
root = created["refs"]["composition"]
page = runtime.inspect(root)["body"]
wired = runtime.invoke({"id": "wire-title", "op": "graph.edit", "args": {
    "composition": root, "expected_revision": page["graph_revision"],
    "edits": [
        {"kind": "add", "child": {"key": "title", "definition": title_definition,
          "settings": {}, "initial_state": {"text": "Report title"}}},
        {"kind": "route", "route": {"edge": "produce", "gate": None,
          "source": {"child": "$entry", "port": "build"},
          "target": {"child": "title", "port": "run"}}},
    ]}})
if wired["error"]:
    raise RuntimeError(wired["error"])
page = runtime.inspect(root)["body"]
submission = {"id": "build-1", "op": "execution.submit", "args": {
    "target": {"node": root, "port": "build"}, "inputs": {}, "parent": None,
    "expected_definition": page["definition"]["revision"]}}
receipt = runtime.invoke(submission)
```

Use the graph revision for editing and the resulting definition revision for
submission. A stale revision returns `conflict`; submitting an undeclared
action returns `missing_port`. Neither admits an execution. Reinspect before
correcting the command with a fresh ID. An identical `build-1` delivery returns
the original receipt, not a second occurrence.

After reopening, recover `build-1` as described below. Its execution ref names
the **root**. Inspect that execution's `closure` ref for the captured graph.
Use `RunHistory(runtime.workspace).page(parent=root_execution)` from
`plaina.run_history` or `/api/telemetry` to find the child with parent edge
`produce`, iteration `0`. Read `execution_output` on the **child** (`value`
for Text, `evidence` for an external operation). A later `adopt` edit can
replace a compatible external definition for the next deliberate submission;
it does not change the earlier closure, consumed observations or provider result.
The embedding host supplies live operations via `open_workspace(..., capabilities=...)`;
reading saved evidence requires no live provider.

### Recover a lost command acknowledgement

Keep the workspace ID and exact command ID before submitting. If the reply is
lost, reopen the same workspace and pass this request to `runtime.read` or
`POST /api/read` instead of posting the command again:

```json
{"kind":"command_receipt","workspace":"workspace-example","command_id":"report-pending-1"}
```

Replace `workspace-example` with the original workspace ID. Both IDs must be
nonempty strings; whitespace is significant. Extra or malformed fields return
`invalid_command` (400), and a different workspace returns `missing_reference`
(404). Require the current interface pin or the receipt-read pin above with
`require_capabilities` when relying on this read.

The JSON observation has empty `sources`. Its `value.value` contains `workspace`,
`command_id` and `receipt`. A stored receipt reports `command_id`, `disposition`
(`accepted` or `rejected`), `refs`, the original `cursor` and `error_code`, not
the inputs, provider handle or error message. A `null` receipt means no decision
is recorded yet, not rejection or permission to retry. Reconcile uncertain effects
before attempting further work.

For an accepted external node submission, use the returned execution Ref to
read the saved evidence separately:

```python
receipt = result["value"]["value"]["receipt"]
if receipt and receipt["disposition"] == "accepted" and "execution" in receipt["refs"]:
    evidence = runtime.read({"kind": "execution_output",
                             "execution": receipt["refs"]["execution"], "port": "evidence"})
```

Local acceptance does not prove execution success. Even a saved native status
of `accepted` with a job handle is not proof of remote completion. Neither
read invokes the provider, checks live status or schedules a retry.

### Correct persisted connections

Select a binding from `inspect(composition)["body"]["graph"]["bindings"]`.
`disconnect` requires that complete Binding record: `source`, `target`, `order`
and `read` must all match. `unroute` selects exactly one action by its existing
unique `edge` string, irrespective of its endpoints or gate. Removal preserves
the other bindings' list order and numeric orders, and the remaining action
records and identities. It does not delete nodes, state cells or artifacts.

For example, given an editable `composition` ref and a selected `old_binding`
feeding the one-input Output, replace its wire atomically:

```python
snapshot = runtime.inspect(composition)
receipt = runtime.invoke({
    "id": "replace-output-wire", "op": "graph.edit",
    "args": {
        "composition": composition,
        "expected_revision": snapshot["body"]["graph_revision"],
        "edits": [
            {"kind": "disconnect", "binding": old_binding},
            {"kind": "connect", "binding": {
                "source": {"child": "replacement", "port": "value"},
                "target": {"child": "output", "port": "input"},
                "order": 0, "read": "current"}},
        ],
    },
})
```

To remove an action route instead, use a fresh command id, the current graph
revision, and `"edits": [{"kind": "unroute", "edge": "write"}]`. To remove
just a value connection, use only the `disconnect` edit from the example.
Editing creates no execution or file effect. A subsequent explicit submit uses
the replacement wire; a saved output continues to return its original value.

Edits apply in request order within one revision-checked workspace transaction;
the final graph must validate. A connect/disconnect replacement can therefore
temporarily have two wires in the batch. Unknown selectors or a second removal
of the same connection return `missing_reference`. A stale `expected_revision`
returns `conflict`. Invalid final topology returns `invalid_declaration`.
Any failure rolls back the entire batch, including added instances, state and
enclosing definition/graph revisions. Concurrent edits starting from the same
revision have at most one winner. Inspect the new revision before trying again
with a fresh id. Retrying an identical accepted command returns its original
receipt even after later edits or reopen; changing its payload while reusing
its id returns `command_conflict`.

Accepted executions retain their immutable code and topology closure. Removing
a route from the authored graph does not remove it from an already accepted
execution: that execution can still dispatch its captured child. Subsequent
root submissions use the edited topology. Historical execution outputs and
closure snapshots remain readable after closing and reopening the workspace;
instance identities and state cells survive connection edits.

### Replace placed node settings

Use a `settings` edit to correct one existing direct child's authored overrides.
The edit has exactly `kind`, `child` (the child's key), and `settings` (a complete
JSON object). This replaces all overrides; it does not merge a patch. For example,
given a composition containing `join` and `template` children:

```python
snapshot = runtime.inspect(composition)
receipt = runtime.invoke({
    "id": "correct-node-settings", "op": "graph.edit",
    "args": {
        "composition": composition,
        "expected_revision": snapshot["body"]["graph_revision"],
        "edits": [
            {"kind": "settings", "child": "join",
             "settings": {"separator": " 🧭\n"}},
            {"kind": "settings", "child": "template", "settings": {
                "pattern": {"kind": "text", "value": "Hello ${name}"},
                "values": {"kind": "json", "value": {"name": "世界"}}}},
        ],
    },
})
```

Join's `separator` is raw leaf configuration. Template's `pattern` and `values`
are tagged literal inputs for declared value ports. Settings retain both forms;
they are not instance state, and this edit adds no new settings schema. Literal
values are validated when resolved through their ports; raw configuration is
interpreted by the leaf. Ordinary bindings take precedence over literal settings.
To expose a corrected fallback atomically, include its `settings` edit and the
complete `disconnect` selector for the old binding in the same batch.

`"settings": {}` removes all authored overrides and restores the selected
definition's defaults. Join then uses its default empty separator; a Template
without default literals or bindings refuses evaluation with `missing_port`.
The authored graph stores just the replacement overrides; the instance stores
the final definition defaults overlaid by those overrides. If the batch also
adopts a definition for that child, both edit orders use the final definition's
defaults and the final replacement overrides.
An `add` followed by `settings` for that child in the same batch uses the
replacement overrides for its first placement. The registered request retains
the original `add` declaration for command replay.

Settings edits preserve child refs, accepted names, state values and revisions,
descendants, other children's settings and wiring. They launch no leaf and
create no execution or file effect. The revised composition definition propagates
through its owners, so a new placement from the revised enclosing definition
gets the corrected authored overrides with independent instance identities.

The same graph revision and atomic rollback rules apply as for connection edits.
An unknown child key returns `missing_reference`; a stale graph revision returns
`conflict`. Malformed/non-JSON settings return sanitized public validation errors;
size and depth limits still apply. An invalid later edit or adoption incompatible
with retained state rolls back all settings, graph and enclosing definition
changes. Inspect the current revision, correct the request and use a fresh command
id. Registered rejected commands retain their original rejection receipts;
accepted identical retries return the original receipt after reopen, and changed
payloads reusing an id return `command_conflict`.

Accepted closures retain the original effective settings. Inputs resolved from
that captured closure use its literals even if the child starts after a settings
edit; a new root uses the replacement. Saved outputs and consumed observations
remain unchanged and readable after reopen. A root whose ownership definition
changes during input resolution is refused with `conflict` before dispatch.
This capture applies to resolved inputs: a trusted leaf calling public `inspect`
directly still observes current instance settings. For example, Join's adapter
reads its raw separator through current inspection; arbitrary direct reads are
not frozen by a closure.

### Adopt revised defaults

An `adopt` edit alone refreshes the existing placement's effective settings:
the adopted definition's defaults are overlaid by the final authored
`Child.settings` in the governing composition. No separate `settings` edit is
required. For example, adopting a Join definition whose default separator changes
from `""` to `" / "` changes a placement without a separator override; a sibling
with an authored `"separator": " | "` keeps that separator. Settings are rebuilt,
so removed defaults and removed authored overrides leave no stale effective keys.
Explicit overrides, including null, false, zero, empty strings, lists and objects,
take precedence over defaults.

When adopting a composition, its child declarations govern existing descendants'
overrides recursively, together with each adopted child's defaults. This also
refreshes a descendant whose definition reference stays the same but whose
authored overrides change. New descendants use ordinary instantiation. A fresh
placement from the revised enclosing definition gets the same settings with
independent identities. Adoption preserves existing identities, accepted names,
ownership and state values/revisions; incompatible retained state or an invalid
final graph rolls back the entire edit batch.

Adoption creates no execution or file effect. Accepted closures keep their
original settings and resolved literal inputs, including when a child consumes
them after adoption. Saved outputs and consumed observations survive reopen.
Later roots use the revised settings. Public `inspect` remains a current read:
Join's adapter still reads its separator through live inspection, so a closure
does not freeze arbitrary direct leaf inspection.

### State and definition revisions

An exposed input can distribute to several children. Its destination cannot also
receive a binding or another exposure, including from a different outer input.
Use ordered bindings to combine values at a `many` input; exposures do not
declare a combination order.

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

After resolving a root's inputs, acceptance checks the captured ownership tree's
definition references and consumed state revisions again inside its transaction.
A concurrent definition/graph adoption or consumed-state change returns
`conflict` before an execution is accepted or dispatched. Retry with a new
command after inspecting current inputs. Children of an already accepted root
continue to use that root's pinned code/topology.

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

Hosts may explicitly supply `capabilities={name: live_object}` to
`open_workspace`. Runtime copies and fixes this name table for that host's
lifetime; it never serializes the live objects. `Context.capability(name)` resolves
a binding only during explicit execution, refusing absent bindings or preview
access. Trusted leaves own capability-specific validation. The
[external node adapter](external-nodes.md) uses this seam to wrap ordinary tools
or complete harnesses with typed captured inputs and durable neutral evidence.
Its Run, Inspect and Cancel leaves use the same execution path as other Python
leaves. Local success records evidence; provider status separately reports native
completion. Reopening does not restore live capabilities or replay operations.

Python source must already be an immutable retained UTF-8 capture with the
declared digest. The runtime stores its exact bytes before publishing the
definition and loads modules lazily, outside writer transactions. Modules cache
by source/environment artifact per host process; placements can share globals
and imported dependency modules. Fresh processes reset globals. Only the
declared, independently copied state cells persist. Running closures retain old
callables/topology while later consumption boundaries read current state.

Every new definition publication validates its named capture and digest, even
when the same code is already cached. Missing/foreign captures reject through
the File reader; mismatched bytes or substituted capture observations return
`integrity_error`. Previously accepted closures retain their stored code bytes.

Compositions run acyclic action routes from `$entry/<action>` and
`child/$succeeded`. Optional pure equality gates choose routes. A result binding
selects the child execution in that exact running composition frame; it cannot
select a last result or start a child. Conditional exposed outputs must select
exactly one source. No implicit cyclic pull/action graph is accepted.

Pure/read compositions can preview current conditional outputs without an
execution; each gate resolves against the composition that declares it, including
nested compositions. Zero or multiple selected outputs return `invalid_result`.
Result access still requires the exact running frame.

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

Workspace format 2 maintains a derived index of unfinished execution identities
in the same transaction as each execution record. Reopen fetches and decodes
only those bodies, at most 32 per recovery transaction; completed payloads and
history remain unchanged on disk. The first open of format 1 migrates once:
SQLite scans current execution bodies to construct the index without loading
completed payloads into Python. Old readers refuse format 2; future formats
remain unsupported. This bounds decoded recovery work per batch, not total
workspace storage or the cost of that one-time migration.

Streams, steer, Work/wake, external write effects, interrupt/resume, deletion of
retained artifacts, mutable file append, multi-owner transactions and cross-owner
draft clearing are unsupported. Their absence does not prevent Text/output.

## Runtime tests

With the complete wheel installed, run sequentially:

```powershell
python -B -m pytest tests/test_graph_adoption_settings.py tests/test_graph_settings.py tests/test_graph_edits.py tests/test_runtime.py tests/test_definitions.py tests/test_workspace.py -q -p no:cacheprovider
```

The tests exercise declarations, source validation, SQLite state conflicts,
child slots and budgets, conditional previews, definition edits, and recovery.
File tests require `plaina.sources`; Text adapter tests require `plaina.text`.
They use deterministic Python leaves and do not contact a model provider.
