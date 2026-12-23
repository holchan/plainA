# Inspecting node definitions

`plaina.catalog.DefinitionCatalog` supplies palette and connector consumers with
read-only observations of the definitions persisted in an open `Workspace`.
It uses the same canonical records as the runtime; it creates no registry,
index, definitions, placements or executions. Import the module directly:

```python
from plaina.catalog import DefinitionCatalog
from plaina.runtime import open_workspace

with open_workspace("workspace") as runtime:
    catalog = DefinitionCatalog(runtime.workspace)
    page = catalog.query("text", implementation_kind="python", limit=20)
    for entry in page["entries"]:
        print(entry["label"], entry["execution"])
        declaration = catalog.inspect(entry["definition"])
        assert declaration["revision"] == entry["definition"]["revision"]
```

An empty workspace returns no entries. Declare nodes through the runtime's
`definition.put` command or create a composition before searching. The catalog
borrows the workspace and does not open, close or recover it. Opening a workspace
is a separate runtime operation with its documented recovery behavior.

## Query results

`query(text="", *, implementation_kind=None, behavior=None, effect=None,
port_id=None, direction=None, mode=None, cardinality=None, port_type=None,
required_ports=<omitted>, offset=0, limit=100)` returns:

| Field | Meaning |
| --- | --- |
| `entries` | Detached definition projections, ordered by object ID ascending. |
| `total` | Number of matching definitions before pagination. |
| `offset` | Requested offset into the matching definitions. |
| `cursor` | Workspace change cursor observed in the same read transaction. |

Each entry contains `definition` (the public `{ref, revision}` DefinitionRef),
`label`, `label_source`, `implementation_kind`, `ports`, `execution` and
`capabilities`. Distinct identities remain distinct even when their bodies and
revisions match. All persisted definitions are searchable, including compositions
and earlier definitions still retained after graph edits. This is not a list of
placed nodes, a current-definition-family selector or a curated builtin palette.

The current Definition contract has no authored display label. Python labels
come from the declared entrypoint (`label_source="python_entrypoint"`);
composition/repeat labels use the implementation kind
(`label_source="implementation_kind"`). These labels need not be unique.
Placement names do not rename a definition. Ports retain their exact declared
`id`, `direction`, `type`, `cardinality` and `mode`; their IDs serve as labels.
No schemas are reduced to a type name and no defaults, effects or ports are
inferred from source code.

`execution` preserves the declaration's `behavior` and ordered `effects` list.
`capabilities` is `None` (unknown): the definition contract does not declare a
capability inventory. Empty effects mean an empty *declared* list, not proof
that trusted Python has no effects. Inspection does not establish environment,
provider, source, permission or execution availability.

## Explicit filtering

Search is a case-insensitive literal substring (Unicode case folding) across
the derived label, object ID, revision, implementation kind, behavior, effect
names and port IDs. It does not search source code, state, defaults or schemas.
Empty text matches all definitions. Whitespace is significant. No regular
expression, SQL expression or caller callback is evaluated.

All supplied filters combine with AND. `implementation_kind`, `behavior` and
`effect` match exact, case-sensitive declarations. Unknown nonempty names match
nothing; they do not imply a supported capability. `effect` requires membership
in the declared effects list. `direction` is `in` or `out`; `mode` is `value`
or `action`. `cardinality` accepts the built-in strings `one` and `many`, matching
the exact declared shape. Omitting it or passing `None` leaves cardinality
unrestricted. Other values, including booleans, containers and string subclasses,
raise sanitized `invalid_selection` before workspace access.

