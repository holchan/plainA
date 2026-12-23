# plainA boundaries

plainA owns a standalone node canvas and workspace. Its product responsibilities
are workspace persistence, files and archives, generic node definitions and ports,
composition, explicit triggers, concurrent execution and queue policies, browser
UI, tabs and telemetry. These are product requirements, not a claim that every
capability is already implemented. They do not depend on another product, an
adjacent source checkout or a conversational harness.

## Installed package contract

The package requires CPython 3.13 or later and has no runtime dependencies.
Development dependencies and the build backend are declared in `pyproject.toml`.
The wheel contains the runtime modules and browser assets; the source distribution
also contains public guides, examples and tests. Package checks rebuild a wheel
from the source distribution and exercise it in a fresh environment outside the
checkout, with no development packages installed.

Consumers use public `plaina` modules and the `plaina.local/1` runtime interface.
`describe()` reports operations, artifact identity, limits and disabled capabilities;
`require_capabilities` rejects incompatible interfaces or missing operations.
No private external subsystem or machine-local source path is a package contract.
See [development](development.md) for installation and checks.

The [loopback host](host.md) returns HTTP 204 (no icon) for GET and HEAD
requests targeting exactly `/favicon.ico`. The usual host, origin, path and
query checks apply. Unknown assets, including `//favicon.ico`, return 404.

## Current capabilities and ownership

- [Workspace and runtime](runtime.md): the foreground host owns persisted
  definitions, placed instances, state revisions, graph commands, explicit
  executions and their receipts. Definitions declare ports, effects and state.
  Accepted executions pin code and topology; instance state remains separately
  owned. Pure current-value evaluation does not play an explicit producer.
- [Files](files.md): FileStore owns registered Files, immutable source captures
  and recoverable publication journals. External files remain references; retained
  captures preserve the bytes consumed. Filesystem publication and the runtime
  database have separate documented durability boundaries.
- [Archives](archives.md): ZIP reading, selected text decoding, capture export and
  explicit publication use ordinary File references and owned outputs.
- [Events](events.md): change hints, pure selection/projection and an explicit
  trigger tick use public runtime commands. Inspection or matching alone submits
  no work. The caller owns occurrence identity and scheduling.
- [Queue policy](queue-policy.md): ordering and finite release plans operate on
  detached snapshots. A supplied queue adapter owns storage and atomic claims;
  the planner does not implement a durable queue or worker scheduler.
- [Durable queue](durable-queue.md) and [scheduler](scheduler.md): SQLite admission,
  revision-checked atomic claims, bounded leases and explicit settlement retain
  queue evidence. A separately started Scheduler bounds concurrent callbacks and
  local history. Unknown outcomes require readback and explicit reconciliation.
- [Browser components](view-components.md): Text drafts, literal preview, Play
  options and plain/raw output are installed assets. A host supplies draft and
  submission operations. Views do not own workspace truth or promise persistence.
- [Browser workspace](browser-workspace.md): the shell composes an editable
  canvas, tabs, palette, inspector and dashboard. Explicit Save/Load uses the
  supplied storage adapter (localStorage in the static page). The static page has
  no executor. [Autosave](autosave.md) is a separate opt-in presentation editor
  backed by host callbacks to revision-checked ViewStateStore; it saves neither
  node definitions nor drafts and does not execute work.
- [Telemetry](telemetry.md): bounded pages project canonical RunHistory records
  into dashboard observations, including direct-child filters and stable
  continuation across reopen. Missing timing/usage stays unknown. The host owns
  delivery and refresh; projection installs no collector or polling loop.
- [Text leaves](development.md#text-operations): `text`, `join` and `template`
  transform resolved strings without I/O or mutable module state. Node declaration
  adapters are provided separately in `plaina.definitions`.

Editing, previewing, connecting and restoring views must not submit work. Explicit
Play or a trigger creates an occurrence. Authored definitions, mutable instance
state, captured execution evidence and derived presentation remain distinct.
Unknown dispatch outcomes require reconciliation before a potentially duplicate
effect; a successful local receipt does not prove a remote consequence completed.

## Replaceable external workflows

The public-API example demonstrates an editable workflow in
[external-workflow](external-workflow.md). A composition captures source files,
uses ordinary text/data leaves, invokes the neutral `external_definition` node
through host-owned capability bindings, and retains the result through a normal
File retention leaf. The retention input uses the published external evidence
port's schema, preserving conservative wire validation. Adopting a compatible
node definition selects the provider for a later occurrence. Accepted execution closures retain code,
inputs and topology; a reopened host can inspect a retained provider handle and
continue from a matching explicit observation without re-invocation. The fixture
providers establish the adapter protocol only. They do not establish remote
exactly-once effects, authentication, native cancellation or model competence.

## Current runtime limits

The runtime executes synchronously in a foreground host. The separate bounded
`Scheduler` and `DurableQueue` APIs provide explicit admission, finite
concurrency, recovery and unknown-result reconciliation, but there is no
background scheduler automatically attached to a Workspace, automatic
continuation or forced interruption of trusted Python. Queue planning alone does
not establish a worker service.

The browser assets form an editable workspace shell with tabs, explicit Save/Load,
an autosave presentation component and a telemetry projection. The shell does
not create a server-side autosave subscription, scheduler, executor or polling
loop; hosts supply those operations and explicitly deliver state/results. Raw
change hints and execution records remain available, but do not establish an
end-to-end telemetry collector. Custom Python runs as trusted code, not in a
security sandbox. Native providers and external process integrations require
evidence at their own real boundaries before compatibility or lifecycle
guarantees can be claimed.
