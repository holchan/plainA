# Copy, paste, delete and move graph selections

`plaina.graph_clipboard` copies selected canvas nodes and their internal edges,
then pastes them with fresh node/edge identities and an explicit position offset.
It also deletes selected presentation nodes together with every incident wire,
removes exact selected wires while retaining all nodes, or translates a selected
group while retaining every identity and wire.
The direct helpers are synchronous Python data transformations. The caller owns the graph,
clipboard, ID allocation and publication of an accepted edit. These operations never
save, execute nodes, invoke graph callbacks, access the system clipboard,
or call a browser `onChange`/`onRun` handler.

## Compose and retain a selection

`selection_definition(code)` declares an ordinary pure leaf with empty state and
`effects=[]`. Supply the existing Python code record (`source`, `sha256`,
`artifact_sha256`, `entrypoint`) for a retained capture of `graph_clipboard.py`.
The factory detaches that record and sets `entrypoint` to `execute_selection`;
construction performs no registration, I/O or execution. Publish the declaration
with `definition.put` and place/wire it with the usual composition commands.
Existing definitions and direct helper calls keep their existing contracts.

The node has one `run` input action (cardinality `one`, null schema), one required
`request` input value and one `value` output. Both value ports accept exactly a
tagged JSON object envelope, with no extra envelope fields. The request payload
contains exactly `graph` and `selected_node_ids`. For example:

```json
{"kind":"json","value":{"graph":{"nodes":[{"id":"notes","label":"Caf\u00e9","x":-2.5,"y":0,"ports":[],"value":{"$ref":"missing/opaque.json","flags":[null,false,0]}}],"edges":[],"view":{"zoom":2}},"selected_node_ids":["notes"]}}
```

The exact output envelope is:

```json
{"kind":"json","value":{"graph":{"nodes":[{"id":"notes","label":"Caf\u00e9","x":-2.5,"y":0,"ports":[],"value":{"$ref":"missing/opaque.json","flags":[null,false,0]}}],"edges":[]},"excluded_edge_ids":[]}}
```

Extraction delegates to `copy_selection`. Selected nodes and internal edges keep
source array order, original identities, positions and complete opaque record,
port and endpoint metadata. Graph-level metadata such as `view` is omitted.
`excluded_edge_ids` is a JSON array of crossing wire IDs in source edge order;
wires with neither endpoint selected are omitted without a report. Empty and all
selections are valid. Selection order does not reorder records. Self, parallel
and cyclic edges retain the helper's semantics; node/edge identity namespaces
remain independent. References are literal data and are never read or resolved.

A state-bearing JSON request producer can feed `selection.request`. To compose
an arrangement proposal, feed `selection.value` into the existing Select leaf
with `path={"kind":"json","value":["graph"]}`, then into Object with text key
`graph`. A second Object with text key `options` and tagged JSON `{}` supplies
layout options. Merge these two objects through ordered `items` bindings and
feed the result into the existing [layout proposal](layout.md) node's `request`.
The extracted graph can also go directly from Select to Encode JSON. To encode
the layout output, use another Select with an empty path followed by Encode JSON.
Runtime bindings require identical schemas: narrow Select's `input`, Object's
`value`, and Merge's `items`/`value` declarations to the same tagged JSON object
schema as selection/layout; retain their original library implementations.

This composition preserves the original graph and the selection's excluded-wire
report. Placement, wiring, request edits and preview create no occurrences and
activate no value-only downstream sink. A preview reads current producer state:

```python
preview = runtime.evaluate({"node": selection, "port": "value"})
assert "error" not in preview
```

Explicitly capture a selection with a fresh command ID; `selection` is the placed
instance Ref and `runtime` is the open workspace host:

```python
capture_command = {
    "id": "retain-selection-1", "op": "execution.submit",
    "args": {"target": {"node": selection, "port": "run"},
             "expected_definition": runtime.inspect(selection)["body"]["definition"]["revision"],
             "inputs": {}, "parent": None},
}
receipt = runtime.invoke(capture_command)
assert receipt["disposition"] == "accepted"
output_request = {"kind": "execution_output",
                  "execution": receipt["refs"]["execution"], "port": "value"}
retained_selection = runtime.read(output_request)
assert "error" not in retained_selection
```

That action retains only the selection's own occurrence: its consumed request,
ordered input sources, pinned definition/code identity and complete tagged
result. It does not execute the producer or downstream nodes as separate
occurrences. Later producer state revisions affect fresh previews and new explicit
captures; they do not rewrite the original output/evidence. Close the host and
reopen the same workspace with `open_workspace(path)`, then `read(output_request)`
to retrieve that original observation. Reading it and replaying the identical
accepted command return saved evidence without evaluating selection again.
Reusing its ID with changed arguments returns `command_conflict`.

The complete tagged request is detached and checked under `GRAPH_LIMITS` before
extraction, including metadata and endpoints outside the selection. Complete
request bounds include the envelope and selection together; individually bounded
graph and selection arguments can still exceed that combined budget. Complete
output codec bounds and Runtime observation/cumulative retention bounds also
apply, without truncation. Missing or wrongly tagged inputs fail before admission.
A well-typed malformed request fails visibly in preview; explicit submission can
be accepted locally and then retain a failed occurrence with null outputs.
Helper/codec failures use payload-free public errors: `invalid_result`, or
`size_limit` for byte/depth/value/graph count limits, with the stable helper/codec
code in the message. An invalid request never becomes an empty successful graph.

Correct the producer through its public state contract, for example for a producer
whose state is exactly `{"request": ...}`:

```python
correction = runtime.invoke({
    "id": "correct-request-1", "op": "state.compare_set",
    "args": {"instance": producer,
             "expected_revision": runtime.inspect(producer)["body"]["state_revision"],
             "value": {"request": {"graph": graph, "selected_node_ids": []}}},
})
assert correction["disposition"] == "accepted"
```

Preview again and submit a fresh capture ID to recover; retain the previous
failure as evidence. An empty selection now succeeds because the corrected
complete graph is valid. The node supplies data only: browser selection, topology
adoption, ID allocation, system clipboard access, file publication and downstream
activation remain separate host choices.

## Paste a connected branch into another tab

`paste_definition(code)` uses the same retained source as selection and sets
`entrypoint` to `execute_paste`. It has empty state and defaults, pure behavior,
no effects and one null `run` action. Wire `selection.value` directly to
`paste.selection` with `read="current"`. Both value inputs (`selection` and
`request`) and the `value` output use selection's single tagged object schema.
No intermediate field extraction or executable ID allocator is needed.

For example, select `notes-text` and `notes-display` from **Notes graph**.
Create an empty graph, rename it **Report review**, and supply its graph as
`destination`. The complete `paste.request` value is:

```python
request = {"kind": "json", "value": {
    "destination": {"nodes": [], "edges": []}, "offset": {"x": 30, "y": 20},
    "node_ids": {"notes-text": "ask-copy", "notes-display": "review-copy"},
    "edge_ids": {"notes-link": "wire-copy"},
}}
```

`selection` must contain exactly the extracted `graph` (nodes and edges only)
and `excluded_edge_ids`. The latter must list distinct valid IDs, disjoint from
internal edge IDs. Internal and crossing edges together cannot exceed 5,000.
Each map must cover exactly its own copied IDs. Targets must be fresh across
both maps, the copied and destination records and the excluded wires. The
complete input observation map and complete returned port map each obey
`GRAPH_LIMITS`. Invalid fields, collisions or out-of-range coordinates reject
the entire proposal (`invalid_result`); codec budget overflow gives `size_limit`.
Correct the request before adopting anything.