`port_id` selects a literal declared port ID, case-sensitively. For example,
`catalog.query("run")` can find `run`, `Run`, `rerun` or an entrypoint containing
that substring; `catalog.query(port_id="run")` requires a port declared exactly
`run`. `catalog.query("publish", port_id="run", mode="action")` additionally
requires matching search metadata and an action port named `run`. Unicode,
punctuation and whitespace are preserved: `port_id="résumé/東京.*?"` has no
pattern syntax, and `port_id=" run "` does not select `run`. Unicode is not
normalized. Unknown valid IDs return an empty page. Omitted or `None` IDs leave
names unrestricted. Only nonempty built-in strict-Unicode strings are accepted;
empty strings, booleans, containers, string subclasses and invalid Unicode raise
sanitized `invalid_selection` before workspace access. The existing codec byte
limit applies to direct IDs (`size_limit`); node requests also have the complete
request limit described below.

The single-port filters must all match the **same port**. Inside the open-workspace block:

```python
matches = catalog.query(direction="in", mode="value",
                        cardinality="many", port_type={"type": "string"})
single = catalog.query(direction="in", mode="value",
                       cardinality="one", port_type={"type": "string"})
```

The first query finds a declared many string input; the second finds a single
string input. A definition with a single string input and a many JSON input does
not match the first query. ID, direction, mode, cardinality and schema must agree on
one port. Results still include every port's complete declaration. Neither Python
implementation kind nor runtime values determine cardinality. Current publication
validation rejects many outputs and requires single action occurrences; discovery
does not expand those runtime capabilities.

`port_type` accepts a supported schema object and matches its canonical JSON
encoding exactly: object key order is ignored, array order and JSON scalar
types are preserved. `{}` matches a declared `{}` schema only; omitting the
filter leaves types unrestricted. This is a declaration search, not schema
subsumption or a connection-validation API. The runtime remains responsible for
validating graph edits and actual values.

`offset` must be a nonnegative integer and `limit` an integer from 1 to 1000;
booleans are refused. A page beyond the end is empty and still reports `total`.
Each call reads current records in one transaction. Separate pages do not pin
one snapshot across intervening edits; compare cursors and restart pagination
if needed. Queries scan all definition metadata to compute an exact total,
retaining at most `limit` projections plus one decoded definition. There is no
full-text index or large-catalog latency guarantee.

## Finding a replacement for connected ports

Use `required_ports` to find definitions that preserve several wires together.
For example, given the placed operation's `definition` (a DefinitionRef), copy
the exact action, manifest input and report output declarations:

```python
ports = {port["id"]: port for port in catalog.inspect(definition)["body"]["ports"]}
required = [ports[name] for name in ("run", "in.manifest", "out.report")]
filters = {"required_ports": required, "behavior": "explicit", "limit": 20}
page = catalog.query(**filters)
request = {"kind": "json", "value": filters}
```

Supply a list of 1 to 32 complete `Port` objects, each with exactly `id`,
`direction`, `mode`, `cardinality` and `type`. Omit the field for no restriction.
Null, an empty list, more than 32 ports, repeated IDs (even with different
shapes) and malformed ports fail with `invalid_selection`. Unsupported type
schemas fail with `unsupported_schema`. Correct the request and evaluate again.

All shapes must occur on **one definition**, in any order. Extra ports are
allowed. Types follow the exact `port_type` rules: `{"const":true}` does not
match `{"const":1}`. Single-port filters still apply together to one port,
which need not be in the list. All filters apply before counting and paging.
The current operation may itself match. Compare exact refs and revisions,
not labels. A match does not prove applicability, authority or provider success.

To keep a shortlist, explicitly submit the query node's `run` action. Save its
execution ref and read `{"kind":"execution_output","execution":ref,"port":"value"}`
with `runtime.read` after reopening. A fresh evaluation may include new provider
revisions; it does not change this observation. Inspect the chosen entry's
`definition`, then use it in an `adopt` edit on the owning composition with
its current graph revision. On conflict, reread the graph and check the wires
again. Only a deliberate new invocation uses the replacement. Read prior
execution evidence rather than replaying a report to recover it. For an
unknown dispatch, reconcile the original handle before submitting more work.
See the [external workflow](external-workflow.md) for provider bindings.

## Inspecting exact declarations and failures

