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
- [Browser components](view-components.md): Text drafts, literal preview, Play
  options and plain/raw output are installed assets. A host supplies draft and
  submission operations. Views do not own workspace truth or promise persistence.
- [Text leaves](development.md#text-operations): `text`, `join` and `template`
  transform resolved strings without I/O or mutable module state. Node declaration
  adapters are provided separately in `plaina.definitions`.

Editing, previewing, connecting and restoring views must not submit work. Explicit
Play or a trigger creates an occurrence. Authored definitions, mutable instance
state, captured execution evidence and derived presentation remain distinct.
Unknown dispatch outcomes require reconciliation before a potentially duplicate
effect; a successful local receipt does not prove a remote consequence completed.

## Remaining product work

The current runtime executes synchronously in a foreground host. It has no
background scheduler, automatic continuation or forced interruption of trusted
Python. Concurrent execution and durable queue admission need their own tested
ownership and recovery boundaries; queue planning alone does not establish them.

Browser components do not yet form a complete canvas/editor application. Integrated
workspace autosave, tabs and telemetry UI remain product work. Raw change hints and
execution records are available, but do not establish an end-to-end telemetry
pipeline. Custom Python runs as trusted code, not in a security sandbox. Native
providers and external process integrations require evidence at their own real
boundaries before compatibility or lifecycle guarantees can be claimed.
