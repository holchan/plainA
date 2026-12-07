# plainA boundaries

The current package provides three pure Python operations in `plaina.text`:
`text`, `join` and `template`. They preserve a supplied string, join ordered
strings and substitute named text values. Applications can call and compose them
directly; see [development](development.md) for installation, signatures, errors
and runnable examples.

## Package and state ownership

plainA requires CPython 3.13 or later and has no runtime dependencies. It does not
import or require plainO. The Python functions have no mutable module state, file
access, provider calls or implicit input resolution. The caller supplies resolved
strings and owns drafts, storage and delivery. Calls return strings or raise
validation errors; they do not create activations or capture source revisions.

The wheel contains the runtime package. The source distribution also includes
public guides, examples and tests, so it can be used to edit the Python leaves
and rebuild a wheel. Direct Python composition is the available extension path;
there is no node registration API or execution-context adapter in this package.

## Workspace direction and current limits

plainA is intended to provide node definitions, composition, values/references,
activation, workspace persistence, resource/process operations and composable
presentation. That workspace is not implemented here: there is no canvas, graph
Play, autosave, persisted instance state, source-revision capture or conversational
harness. The Text functions alone do not supply these capabilities.

In the node model, authored definitions, mutable instance state and an activation's
captured inputs and implementation revision have distinct roles. The
[definition boundary](development.md#definition-boundary-and-current-limits)
describes the intended pure-leaf declarations and the missing registry binding.
plainO is intended to consume public plainA operations as a separate package;
compatibility with a plainO harness is not established by direct Text calls.
