# External operations

Use `plaina.external_operations.ExternalOperation` to describe and deliberately
invoke an explicitly supplied tool or complete external harness. The same
contract covers an immediate result and a provider-owned run with later readback.
There is no provider registry, discovery, network client, runtime dependency,
scheduler, automatic retry or automatic continuation.

## Describe, prepare, invoke

Supply a provider object implementing `describe(operation_id)` and `invoke(request)`.
Description must be inert. Providers advertising inspection or cancellation also
implement `inspect(request)` or `cancel(request)`. Construction calls description
once and pins a detached copy; `describe()` subsequently returns that copy.
Construction, description, `preview()` and editing returned dictionaries dispatch
no operations. Only an explicit `invoke()` starts work.

For a supplied `provider` implementing the `count` operation in the test fixture:

```python
from plaina.external_operations import ExternalOperation

operation = ExternalOperation(provider, "count")
request = operation.preview("count-occurrence", {
    "text": {"value": {"kind": "text", "value": "small ordinary tool"}, "sources": []}
})
result = operation.invoke(request)
assert result["native"]["status"] == "succeeded"
assert result["native"]["outputs"]["count"]["value"]["value"] == 3
observation = operation.as_observation(result)
```

The provider description has these required fields:

| Field | Meaning |
| --- | --- |
| `provider_id`, `operation_id` | Stable provider and operation identities; substitution explicitly supplies a different provider. |
| `revision` | Native operation contract revision, captured as the request's `expected_revision`. |
| `inputs`, `outputs` | Maps of port names to supported JSON Schemas for runtime tagged **Values**. All inputs are required; native success requires every declared output. |
| `preconditions` | Supported JSON Schema for the request's native preconditions object. |
| `execution` | Existing runtime Behavior record; `behavior` must be `explicit`. Declare actual effects using the existing `local_read`, `local_commit`, `inference` vocabulary. |
| `capabilities` | Required booleans `inspect` and `cancel`. False means unsupported; a true capability requires a callable method. |

Schemas use the public [runtime](runtime.md) schema vocabulary. Input and output
port contents are ordinary runtime Observations (`value` plus `sources`), so tagged
Text, JSON, Ref and Capture values retain their existing meaning and provenance.
The contract does not dereference files or expand captures into text implicitly.
When publishing a composition or replacing an operation on a wired node, match
each connected port's schema exactly unless the receiving port declares `{}`.
This also applies to exposed composition inputs and outputs. Object member order
does not matter; array order does. Equal numbers such as `1` and `1.0` match,
but `true` and `1` (or `false` and `0`) differ even inside nested `const` or
`enum` values. A mismatch rejects the edit with `invalid_declaration`, leaving
the graph and provider binding unchanged. Submit a compatible edit with a new
command ID. Editing does not invoke either provider or change earlier execution
evidence.

`preview(invocation_id, inputs, preconditions={...})` validates and detaches a
request. Its exact fields are `provider_id`, `operation_id`, `invocation_id`,
`expected_revision`, `preconditions` and `inputs`. The caller owns occurrence
identity and retention. An ID correlates evidence; it does **not** promise native
idempotency. Calling `invoke` twice, even with identical IDs, dispatches twice.
Reconcile an ambiguous earlier attempt before deliberately submitting again.

An operation revision mismatch is rejected locally as `source_changed`. The
provider must also enforce the expected native revision, current permissions and
material preconditions at its actual consequence boundary. An editable preview or
an earlier local receipt grants no authority over changed native state.

## Preview a wired request

Publish two ordinary definitions for the same operation. Use a Code record for
the installed `plaina.external_operations` source for the preview and one for
`plaina.external_nodes` for the explicit invoke leaf:

```python
from plaina.external_operations import request_preview_definition
from plaina.external_nodes import external_definition

preview = request_preview_definition(preview_code, operation, "reports")
invoke = external_definition(invoke_code, operation, "reports")
```

For a tool taking a JSON manifest, wire the same Decode JSON output to both
`in.manifest` ports. Supply the same `preconditions` to both and connect a Text
label such as `draft-7` to the preview's `draft_id`. The preview copies the
invoke definition's constant binding and exact input schemas, including local
references. To switch tools, explicitly adopt both compatible definitions;
changing one placement does not change the other.

Evaluate the preview's `value` port with `frame: null` at `POST /api/evaluate`.
The tagged JSON payload is the complete request described above, including the
original input Observations and their sources. Its `invocation_id` is only the
draft label. Invalid preconditions or an oversized combined request return an
error without a partial draft. Correct the inputs and evaluate again.

If the declared port accepts JSON `null`, both nodes treat it as `{}` when
building the request. The empty object must also satisfy the declaration.
The captured input remains `null`; a raw `invoke` request still requires an
object for `preconditions`.

Each input Observation keeps its own source list intact. In the outer preview
Observation, independent inputs such as the manifest and draft label may
contribute their sources in either order. Readback of a retained preview
preserves the exact recorded order.

Evaluation uses the pinned declaration even after reopening without provider
capabilities. It creates no occurrence. To keep a draft, deliberately submit
the preview's `run` action and read that execution's `value` later. Its receipt
records local retention, not native approval. Neither path calls the provider.

Do not send the draft or reuse its label to invoke. Run the separate invoke
node with the matching host capability attached. It resolves its own inputs
and builds a fresh request using the accepted execution identity. Check
`evidence.native` for the provider's current decision, including any refusal
after permissions changed. Replaying the identical runtime command ID returns
the original receipt; that is not provider-side idempotency.