1. **Retain the proposal.** Preview `paste.value`, then explicitly submit only
   `paste.run` as in the capture example above. Read the `value` execution
   output through `/api/read`. Its tagged payload contains `graph`, `node_ids`,
   `edge_ids` and the unchanged `excluded_edge_ids`. Here `wire-copy` connects
   `ask-copy.text` at (90, 90) to `review-copy.text` at (400, 180). Crossing
   wires are not pasted. Reopening the same server workspace preserves that
   output and the consumed inputs and definition sources in `/api/inspect`.
2. **Adopt the graph.** This is a caller operation, not a built-in Paste button.
   After checking that the intended destination still matches the request,
   use the handle returned by `mountWorkspace`. For example, with the captured
   tab ID `reportId` and successful `/api/read` observation `retained`:

   ```js
   const next = view.getState();
   const report = next.pages.find(page => page.id === reportId);
   report.graph = retained.value.value.graph;
   view.setState(next);
   ```

3. **Save locally.** With `createLocalAdapter(localStorage)`, choose **Save**,
   reload at the same browser origin, then choose **Load**. This restores both
   tabs and their independent edits, not a new execution. A different host port
   is a different origin. Neither adoption nor Save creates Runtime instances,
   calls providers or alters the retained proposal.

## Compose and retain a translation proposal

`translation_definition(code)` uses the same retained `graph_clipboard.py` code
record and publication commands as extraction, setting its entrypoint to
`execute_translation`. It declares empty state/defaults, pure behavior with
`effects=[]`, a `one`/null `run` action, one required `request` value input and
one `value` output. Both value ports use the tagged JSON object schema above.
Existing selection definitions and direct helper contracts remain unchanged.

The request payload contains exactly `graph`, `selected_node_ids` and `offset`:

```python
request = {"kind": "json", "value": {
    "graph": graph, "selected_node_ids": ["preview", "notes"],
    "offset": {"x": 3, "y": -2},
}}
```

Here `graph` is an ordinary complete graph, such as the one in the Use example
below. Supply the request through a matching connected producer or the instance's
`request` setting. Translation delegates to public `translate_selection`; output
is `{"kind": "json", "value": proposed_graph}`, containing the complete graph.
It retains graph metadata, every edge and record order. Only selected nodes'
top-level coordinates move by the explicit delta. For nodes `a=(1,2)`, `b=(10,20)`
and `c=(30,40)`, selection `["b", "a"]` and delta `{x:3,y:-2}` produce
`a=(4,0)`, `b=(13,18)` and `c=(30,40)`, in original graph order. Empty selection
returns detached unchanged data. Zero deltas preserve each axis's integer/float
representation and floating negative zero.

Compose the output into the existing JSON Select node (for example, path `[]`
to select the complete graph), then JSON Encode. As with extraction, narrow
Select's input declaration to the matching tagged object schema; its retained
implementation stays unchanged. An explicit publication sink remains a separate
choice. Neither construction, wiring nor preview publishes a graph, allocates
IDs, resolves file references, activates downstream effects or retains executions.
Preview leaves workspace storage unchanged.

Submit `run` with the ordinary `execution.submit` command to retain the exact
consumed request, producer state/source revisions, translation definition and
complete output. Edit an upstream request through `state.compare_set`; later
preview and a fresh submission use the new request while original evidence stays
immutable across close/reopen. Replay the original accepted command to retrieve
its receipt without executing translation again. Changed arguments under that
same ID return `command_conflict`.

The complete tagged request is detached and validated under `GRAPH_LIMITS`
before translation, including unselected records and opaque metadata. The full
tagged output and unchanged Runtime observation/cumulative retention budgets
also apply. Individually bounded arguments can exceed the combined request
budget; coordinate growth can overflow the output budget. Nothing is truncated
or returned as a partial graph. Unknown/duplicate selections, malformed offsets,
invalid unselected data and late coordinate overflow use the same payload-free
`invalid_result`/`size_limit` conventions as extraction, with stable helper/codec
detail. A well-typed invalid request can be accepted and retain a failed
occurrence with null outputs. Correct the producer via its public state contract
and submit a fresh command; the original failure remains readable after reopen.

