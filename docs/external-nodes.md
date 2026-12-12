# External operations as nodes

Wrap a caller-supplied tool or complete harness with
`plaina.external_nodes.external_definition`. The resulting definition is an
ordinary explicitly executed Python leaf. It uses Runtime's existing capture,
topology, action routes, child slots, receipts and saved outputs. It adds no queue,
scheduler, retry policy or automatic continuation. Deterministic fixture tests
establish protocol behavior; they do not establish real-model competence.

## Bind and place

The host supplies an `ExternalOperation` through
`open_workspace(path, capabilities={"tool-v1": operation})`. Capability names
resolve only through `Context.capability(name)` during explicit execution.
Runtime copies the binding table at construction and fixes it for that host's
lifetime. The host owns the live provider, credentials and native resources.
Bindings are trusted Python capabilities, not a security sandbox.

The following uses a caller-supplied `provider` implementing the
[neutral contract](external-operations.md), with operation `transform`, Text
input/output `text`, and precondition `authorized`. Run against an installed
wheel so the Code record names its actual artifact. The example creates and
places a node but dispatches no work.

```python
import hashlib
from pathlib import Path
from uuid import uuid4

from plaina import external_nodes
from plaina.external_nodes import external_definition
from plaina.external_operations import ExternalOperation
from plaina.runtime import open_workspace

operation = ExternalOperation(provider, "transform")
runtime = open_workspace("./external-workspace", capabilities={"tool-v1": operation})

def command(op, args, command_id=None):
    receipt = runtime.invoke({"id": command_id or uuid4().hex, "op": op, "args": args})
    if receipt["error"] is not None:
        raise RuntimeError(receipt["error"]["code"])
    return receipt

try:
    root = command("composition.create", {"name": "Tools"})["refs"]["composition"]
    source = Path(external_nodes.__file__).read_bytes()
    artifact = runtime.describe()["artifact_sha256"]
    if artifact is None:
        raise RuntimeError("Use an installed wheel with artifact provenance")
    code = {"source": runtime.sources.retain(source),
            "sha256": hashlib.sha256(source).hexdigest(),
            "entrypoint": "execute_invoke", "artifact_sha256": artifact}
    body = external_definition(code, operation, "tool-v1")
    ref = command("definition.put", {"body": body})["refs"]["definition"]
    definition = {"ref": ref, "revision": runtime.inspect(ref)["revision"]}
    node = command("graph.edit", {
        "composition": root,
        "expected_revision": runtime.inspect(root)["body"]["graph_revision"],
        "edits": [{"kind": "add", "child": {
            "key": "tool", "definition": definition, "settings": {
                "preconditions": {"kind": "json", "value": {"authorized": True}}}}}]
    })["refs"]["tool"]
finally:
    runtime.close()
```

`external_definition(code, operation, capability, action="invoke")` changes only
the detached Code entrypoint. Retain this module's exact source bytes as above;
normal publication verifies the capture, digest and host artifact. The authored
definition contains only the capability name and detached description metadata.
Never put secrets in descriptions, inputs, handles, provider errors or outputs:
those records are intentionally retained. No callable or mutable provider object
is serialized.

The ordinary ports are:

| Port | Meaning |
| --- | --- |
| `run` | Explicit input action. |
| `binding` | Typed JSON configuration; its default pins capability name and complete description. |
| `preconditions` | Typed JSON configuration matching the provider's precondition schema. |
| `in.<name>` | Each provider input with its original tagged Value schema and provenance. |
| `out.<name>` | Each provider output, available only after native success. |
| `evidence` | JSON neutral-operation evidence, including request, dispatch observation and native outcome/handle. |

Prefixes allow an input and output to share a provider port name without colliding
with configuration ports. Settings and ordinary wires can supply inputs. Editing,
connecting, restoring, description and `evaluate` dispatch no work; evaluating an
explicit producer returns `activation_required`.

Precondition schemas use the same supported JSON Schema vocabulary as ordinary
ports. When the adapter wraps a precondition in the tagged JSON Value envelope,
it rebases local `$ref` pointers under the original schema so `$defs` references
retain their meaning at definition publication and execution.

## Run and read

Reattach the same pinned capability when reopening, then deliberately submit:

```python
runtime = open_workspace("./external-workspace", capabilities={"tool-v1": operation})
try:
    receipt = command("execution.submit", {
        "target": {"node": node, "port": "run"},
        "expected_definition": definition["revision"], "parent": None,
        "inputs": {"in.text": {"kind": "text", "value": "alpha beta"}}
    }, "deliberate-occurrence-1")
    local = runtime.inspect(receipt["refs"]["execution"])["body"]
    observation = runtime.read({"kind": "execution_output",
                               "execution": receipt["refs"]["execution"], "port": "evidence"})
    if "error" in observation:
        raise RuntimeError(local["error"]["code"])
    result = observation["value"]["value"]
    print(result["native"]["status"])
finally:
    runtime.close()
```

The local receipt acknowledges durable acceptance. Local `succeeded` means the
leaf returned validated evidence; inspect `result["native"]["status"]` for remote
completion. A declined precondition can produce local success with native failure.
Active, failed or unknown native work has no direct data output. A lost provider
response preserves unknown evidence without retrying. Reusing the same command
returns its receipt before any fresh input resolution; a new deliberate command
creates a new occurrence and can repeat an external consequence.

Inputs pin the binding, preconditions and data, and the closure pins code and
topology. Host bindings cannot be replaced in place; publish/adopt a definition
with a new binding name for a new provider revision. New occurrences read current
configuration. Earlier accepted calls retain their captured configuration and
old evidence stays inspectable. The provider must check actual current native
authority/revision at the consequence boundary.

Missing bindings, a non-operation capability or a different description refuse
before provider invocation. Inspect the local execution error and attach the
original pinned contract, or explicitly adopt a compatible new definition. The
generic Runtime may conservatively report possible dispatch for an effectful
leaf that failed before returning; that is not evidence of native acceptance.

## Inspect and cancel existing native work

Build separate ordinary definitions with `action="inspect"` or `action="cancel"`
and the same Code, operation and binding name. They have `run`, `binding`,
`evidence` and a JSON input `prior`. Supply the complete saved neutral evidence
as `prior`, through a result wire or an explicitly submitted JSON Value. Each
deliberate action retains a separate local execution and evidence observation;
it does not overwrite the original occurrence.

Inspection reads existing work. Cancellation requests cancellation and retains
the observed status; `running` remains active even after the request returns.
Neither action invokes the operation again. Unsupported lifecycle capabilities
refuse at declaration. The neutral `ExternalOperation.inspect` and `.cancel` APIs
raise `missing_reference` when no handle is available, before calling the provider;
they never fall back to invocation. Through an explicit effectful Runtime action
node, that Python exception is conservatively retained as a local
`interrupted`/`dispatch_unknown` execution, and reading its output reports
`execution_unsuccessful`. This generic Runtime classification means the leaf
crossed its dispatch boundary without a result; it does not mean the provider was
called or cancellation was requested. Reopen retains unresolved handles and sends
nothing. The host must explicitly restore the original provider contract to
reconcile old evidence; an unrelated current revision cannot claim the old run.

If the process exits before a leaf can retain its response, normal Runtime
recovery marks unfinished local execution interrupted/unknown. An unrecorded
native handle cannot be reconstructed by this adapter; reconcile through the
provider using the captured occurrence identity before risking another effect.

Run the focused protocol tests from the checkout:

```powershell
python -B -m pytest tests/test_external_nodes.py -q -o pythonpath=src
```
