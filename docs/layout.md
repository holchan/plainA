# Deterministic canvas layout

Use `plaina.layout.layout_graph` to propose a left-to-right arrangement of a
browser canvas graph. It returns a deep copy with new node `x` and `y` values.
The caller owns adopting, displaying and saving that proposal. The direct
function performs no I/O, execution, callbacks or implicit state changes.
`layout_definition(code)` also exposes this operation as an ordinary retained
pure node; Runtime owns preview and explicitly requested execution capture.

## Example

From the repository root with Python 3.13+ and `src` on the import path
(`$env:PYTHONPATH = 'src'` in PowerShell):

```python
from plaina.layout import layout_graph

graph = {
    "nodes": [
        {"id": "text", "label": "Text", "x": 10, "y": 15,
         "ports": [{"id": "value", "label": "Value", "direction": "out"}]},
        {"id": "output", "label": "Output", "x": 10, "y": 15,
         "ports": [{"id": "input", "label": "Input", "direction": "in"}]},
    ],
    "edges": [{"id": "wire", "source": {"node": "text", "port": "value"},
               "target": {"node": "output", "port": "input"}}],
}
proposal = layout_graph(
    graph, horizontal_spacing=30, vertical_spacing=20,
    node_dimensions={"text": (180, 100), "output": (240, 160)},
    origin=(20, 20), bounds=(0, 0, 500, 300),
)
assert [(node["x"], node["y"]) for node in proposal["nodes"]] == [(20, 20), (230, 20)]
assert graph["nodes"][0]["x"] == 10
```

To keep a deliberate placement, select its ID explicitly:

```python
proposal = layout_graph(graph, pinned_node_ids=["text"])
assert [(node["x"], node["y"]) for node in proposal["nodes"]] == [(10, 15), (280, 0)]
```

## API and graph contract

```python
layout_graph(graph, *, horizontal_spacing=80, vertical_spacing=40,
             node_width=200, node_height=120, node_dimensions=None,
             origin=(0, 0), bounds=None, pinned_node_ids=None) -> dict
```

The graph uses the browser canvas shape:

```text
{nodes: [{id, label, x, y, ports: [{id, label, direction: 'in' | 'out'}]}],
 edges: [{id, source: {node, port}, target: {node, port}}]}
```

Supply built-in JSON dictionaries/lists. Node IDs and edge IDs must be nonempty
strings, unique within their respective arrays. Port IDs are nonempty and unique
within each node. Labels are strings, including empty strings. Existing `x` and
`y` coordinates must be finite numbers. Edges must reference existing output
source ports and input target ports. Self-loops and multiple edges between the
same nodes are supported. Empty graphs and nodes with no ports are supported.

Only movable nodes' `x` and `y` change. Pins retain their exact original coordinate
values, including numeric types. Node, edge and port array order, IDs, references and all
unrelated fields survive. Returned nested containers are independent of input
containers. Supply an ordinary acyclic JSON value tree; custom Python objects
and concurrent mutation of input during a call are unsupported. Unrelated
metadata is copied without interpreting or validating its application schema.

| Option | Meaning |
| --- | --- |
| `horizontal_spacing` | Nonnegative gap between nominal columns, in canvas units. |
| `vertical_spacing` | Nonnegative gap between movable nodes within a column, and after clearing a colliding pin. Zero gaps allow touching rectangles. |
| `node_width`, `node_height` | Positive default dimensions for nodes without an override. |
| `node_dimensions` | Optional mapping from existing node IDs to `(width, height)` pairs. Omitted nodes use defaults. Unknown IDs are rejected. |
| `origin` | `(x, y)` top-left starting point; negative coordinates are allowed. |
| `bounds` | Optional `(x, y, width, height)` rectangle with positive dimensions. Every placed node rectangle must fit inclusively. No automatic scaling or clipping. |
| `pinned_node_ids` | Optional built-in list of unique existing node IDs to retain at their original `x`/`y`. `None` (the default) and `[]` mean no pins and preserve the original layout behavior. |