`inspect(definition)` accepts a public DefinitionRef dictionary or the
`plaina.api.DefinitionRef` record. It returns `{ref, revision, body, cursor}` with
the full canonical Definition body. It verifies workspace, object kind and
revision; it never substitutes a different revision. Returned values can be
edited locally without changing persisted records or future queries.

Calls raise `plaina.api.ApiError`. Invalid query arguments or malformed
DefinitionRefs raise `invalid_selection`; unsupported filter schemas raise
`unsupported_schema`. Strict JSON codec errors retain their own codes. Foreign,
missing, stale or non-definition references raise `missing_reference`. Calls
after the workspace closes raise `interrupted`. Storage/decoding failures remain
visible rather than returning a success-shaped empty catalog.

Neither query nor inspect reads source captures, imports declared Python modules,
evaluates ports, instantiates definitions or submits work. Selecting a palette
entry or previewing a connector therefore has no execution consequence. Creation,
connection and explicit Play remain separate runtime commands.

## Querying through a node

`catalog_definition(code)` declares an ordinary Python leaf with empty state,
`behavior="read"` and `effects=["local_read"]`. `code` supplies a retained copy of
`plaina.catalog`, its SHA256 and the installed wheel's artifact SHA256. Publication
uses the runtime's existing capture, digest and artifact validation. The factory
returns a detached declaration and changes only the supplied code's detached
entrypoint to `execute_query`; it does not publish or place anything.

| Port | Mode | Value |
| --- | --- | --- |
| `run` | Input action | One null occurrence for explicit Play. |
| `request` | Required input value | Tagged JSON object, with no implicit request. |
| `value` | Output value | Tagged JSON containing the exact `query` response. |

For example, the request Value is:

```json
{"kind":"json","value":{"port_id":"items","behavior":"pure","direction":"in","mode":"value","cardinality":"many","limit":20}}
```

The retained entrypoint receives an Observation, so its Python ABI input is
`{"request":{"value":<that Value>,"sources":[]}}`. Its output is
`{"value":{"kind":"json","value":{"entries":[...],"total":3,"offset":0,"cursor":"..."}}}`.
Only the documented query parameter names are admitted. An explicit
`{"kind":"json","value":{}}` uses the direct API defaults. Null option values
have the same meaning as `None` in the Python API. If present, `text`, `offset`,
`limit` and `required_ports` cannot be null. The complete tagged request is detached
and limited to 65,536 canonical UTF-8 JSON bytes before accessing the workspace.
The runtime's JSON depth and cumulative output byte budgets also apply.

`port_id`, `cardinality` and `required_ports` are additive fields in new declarations.
Previously persisted query declarations remain unchanged: they retain their
original request schema and source capture. Publish a new declaration to admit
the selectors, or explicitly adopt it on an existing instance through `graph.edit`;
adoption preserves instance identity. An older declaration refuses fields absent
from its retained schema until adoption. No automatic migration is performed.
Empty requests and omitted selectors preserve the existing defaults.
The same live pagination rules below apply to filtered queries; no selector pins a
snapshot or establishes connection compatibility, implementation verification or
delivery approval.

This installed-package example retains and publishes both the query node and the
existing JSON `select` consumer. The graph reads the catalogue's numeric total:

```python
from pathlib import Path
import hashlib

from plaina import catalog, node_library
from plaina.runtime import open_workspace

with open_workspace("workspace") as runtime:
    def invoke(identity, operation, args):
        receipt = runtime.invoke({"id": identity, "op": operation, "args": args})
        assert receipt["error"] is None, receipt
        return receipt["refs"]

    root = invoke("catalog-page", "composition.create", {"name": "Catalogue"})["composition"]

    def publish(name, module, factory):
        path = Path(module.__file__).resolve()
        source = path.read_bytes()
        artifact = runtime.describe()["artifact_sha256"]
        assert artifact is not None, "Use an installed wheel"
        file = invoke(name + "-file", "file.reference", {
            "owner": root, "path": str(path)})["file"]
        capture = invoke(name + "-capture", "source.capture", {"file": file})["capture"]
        body = factory({"source": capture, "sha256": hashlib.sha256(source).hexdigest(),
                        "artifact_sha256": artifact, "entrypoint": "replaced"})
        ref = invoke(name + "-definition", "definition.put", {"body": body})["definition"]
        return {"ref": ref, "revision": runtime.inspect(ref)["revision"]}

    query = publish("catalog", catalog, catalog.catalog_definition)
    select = publish("select", node_library,
                     lambda code: node_library.node_definition(code, "select"))
    nodes = invoke("catalog-graph", "graph.edit", {
        "composition": root,
        "expected_revision": runtime.inspect(root)["body"]["graph_revision"],
        "edits": [
            {"kind": "add", "child": {"key": "query", "definition": query,
                "settings": {"request": {"kind": "json", "value": {
                    "implementation_kind": "python", "port_id": "run", "limit": 20}}}}},
            {"kind": "add", "child": {"key": "total", "definition": select,
                "settings": {"path": {"kind": "json", "value": ["total"]}}}},
            {"kind": "connect", "binding": {
                "source": {"child": "query", "port": "value"},
                "target": {"child": "total", "port": "input"},
                "order": 0, "read": "current"}},
        ]})
    observation = runtime.evaluate({"node": nodes["total"], "port": "value"})
    assert observation["value"] == {"kind": "json", "value": 2}
```

Construction, connection and current evaluation create no executions and do not
load or invoke discovered definitions. Each fresh current evaluation sees current
canonical records. Explicit `execution.submit` to `run` creates one occurrence and
retains its result, readable through `execution_output`. Publishing another
matching definition can change a fresh current value while that saved result stays
unchanged. Reopening or replaying the original accepted command does not submit
another occurrence.

Pagination remains **live offset pagination**, with `limit` from 1 to 1000. It
does not freeze a catalogue across calls: additions between pages can shift
offsets, repeat entries or omit entries. Compare cursors and restart when a stable
listing is needed. An offset beyond the end returns an empty `entries` list with
the full matching `total`. This node adds no index, registry or label authority.

Invalid requests produce visible sanitized failures, without echoing request
contents. Missing bindings report `missing_port`; malformed tags, non-object
payloads and unknown fields can be refused by runtime value/port validation
(`invalid_command` or `invalid_result`). Parameter errors report
`invalid_selection`, unsupported schemas report `unsupported_schema`, and oversized
requests report `size_limit`. Correct the input and evaluate again, or supply a
corrected `request` Value on a new explicit submission. A failed current read
creates no execution. An already accepted failed occurrence remains historical
evidence; replaying its command does not replace it with corrected work.

## Verification

From the checkout with the installed wheel on `PYTHONPATH` (see
[development](development.md) for isolated target installation):

```powershell
python -B -m pytest tests/test_catalog.py tests/test_catalog_workflow_ports.py tests/test_definitions.py -q -p no:cacheprovider
```

The catalog tests admit real source captures and definitions through runtime
commands, query SQLite records, close and reopen the workspace, compare all
persistent tables before/after inspection, and observe filesystem sentinels for
unwanted module loading and invocation. They cover filters, exact schemas,
pagination, distinct identities, detached results and visible reference errors.
Ordinary graph tests retain the installed catalogue module, connect its output to
JSON selection, preserve explicit results across publication/reopen/replay, and
verify request refusal and recovery against the real FileStore and Runtime.
The report test reopens a workspace on loopback, checks one HTTP evaluation
against the stored definitions, captures the shortlist, adopts a new revision
and verifies both reports after reopening. It uses deterministic provider
fixtures, not a live service.
Filter matrices revise the request on one wired query/consumer pair instead of
accumulating placements. Common source publications are copied only after closing
their workspace; every test opens independent files and a fresh runtime, checks
the complete canonical rows, and leaves the original fixture unchanged.
Installed-wheel packaging checks are described in [development](development.md).
This module provides a Python adapter; browser palette and connector wiring are
consumer responsibilities.
