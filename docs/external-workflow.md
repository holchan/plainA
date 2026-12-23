# Replaceable external workspace workflow

`examples/external_workflow.py` is a complete public-API composition. It captures
an external manifest and the Python sources used by the graph, decodes the
manifest, invokes an explicitly selected external operation, and writes an
immutable report File. The graph is an ordinary composition: it has editable
children, typed ports, ordered bindings and action routes. Its external child is
the neutral `external_definition` node; the host binds live providers by name.

Install the candidate wheel as described in [development](development.md), then
copy `examples/external_workflow.py` to an empty consumer directory outside the
checkout. In that directory, using the installed environment's Python:

```powershell
Set-Content manifest.json '{"message":"alpha beta","values":[2,3,7]}' -Encoding ascii
python -B external_workflow.py workspace --manifest manifest.json
python -B external_workflow.py workspace --play first
python -B external_workflow.py workspace --provider harness --edit-id choose-harness
$accepted = python -B external_workflow.py workspace --play deferred-1
$accepted
$evidence = ($accepted | Where-Object { $_.StartsWith('Evidence: ') }).Substring(10)
Set-Content accepted.json $evidence -Encoding ascii
```

The two fixture providers are deliberately independent implementations of the
same `ExternalOperation` contract. `immediate` returns a completed report. The
`harness` provider writes an accepted job and returns a bounded handle; it never
advances itself in the foreground host. `--provider` adopts a compatible authored
node definition through a revision-checked `graph.edit`, so selecting a provider
is an edit and causes no external invocation. Opening, inspecting workspace
records, evaluating pure nodes and reopening also cause no invocation. Playing
an inspection node explicitly calls the provider's readback method.

The accepted harness evidence is retained in the execution output and an
immutable report File. If setup fails because the manifest is missing, create
the file and rerun with a fresh `--setup-id` (for example
`--setup-id manifest-retry-1`). The rejected receipt remains inspectable while
the new setup command establishes a fresh attempt. To recover after closing the
host, pass the retained evidence JSON as
`--prior` with a fresh edit ID. The graph then calls `inspect` with the retained
handle. It does not invoke again. `--outcome` supplies a matching explicit
provider observation for this deterministic fixture; the next inspection sees
`succeeded` and the report includes the provider output. A stored receipt is
evidence, not an authenticated provider statement, and the fixture does not claim
real-model or remote-service competence.

Inspect the still-pending handle in a fresh process:

```powershell
python -B external_workflow.py workspace --prior accepted.json --edit-id inspect-pending --play readback-1
```

The printed receipt acknowledges the local occurrence; its execution may succeed
while native evidence still says `accepted`, with no outputs. To simulate fixture
completion, create `outcome.json` from `accepted.json` with this Python code:

```python
import json
from pathlib import Path

native = json.loads(Path("accepted.json").read_text(encoding="utf-8"))["native"]
native.update(status="succeeded", revision="native-2", outputs={
    "report": {"value": {"kind": "json", "value": {
        "message": "alpha beta", "total": 12,
        "checks": ["parse", "sum", "retain"]}}, "sources": []}})
Path("outcome.json").write_text(json.dumps(native), encoding="utf-8")
```

Supply that observation and inspect the same retained handle again, then select
the immediate operation for a new deliberate invocation:

```powershell
python -B external_workflow.py workspace --outcome outcome.json --prior accepted.json --edit-id inspect-complete --play readback-2
python -B external_workflow.py workspace --provider immediate --edit-id choose-immediate
python -B external_workflow.py workspace --play second-immediate
```

Both inspection edits may select the same handle with fresh edit IDs. Each edit
reconciles the current manifest wire, definition and settings in one
revision-checked graph command. Inspection removes that wire only when present;
returning to invocation restores it. Rejected edits leave the prior graph intact.
The immediate report totals 12. The sequence makes three external invocations
(two immediate and one harness); readbacks add none. Previous accepted and pending
evidence and immutable report Files remain unchanged. A fresh Play ID means a new
occurrence; replaying an existing Play command returns its original receipt.

The tests use a temporary SQLite workspace and real FileStore captures. They
verify exact manifest inputs, provider and operation identities, native revision,
captured Python source digest, captured definition/topology closure, output bytes,
call counts, restart/readback, replacement evidence and failure before effects.
The installed-package test builds a wheel in a temporary directory, installs it
into a temporary virtual environment and runs a copied example from outside this
repository.

```powershell
python -B -m pytest tests/test_external_workflow.py -q -o pythonpath=src
```

## Recover a reply that exceeds the evidence budget

The 65,536-byte limit applies to the complete JSON Observation. It includes
the request and native reply **and** their distinct Sources in first-seen order.
For example, a request with 15,500 characters of preconditions and a running
reply with a 24,000-character Source revision and a padded job handle can each
fit separately. Copying that Source to the Observation can exceed the limit.

Read the original execution's `evidence` port rather than playing it again.
For a validated, correlated reply, `dispatch` and `native.status` are `unknown`
and `error.code` is `size_limit`. The exact request, input Sources and complete
handle remain available. There is no direct data output or retained native
revision, output or error. Reopening and reading do not contact the provider.

In the scripted example, `POST /api/read` with `kind: execution_output`, the
original execution reference and `port: evidence` returns job `J7`. Close the
reader, reopen with the original provider binding, and pass the result inside
the Observation (`value.value`) to the inspect node's `prior` port. Playing
that node once returns `native-2` with Text `recovered` for the same invocation.
The original evidence stays unchanged. Run the installed-wheel example with:

```powershell
python -B -m pytest tests/test_external_observation_recovery.py::test_oversized_projection_keeps_route_on_reopen -q -o pythonpath=src -p no:cacheprovider
```

An invalid or mismatched reply cannot supply a new handle. If even the unknown
Observation exceeds the byte, depth or value limits, the operation raises
`size_limit` rather than dropping evidence. Without a usable handle or provider
inspection support, reconcile with the provider before submitting more work.

This guide documents the deterministic protocol boundary. A production adapter
must define its own authentication, native idempotency, lifecycle, cancellation,
remote readback and credential handling. `ExternalOperation` preserves unknown
outcomes and never retries an invocation; callers reconcile the retained handle
before deliberately submitting another occurrence.