## Observe native lifecycle

Every provider method returns either `None` (no observation) or a native record:

| Field | Meaning |
| --- | --- |
| `provider_id`, `operation_id`, `invocation_id` | Must match the request. |
| `revision` | Observed native state revision, or explicit `null` when unavailable. This is separate from the pinned operation contract revision. |
| `handle` | Opaque bounded JSON continuation/readback handle, or explicit `null`. Keep credentials out of handles. |
| `status` | `unknown`, `accepted`, `running`, `succeeded`, `failed` or `cancelled`. These are provider observations. |
| `outputs` | Map of typed runtime Observations, or `null` if no outputs were observed. Partial outputs are allowed before success. |
| `error` | Existing runtime Error record, or `null`. Native failure requires error evidence; native success requires complete outputs and no error. |

The client returns a serializable evidence record with `contract` equal to
`plaina.external-operation/1`, the captured `request`, `dispatch`, `native` and
`error`. `dispatch: observed` means a valid correlated native response was
received; it does not imply completion. `error` at the outer level describes the
observation boundary. `native.error` describes an observed provider failure.

An exception after dispatch, a missing response or invalid provider data yields
`dispatch: unknown` and `native.status: unknown`. It never becomes inferred
success or definite native failure. Boundary errors use public categories such as
`dispatch_unknown`, `invalid_result` and `size_limit`. Exception text is excluded
from evidence. Provider-returned outputs/errors remain provider data: the provider
must keep secrets out of all serialized observations.

`inspect(result)` and `cancel(result)` route the captured request and native handle
to the corresponding provider method, adding the `handle` field to that method's
request. Neither method calls `invoke`. Repeated requests remain readback or
cancellation requests; native cancellation idempotency is the provider's concern.
Cancellation acknowledgement can return `running`; only native evidence can
establish `cancelled`. A lost readback retains the earlier handle while reporting
an unknown current outcome. If a readback omits a new handle, the earlier handle
remains available. Earlier evidence dictionaries are not mutated.

Unsupported lifecycle methods raise `ApiError` with `unsupported_operation`, even
if the provider happens to have a method. A supported method with no native handle
raises `missing_reference`. A lost invocation acknowledgement without a handle
requires reconciliation directly with the provider; the adapter cannot invent a
handle or safely retry the invocation.

## Ownership and restart

Providers own semantic state, native progression, precondition enforcement and
cancellation effects. Returned text is data: it is never evaluated as an
instruction, authority change or implicit continuation. Evidence records are
editable JSON, not authenticated provider statements. Passing an edited record
back for inspection reads the native provider again; it cannot rewrite native
state. Use a trusted retention boundary when original evidence matters.

The client has no lifecycle cache or durable store. Retain the versioned result
using the workspace's ordinary persistence boundary, then create a new
`ExternalOperation` with the explicitly supplied provider and the same operation
description revision. Pass the decoded result to `inspect` or `cancel`. The
provider must retain or independently recover its own state and honor the handle;
serializing a receipt does not reconstruct a harness. A changed description
revision is refused rather than silently interpreting old evidence with new types.

`as_observation(result)` wraps the result as an ordinary runtime JSON Observation
and combines its input/output source references. An ordinary node can return this
value through its declared JSON port. A local execution can succeed because it
captured evidence while the external status remains `accepted`, `running` or
`unknown`. Neither a canvas acceptance receipt nor local execution success proves
native completion. This module supplies the contract and evidence conversion;
it does not install node definitions or a special execution path.

## Bounds and verification

Records and converted Observations are limited to 65,536 UTF-8 bytes, 32 container
levels and 10,000 value occurrences. Requests/descriptions are limited to 16,384
bytes, 24 levels and 4,096 occurrences; provider-native observations (including
any retained handle added to a readback) to 32,768 bytes with the same
depth/occurrence limits. Locally synthesized unknown envelopes use the enclosing
record budget: replacing a short native revision with `null` can make them larger
than the provider response. They contain only correlated identity, the complete
retained handle, unknown status and null revision/outputs/error. Such evidence
remains usable by `inspect`, `cancel` and `as_observation` after JSON retention
and a new client, including when the prior native response filled its byte limit.
There are at most 32 input/output ports, with
nonempty names and identity strings of at most 256 characters. The existing
[serialization](serialization.md) boundary rejects non-finite numbers, unsupported
objects, cycles and invalid Unicode. Oversized data is rejected, never truncated
into success-shaped evidence. Providers should return bounded references rather
than entire logs or transcripts. Provider call duration is owned by the injected
provider/host; this synchronous contract does not forcibly interrupt Python.

From the repository root in its configured Python environment, run:

```powershell
python -B -m pytest tests/test_external_operations.py -q -o pythonpath=src
```

With `PYTHONPATH` pointing to an isolated installation of the candidate wheel,
run `python -B -m pytest tests/test_workflow_request_preview.py -q -p no:cacheprovider`
for the loopback preview, adoption, retention, reopen and refusal scenarios.

The two independent deterministic fixture providers cover an immediate word-count
tool and a stateful build harness, including inert editing, native preconditions,
external progress, restart/readback, repeated cancellation, lost acknowledgements,
bounded observations and a real runtime/SQLite reopen. Fixtures establish this
protocol's behavior, not real-model competence, native tool conformance or a
production provider's cancellation and recovery guarantees.