## Use

```python
from plaina.graph_clipboard import copy_selection, paste_selection

graph = {
    "nodes": [
        {"id": "notes", "label": "Text", "x": 10, "y": 20,
         "ports": [{"id": "value", "label": "Value", "direction": "out"}],
         "value": {"text": "Keep this draft"}},
        {"id": "preview", "label": "Preview", "x": 200, "y": 20,
         "ports": [{"id": "text", "label": "Text", "direction": "in"}]},
    ],
    "edges": [{"id": "content", "source": {"node": "notes", "port": "value"},
               "target": {"node": "preview", "port": "text"}}],
}

copied = copy_selection(graph, ["notes", "preview"])
assert copied.excluded_edge_ids == ()

def allocate(kind, old_id):
    # Example for one paste. Use an allocator unique across repeated edits.
    return f"copy-{kind}-{old_id}"

pasted = paste_selection(graph, copied.graph, id_factory=allocate,
                         offset={"x": 40, "y": 60})
assert pasted.node_ids == {"notes": "copy-node-notes", "preview": "copy-node-preview"}
assert pasted.edge_ids == {"content": "copy-edge-content"}
assert pasted.graph["nodes"][2]["x"] == 50
assert pasted.graph["nodes"][2]["y"] == 80
assert len(graph["nodes"]) == 2  # Caller chooses whether to publish pasted.graph.

partial = copy_selection(graph, ["notes"])
assert partial.excluded_edge_ids == ("content",)
assert partial.graph["edges"] == []
```

`copy_selection(graph, selected_node_ids)` requires a built-in list of unique,
existing node IDs. It returns `CopyResult(graph, excluded_edge_ids)`. The returned
graph contains only `nodes` and `edges`, in source graph order, with original
positions and identities. The exclusion tuple reports edges with exactly one
selected endpoint, in source edge order. Edges with neither endpoint selected
are omitted without a report. Empty selections are valid. Duplicate selections
and unknown node IDs are errors; nothing is silently ignored.

`paste_selection(graph, selection, *, id_factory, offset)` accepts the copied
graph (or an independently supplied valid graph), and returns
`PasteResult(graph, node_ids, edge_ids)`. It appends copied nodes/edges to the
destination in order, preserving destination graph metadata. Clipboard graph
metadata is not pasted. `offset` must contain exactly `x` and `y`; both are
mandatory even for a zero shift. Only the top-level node coordinates move.
Ports, nested node values, edge attributes and endpoint attributes are preserved.
Only node/edge `id` fields and endpoint `node` references are remapped. Opaque
references inside values keep their contents; they are not resolved or rewritten.

The factory receives `("node", old_id)` for each node followed by
`("edge", old_id)` for each edge. Each record requests one ID, without retries.
Every new ID must differ from all destination and clipboard node/edge IDs and
all previously generated IDs, across both namespaces. Port IDs remain local to
their node and are not regenerated. An empty paste never invokes the factory.
The maps associate original IDs with the corresponding new IDs.

## Move a group and undo

`translate_selection(graph, selected_node_ids, *, offset)` returns a detached,
complete graph dictionary. Selection uses the same built-in list of unique,
existing node IDs as copy. Only selected nodes' top-level `x` and `y` coordinates
change, each by the same requested delta. Node, port and edge identities,
collection order, endpoints, unselected positions and all opaque metadata remain
intact. Incoming/outgoing boundary wires, self edges, parallel edges and cycles
are preserved. References remain literal; referenced files are never read.

`offset` must be a built-in dict containing exactly `x` and `y`, both built-in
integers or finite floats within the coordinate limits below, excluding booleans.
A zero delta on an axis leaves its existing numeric representation unchanged:
integer coordinates stay integers and floating `-0.0` retains its sign, even if
the supplied zero is `0.0` or `-0.0`. Other deltas use ordinary exact-integer or
Python floating addition, without layout, rounding or snapping.