Pairs/rectangles may be tuples or lists. Geometry accepts finite built-in integers
and floats, excluding booleans, and computes using floating-point canvas units.
Both dimensions must be positive. Measure actual rendered node rectangles and
pass their dimensions to establish non-overlap in the browser. Node fields named
`width` or `height` are unrelated metadata; this function uses only the explicit
dimension arguments. It does not measure DOM, fonts, labels or port positions.

## Placement and limits

Strongly connected regions occupy one column, with their nodes stacked in ID
order. After collapsing those regions, a node's column follows the longest
directed path from a source. Edges between distinct regions whose endpoints are
both movable therefore advance to the right, including acyclic regions before and after cycles.
Backward/internal cycle edges are retained unchanged.

Nodes within a column sort by case-sensitive Unicode ID order. Disconnected
regions and isolated nodes share columns, starting at column zero when they have
no predecessors; movable nodes occupy distinct vertical slots. Column width uses
its widest node, including pins. Pins still participate in topology and nominal
column widths, so an entirely pinned column reserves its width before a later
movable column. Their actual fixed coordinates do not move nominal columns.

Before placement, layout validates all fixed rectangles for overlap and inclusive
bounds containment. Movable nodes start at the origin's `y` in each nominal column
and stack by ID, omitting pins from the stack. For each movable rectangle, fixed
obstacles are checked in increasing top coordinate, breaking ties by node ID. On
an intersection, the movable node advances to the obstacle's bottom plus
`vertical_spacing` before continuing the scan. A wide pin may obstruct several
columns. Only actual intersections cause this advance; touching edges or corners
are valid, and pins need not maintain spacing from other rectangles.

This policy returns no overlapping occupied rectangles. Arbitrary pinned positions
can reverse or shorten edges incident to pins; layout preserves those positions
and does not promise left-to-right flow on those edges. Bounds failure is visible
even if a different packing could fit: layout does not search upward, shift
columns or move pins to find another packing.

Layer calculations and placement are independent of node, port, edge, dimension
mapping and pin list order. Repeated calls with the same topology, IDs, dimensions,
options and fixed coordinates are deterministic and idempotent. Prior movable
positions do not constrain placement.

The algorithm does not minimize crossings, route wires, pack disconnected regions
into separate bands or optimize for a target aspect
ratio. It uses iterative graph traversal, so long graph chains do not consume
Python recursion depth. Graph traversal is linear apart from sorting. With `P`
pins and `N` nodes, fixed overlap validation costs up to `O(P²)` and obstacle
scanning up to `O(NP)`. Copying also costs space proportional to the supplied
metadata. The direct function has no hard graph size budget or measured latency
guarantee. The node adapter has the finite admission limits below.

## Rejections

`LayoutError` subclasses `ValueError`. Its `.code` and message are the same stable
string and contain no graph payload. A rejection returns no partial graph and
leaves the graph, dimension mapping and pin selection unchanged.

| Code | Meaning / recovery |
| --- | --- |
| `invalid_graph` | Correct graph containers, IDs, labels, ports or edge references/directions. |
| `invalid_geometry` | Supply finite numeric coordinates and valid positive dimensions/nonnegative spacing. |
| `unknown_node_dimension` | Correct an override ID to an existing node ID. |
| `invalid_pinned_nodes` | Supply `None` or a built-in list of nonempty string IDs without duplicates; tuples, sets and other containers are rejected. |
| `unknown_pinned_node` | Correct a selected pin ID to an existing node ID. |
| `overlapping_pinned_nodes` | Move overlapping fixed rectangles or unpin at least one of them. Touching boundaries are valid. |
| `geometry_range` | Arithmetic overflow or a positive dimension/gap too small to represent at the chosen coordinate magnitude. Reduce magnitudes or choose representable geometry. |
| `bounds_exceeded` | A fixed or proposed movable rectangle exceeds bounds. Enlarge bounds, adjust fixed placements/pin selection, move the origin or choose smaller dimensions/spacing. Layout does not search for another packing. |

Bounds and options are validated even for an empty graph or when every node is
pinned. All pinned coordinates and dimensions must describe valid representable
rectangles; an all-pinned call returns an independent copy after validation without
laying out nominal columns. Containment applies to node rectangles, so an empty
graph has no containment obligation. Bounds cover
nodes only; wires and visual decoration extending beyond supplied dimensions
are outside this guarantee. Validation order determines the first error when
several constraints fail.

