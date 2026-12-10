# Copy, paste, delete and move graph selections

`plaina.graph_clipboard` copies selected canvas nodes and their internal edges,
then pastes them with fresh node/edge identities and an explicit position offset.
It also deletes selected presentation nodes together with every incident wire,
removes exact selected wires while retaining all nodes, or translates a selected
group while retaining every identity and wire.
These are synchronous Python data transformations. The caller owns the graph,
clipboard, ID allocation and publication of an accepted edit. These operations never
save, execute nodes, invoke graph callbacks, access the system clipboard,
or call a browser `onChange`/`onRun` handler.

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