The complete input, selection, offset and proposed output are validated before
returning. Output codec budgets apply even when a shift only makes the encoded
coordinate one byte longer. Empty selections return detached unchanged graphs
but still validate every input. Invalid selections, malformed unselected records,
invalid offsets, out-of-range shifted coordinates or output overflow raise a
sanitized `ClipboardError`, with no partial result or mutation of caller data or
previous results. Offset shape errors use `invalid_offset`; invalid coordinate
types/ranges use `invalid_position`. Non-finite numbers and codec budget failures
retain their serialization error codes. Correct the rejected input or reduce the
shift before retrying. No ID factory or callback is accepted or invoked.

Using the original `graph` from the first example, the host can record a group
translation as one transition with real [`EditHistory`](edit-history.md):

```python
from plaina.edit_history import EditHistory
from plaina.graph_clipboard import translate_selection

move_history = EditHistory(graph)
moved = translate_selection(graph, ["notes", "preview"], offset={"x": -5, "y": 2.5})
assert moved["nodes"][0]["x"] == 5
assert moved["nodes"][1]["x"] == 195
assert moved["edges"] == graph["edges"]
assert move_history.record(graph, moved, label="Move composed group")
assert len(move_history) == 1
assert move_history.undo() == graph
assert move_history.redo() == moved
assert graph["nodes"][0]["x"] == 10  # Caller input stays unchanged.
```

Record only after translation succeeds; a refused translation creates no history
transition. Undo and redo restore complete presentation snapshots, including
identities and metadata. This is a Python presentation boundary: it supplies no
browser drag gesture, Runtime graph mutation, autosave, execution integration or
effect reversal. The host owns applying or publishing the accepted snapshot.

## Delete and undo

`delete_selection(graph, selected_node_ids)` accepts the same list of unique,
existing node IDs as copy and returns
`DeleteResult(graph, removed_node_ids, removed_edge_ids)`. It removes exactly those
nodes and every edge with either endpoint selected: incoming, outgoing, internal,
self and parallel edges. The removal reports are tuples in source node/edge
collection order, regardless of selection order. Surviving records retain their
relative order and complete metadata, including graph, node, port, edge and
endpoint attributes. Opaque references remain literal even if they mention a
removed node; deletion neither resolves nor rewrites them.

An empty selection returns a detached unchanged graph and two empty tuples.
Selecting every node leaves empty `nodes` and `edges` arrays and preserves graph
metadata. Complete graph validation and serialization bounds apply before any
removal, even for empty selections or records that would be deleted. Duplicate
identities, unknown selections, malformed unselected edges and oversized inputs
raise `ClipboardError`; no dangling endpoint is silently repaired. Failure leaves
inputs unchanged and returns no edit. Deletion takes no ID allocator and invokes
no callbacks.

The caller can record the returned graph with the existing
[`EditHistory`](edit-history.md), using `graph` from the example above:

```python
from plaina.edit_history import EditHistory
from plaina.graph_clipboard import delete_selection

history = EditHistory(graph)
deleted = delete_selection(graph, ["preview"])
assert deleted.removed_node_ids == ("preview",)
assert deleted.removed_edge_ids == ("content",)
assert history.record(graph, deleted.graph, label="Delete preview")
assert len(history) == 1
assert history.undo() == graph  # Restores the node and its incident wire together.
assert history.redo() == deleted.graph
assert len(graph["nodes"]) == 2  # Input remains unchanged.
```

`delete_edges(graph, selected_edge_ids)` accepts a built-in list of unique,
existing edge IDs and returns the same `DeleteResult`. `removed_node_ids` is
always `()`, and `removed_edge_ids` lists the selected IDs in source edge order,
regardless of selection order. Only the exact selected wires are removed: one
parallel wire can be removed independently, as can a self edge or part of a cycle.
Selection uses the edge namespace even when a node has the same ID. Every node,
port, value, coordinate, graph field and surviving edge/endpoint attribute remains
unchanged, in source order. An empty selection returns detached unchanged data;
selecting all edges retains all nodes and graph metadata.