## Verification

With pytest available, from the repository root:

```powershell
$env:PYTHONPATH = 'src'
python -B -m pytest tests/test_layout.py -q -p no:cacheprovider
```

The tests independently check rectangle separation/containment, directed progress,
cycle placement, disconnected/isolated nodes, pin preservation, obstacle avoidance,
permutation stability, input/result independence, numeric/structural rejection and
recovery after correcting bounds or pin selection. They exercise the
documented JSON boundary directly. Browser rendering, host adoption/persistence
are separate integration boundaries. The retained-node tests below exercise
Runtime capture and persistence; this module does not wire a browser layout command.

## Retained proposal node

`layout_definition(code)` returns an independent declaration with empty state,
`behavior="pure"`, `effects=[]`, a cardinality-one null-schema `run` action input,
a required cardinality-one `request` value input and a cardinality-one `value`
output. Both value ports require exactly `kind` and `value`, with `kind="json"`
and an object payload. There is no default request or implicit fallback graph.
The declaration selects the retained module's `execute_layout` entrypoint.
Publish it through `definition.put` using the normal source capture, SHA256 and
installed artifact pin; publication validates those pins without adding an executor.

For example, this exact request uses the direct function's default options:

```json
{"kind":"json","value":{"graph":{"nodes":[{"id":"b","label":"B","x":9,"y":8,"ports":[{"id":"in","label":"Input","direction":"in"}]},{"id":"a","label":"A","x":7,"y":6,"ports":[{"id":"out","label":"Output","direction":"out"}]}],"edges":[{"id":"ab","source":{"node":"a","port":"out"},"target":{"node":"b","port":"in"}}]},"options":{}}}
```

The exact result envelope is:

```json
{"kind":"json","value":{"nodes":[{"id":"b","label":"B","x":280.0,"y":0.0,"ports":[{"id":"in","label":"Input","direction":"in"}]},{"id":"a","label":"A","x":0.0,"y":0.0,"ports":[{"id":"out","label":"Output","direction":"out"}]}],"edges":[{"id":"ab","source":{"node":"a","port":"out"},"target":{"node":"b","port":"in"}}]}}
```

Object key order is immaterial. Array order and metadata survive unchanged.
The request payload must contain exactly `graph` and `options`. `options` must
be an object containing only the eight keyword names in the API above. Omitted
options use their existing defaults; pairs and rectangles use JSON lists,
for example `{"origin":[-20,-30],"node_dimensions":{"a":[180,100]},
"pinned_node_ids":["b"]}`. `null` is supported only for options whose direct
default permits `None`: dimensions, bounds and pin selection.

Before placement the adapter validates and detaches the entire tagged request
through `plaina.serialization` with
`Limits(max_bytes=1048576,max_depth=64,max_values=100000)`. This includes all
uninterpreted graph metadata. It admits at most **1024 nodes and 4096 edges**,
inclusively, then delegates geometry and pins to `layout_graph`. It validates the
complete tagged output with the same codec limits. Invalid Unicode, nonfinite
metadata, unsupported Python values, cycles and budget excess are rejected;
there is no clipping, truncation or partial successful result. These limits do
not alter the direct API. Runtime's observation, nesting, cumulative evaluation
and retained input-plus-output budgets also apply and can reject smaller values.

## Compose, preview and capture

Use ordinary value bindings:

```text
state-bearing JSON producer.value -> layout.request
layout.value -> select.input (path = []) -> encode_json.input -> explicit sink.input
```

Use the existing `select` and `encode_json` definitions from
`plaina.node_library`, backed by their retained module bytes. Runtime uses exact
schema compatibility for bindings. Specialize `select`'s generic JSON input
schema to the layout object's schema before publishing that declaration:

```python
from copy import deepcopy
from plaina.layout import layout_definition
from plaina.node_library import node_definition

proposal_body = layout_definition(layout_code)
selection_body = node_definition(library_code, "select")
selection_body["ports"][0]["type"] = deepcopy(proposal_body["ports"][2]["type"])
encoder_body = node_definition(library_code, "encode_json")
```