For an undoable wire edit, using the original `graph` above:

```python
from plaina.graph_clipboard import delete_edges

wire_history = EditHistory(graph)
removed = delete_edges(graph, ["content"])
assert removed.removed_node_ids == ()
assert removed.removed_edge_ids == ("content",)
assert removed.graph["nodes"] == graph["nodes"]
assert removed.graph["edges"] == []
assert wire_history.record(graph, removed.graph, label="Remove content wire")
assert len(wire_history) == 1
assert wire_history.undo() == graph
assert wire_history.redo() == removed.graph
```

Edge deletion validates the complete graph and selection before returning,
including unselected records and empty selections. Non-list JSON selections or
more than 5,000 IDs raise `invalid_selection`; malformed IDs raise `invalid_id`,
duplicates raise `duplicate_selection`, and absent edge IDs raise
`unknown_selection`. Codec errors retain their serialization categories (for
example, `unsupported_type` for a tuple or custom object and `byte_limit` for an
oversized selection). Malformed unselected endpoints raise `invalid_endpoint`.
No IDs are ignored and no graph data is repaired. Refusal mutates neither input
and returns no partial edit. Correct the selection and retry before recording it.
This operation takes no allocator, reads no referenced sources and invokes no
callbacks or execution.

Call `record` only after deletion succeeds; a rejected deletion adds no history
entry. Undo and redo restore presentation snapshots without executing nodes or
reversing external effects. Deletion does not delete Runtime instances,
definitions, Runtime Bindings, referenced files or execution evidence. This API supplies no browser
Delete-key wiring or workspace publication.

## Graph shape and bounds

The accepted shape follows the browser canvas record contract:

| Record | Required fields |
| --- | --- |
| Graph | `nodes`: list of nodes; `edges`: list of edges. |
| Node | `id`, string `label`, numeric `x` and `y`, list `ports`. |
| Port | `id`, string `label`, `direction`: `"in"` or `"out"`. |
| Edge | `id`, `source`, `target`. |
| Endpoint | `node`: existing node ID; `port`: existing port ID on that node. |

Sources must refer to output ports; targets must refer to input ports. Node IDs
and edge IDs are unique within their respective collections, and port IDs are
unique within a node. Self edges, cycles and parallel edges are supported.
The module does not check value types against port types or enforce runtime
connection cardinality. Entire graphs are validated, including unselected edges.

Extra fields are accepted as literal JSON data. Inputs must use exact built-in
dicts, lists, strings, integers, finite floats, booleans and `None`, with string
object keys. No subclasses, tuples, iterators, functions or custom objects are
coerced. Invalid Unicode, non-finite numbers and cyclic containers are rejected.
Strings containing markup or code are preserved literally. There are no copy,
conversion or execution hooks. Returned containers are detached from every input,
from repeated calls and from other occurrences of an aliased input container.
Frozen result wrappers contain caller-editable graphs/maps.

Each complete input and output graph is limited to 1,048,576 compact UTF-8 JSON
bytes, 32 container levels and 100,000 key/value occurrences using
`plaina.serialization`. Selection and offset data use the same codec bounds;
node selections contain at most 1,000 IDs and edge selections at most 5,000 IDs.
Graphs allow at most 1,000 nodes, 5,000 edges and 256 ports per node. IDs contain
1–256 UTF-8 bytes without C0 controls or DEL. Coordinates and offsets are finite
numbers in canvas units within ±1,000,000,000, excluding booleans. Shifted
coordinates must also remain in range. These fixed limits include combined paste
output and translated graphs; a small clipboard or a longer encoded coordinate
can still overflow a nearly full graph.

## Failures and ownership

`ClipboardError`, a `ValueError`, exposes a stable `code`; its message is that
code and never echoes graph values. Schema errors use `invalid_graph`,
`invalid_node`, `invalid_ports`, `invalid_edge`, `invalid_endpoint`, `invalid_id`,
`invalid_position`, `invalid_offset` or `invalid_factory`. Identity/selection
errors use `duplicate_node_id`, `duplicate_edge_id`, `duplicate_port_id`,
`duplicate_selection`, `unknown_selection`, `invalid_selection` or `id_collision`.
Collection bounds use `graph_limit`; JSON validation/budget failures retain the
[serialization error code](serialization.md).

Correct rejected data or request another explicit paste with a fresh allocator.
There is no partial graph return or input mutation on failure. Factory exceptions
propagate unchanged. The explicit trusted ID factory is the only callback invoked;
its side effects cannot be rolled back. Shape, offset and count checks precede
allocation; final serialized output checks can fail after IDs were allocated.
The allocator must return bounded strings and must not mutate the caller's graph.
There is no deadline or sandbox for that trusted callable. Avoid concurrent input
mutation during snapshotting. Publication against a concurrently edited workspace
requires the caller's own revision/transaction boundary; this module supplies no
persistence, undo history, browser wiring or execution rollback.

## Verification

With the package importable and pytest installed, run from the repository root:

```text
python -m pytest tests/test_graph_clipboard.py tests/test_edit_history.py tests/test_serialization.py -q -p no:cacheprovider
```

To check paste proposals, including a temporary wheel installation, Chrome hit
tests and host reopen, run with the development dependencies, Node.js 22+ and
Chrome (`PLAINA_BROWSER` can name its executable):

```text
python -B -m pytest -q -p no:cacheprovider tests/test_graph_paste_node.py
```

For the retained selection and its existing consumers, build a candidate wheel
and install it into a dedicated temporary target, as described in
[development](development.md). Put that target on `PYTHONPATH` and run:

```text
python -B -m pytest tests/test_graph_selection_node.py tests/test_graph_clipboard.py tests/test_layout_node.py tests/test_node_library.py tests/test_definitions.py -q -p no:cacheprovider
```

The selection suite publishes actual candidate source through FileStore/Runtime,
composes the library and layout leaves, compares complete independent SQLite
snapshots around preview, checks file sentinels, retains success/failure evidence,
and closes/reopens before checking saved results, failures and command replay.
It also runs the tagged JSON examples above through the retained leaf.
Failure/recovery cases use a smaller producer-selection-sink composition and
install invalid requests through `state.compare_set`. The full layout/encoder
composition is exercised separately; real persistence and validation apply to both.

For retained translation proposals, install the candidate wheel into its own
temporary target, put it on `PYTHONPATH`, and run from the checkout:

```text
python -B -m pytest tests/test_graph_translation_node.py tests/test_graph_clipboard.py tests/test_graph_selection_node.py -q -p no:cacheprovider
```

The translation suite publishes actual installed candidate module bytes, composes
an editable request producer with translation and existing JSON selection/encoding,
compares complete SQLite snapshots around preview, guards ID/process/reference
access, and checks independent graph coordinates and metadata. Success, failure,
correction, source revisions and command replay cross a real close/reopen boundary.
Boundary tests distinguish complete tagged request/output budgets from separately
bounded helper arguments and exercise Runtime's unchanged cumulative byte budget.

Tests use independent expected graph records for copy, JSON roundtrip, paste and
recopy; partial/empty/complete node and edge deletion and group translation;
incoming/outgoing boundary edges; offsets and zero-axis numeric preservation;
cycles, self and parallel edges; preserved
ports, values and attributes; collisions and allocator failures; hostile objects;
finite size/depth/count limits; and independent nested mutation checks. Deletion
and translation tests use real `EditHistory` undo/redo and scratch effect/reference
file sentinels. Translation tests also guard file reads, process calls and ID
allocation, and test output byte growth beyond the actual codec budget. Deletion
tests additionally run a scratch process to establish a prior file effect. These
checks establish the Python graph-edit boundary. Actual browser clipboard
gestures and publishing the edit to workspace storage are outside this API.