Here `layout_code` and `library_code` are ordinary validated retained-source Code
records. An empty selection path passes the whole proposal to the encoder;
`["nodes",0,"id"]` selects the first node's ID instead. The producer must declare
the same tagged-object output schema as `layout.request`. It can own editable
instance state and read it with `state_current`, preserving state observations.
No special settings-edit capability is needed.

Publication, placement, connection and repeated `runtime.evaluate` calls create
no execution occurrence. Connecting an explicit sink with a value binding alone
does not run it. To retain a proposal and the consumed request/source observations,
submit to the layout action explicitly (using the actual node and definition refs):

```python
capture_command = {"id": "capture-layout-1", "op": "execution.submit", "args": {
    "target": {"node": layout_node, "port": "run"},
    "expected_definition": layout_revision, "inputs": {}, "parent": None}}
receipt = runtime.invoke(capture_command)
assert receipt["error"] is None
execution_ref = receipt["refs"]["execution"]
execution = runtime.inspect(execution_ref)["body"]
assert execution["status"] == "succeeded", execution["error"]
proposal = runtime.read({"kind": "execution_output", "execution": execution_ref,
                         "port": "value"})
consumed_request = execution["inputs"]["request"]
```

An accepted receipt alone does not prove success: check the execution status and
read its output. The sink remains untouched. A separate, independently requested
submission to `sink.run` can write the encoded proposal; this is a deliberate
effect owned by that sink. No action route is needed for the value composition.

Changing the producer with `state.compare_set` and its current state revision
affects the next preview and a fresh explicit occurrence. Previously captured
outputs and consumed input/source observations retain their original values.
After closing and reopening the same workspace with `open_workspace(path)`, read
`execution_output` using the saved reference above. Replaying the unchanged
`capture_command` returns its original receipt without evaluating again or creating
another occurrence. Reusing its ID with different arguments fails with
`command_conflict`; use a fresh ID for a deliberately new capture.

A proposal is a detached value and retained execution evidence. Neither preview
nor capture adopts coordinates into a host view, changes authored Runtime topology,
or saves a presentation file. The host owns adoption and saving independently.

## Adapter errors and recovery

Missing required input and wrong tagged kinds/shapes are refused before execution
admission. Public Runtime JSON validation can also refuse invalid Unicode,
nonfinite numbers, excessive bytes or nesting before the leaf is called.
Well-typed object requests with invalid graph/options, geometry/pins or adapter
budgets can be locally accepted and subsequently record `status="failed"`,
`outputs=null`. No proposal or downstream sink effect is published for that work.

Adapter errors use the public error `message` as their sanitized detail:
`Layout proposal rejected: <code>`. Geometry errors use `invalid_result` and
preserve the payload-free `LayoutError.code` values in the rejection table above,
including `invalid_graph`, `overlapping_pinned_nodes` and `bounds_exceeded`.
Codec byte/depth/value excess uses `size_limit` with `byte_limit`, `depth_limit`
or `value_limit`; node/edge excess uses `size_limit` with `graph_count_limit`.
Other codec failures use `invalid_result` with the strict codec code, such as
`invalid_unicode`, `non_finite_number` or `unsupported_type`. Invalid request or
option fields receive fixed messages describing the required shape, without
echoing payloads. Runtime budget errors retain Runtime's own sanitized messages.

Correct the producer through a revision-checked state command, preview the new
value, and explicitly submit with a fresh command ID. The earlier failed
execution and its consumed evidence remain readable; reading its output reports
`execution_unsuccessful`. Retrying the original ID preserves the original failure.

For installed-node verification, build a wheel into a task-owned temporary wheel
directory, install with `pip install --no-index --no-deps --target <isolated-target>
<wheel>`, set `PYTHONPATH` to that target and run:

```powershell
python -B -m pytest tests/test_layout_node.py tests/test_layout.py tests/test_definitions.py -q -p no:cacheprovider
```

The node tests retain the actual installed candidate bytes and verify real
SQLite records, file sentinels, current-state changes, failure recovery and
workspace reopen/replay, alongside independent geometry and metadata oracles.
