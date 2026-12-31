# Deterministic canvas layout

Use `plaina.layout.layout_graph` to propose a left-to-right or top-to-bottom arrangement of a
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

For a tall workspace, select physical vertical flow explicitly. This fork/join
keeps the authored node order while placing ranks in rows:

```python
graph = {
    "nodes": [
        {"id": identity, "label": identity, "x": -17, "y": 23,
         "ports": [{"id": "in", "label": "Input", "direction": "in"},
                   {"id": "out", "label": "Output", "direction": "out"}]}
        for identity in ["d", "c", "a", "b"]
    ],
    "edges": [
        {"id": identity, "source": {"node": source, "port": "out"},
         "target": {"node": target, "port": "in"}}
        for identity, source, target in [
            ("ab", "a", "b"), ("ac", "a", "c"), ("bd", "b", "d"), ("cd", "c", "d")]
    ],
}
proposal = layout_graph(graph, direction="top_to_bottom", node_width=10, node_height=6,
                        horizontal_spacing=3, vertical_spacing=4, origin=(0, 0),
                        bounds=(0, 0, 23, 26))
assert [(n["id"], n["x"], n["y"]) for n in proposal["nodes"]] == [
    ("d", 0, 20), ("c", 13, 10), ("a", 0, 0), ("b", 0, 10)]
```

## API and graph contract

```python
layout_graph(graph, *, direction="left_to_right", horizontal_spacing=80, vertical_spacing=40,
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
| `direction` | Exactly the built-in string `left_to_right` (default) or `top_to_bottom`. No coercion, aliases or string subclasses. |
| `horizontal_spacing` | Physical horizontal gap: between nominal columns for left-to-right, or between movable slots and after clearing a colliding pin for top-to-bottom. |
| `vertical_spacing` | Physical vertical gap: between movable slots and after clearing a colliding pin for left-to-right, or between nominal rows for top-to-bottom. Both gaps are nonnegative canvas units; zero allows touching rectangles. |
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

Both directions use the same strongly connected regions and longest-path ranks
of the condensed graph. For `left_to_right`, ranks occupy columns and members
stack vertically. For `top_to_bottom`, ranks occupy rows and members occupy
horizontal slots. Edges between distinct regions whose endpoints are both
movable therefore advance physically right or down respectively, including
acyclic regions before and after cycles. Backward/internal cycle edges remain unchanged.

Members within each rank sort by case-sensitive Unicode ID order. Disconnected
regions and isolated nodes share ranks, starting at rank zero without predecessors.
Column advance uses the widest member; row advance uses the tallest member,
including nominal dimensions of pins. An entirely pinned rank still reserves
its nominal extent before a later movable rank. Actual pin coordinates do not
move nominal columns or rows. Width, height, origin and bounds retain their
physical meanings in both directions; authored records are never transposed.

Before placement, layout validates all fixed rectangles for overlap and inclusive
bounds containment. Movable nodes start at the origin's `y` in each nominal column
and stack by ID, omitting pins from the stack. For each movable rectangle, fixed
obstacles are checked in increasing top coordinate, breaking ties by node ID. On
an intersection, the movable node advances to the obstacle's bottom plus
`vertical_spacing` before continuing the scan. A wide pin may obstruct several
columns. In `top_to_bottom`, movable nodes instead start at the origin's `x` in
each row and advance rightward by width plus `horizontal_spacing`. Fixed obstacles
are scanned by increasing left edge, breaking ties by Unicode node ID; a collision
advances the movable rectangle to that obstacle's right edge plus
`horizontal_spacing`. A tall pin may obstruct several rows. These ordered scans
cannot re-enter an obstacle already cleared. Only actual intersections cause an advance; touching edges or corners
are valid, and pins need not maintain spacing from other rectangles.

This policy returns no overlapping occupied rectangles. Arbitrary pinned positions
can reverse or shorten edges incident to pins; layout preserves those positions
and does not promise the selected flow on those edges. Bounds failure is visible
even if a different packing could fit: layout does not search backward, shift
ranks or move pins to find another packing. Full physical rectangles must fit.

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
guarantee. The node adapter has the finite admission limits below. These statements
describe `layout_graph`; the separate `align_graph` operation is bounded even
when called directly, as described below.

## Rejections

`LayoutError` subclasses `ValueError`. Its `.code` and message are the same stable
string and contain no graph payload. A rejection returns no partial graph and
leaves the graph, dimension mapping and pin selection unchanged.

| Code | Meaning / recovery |
| --- | --- |
| `invalid_direction` | Supply exactly `left_to_right` or `top_to_bottom` as a built-in string. Checked even for empty/all-pinned graphs. |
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

For example, this exact request selects vertical flow with physical dimensions and gaps:

```json
{"kind":"json","value":{"graph":{"nodes":[{"id":"b","label":"B","x":9,"y":8,"ports":[{"id":"in","label":"Input","direction":"in"}]},{"id":"a","label":"A","x":7,"y":6,"ports":[{"id":"out","label":"Output","direction":"out"}]}],"edges":[{"id":"ab","source":{"node":"a","port":"out"},"target":{"node":"b","port":"in"}}]},"options":{"direction":"top_to_bottom","node_width":10,"node_height":6,"horizontal_spacing":3,"vertical_spacing":4}}}
```

The exact result envelope is:

```json
{"kind":"json","value":{"nodes":[{"id":"b","label":"B","x":0.0,"y":10.0,"ports":[{"id":"in","label":"Input","direction":"in"}]},{"id":"a","label":"A","x":0.0,"y":0.0,"ports":[{"id":"out","label":"Output","direction":"out"}]}],"edges":[{"id":"ab","source":{"node":"a","port":"out"},"target":{"node":"b","port":"in"}}]}}
```

Object key order is immaterial. Array order and metadata survive unchanged.
The request payload must contain exactly `graph` and `options`. `options` must
be an object containing only the nine keyword names in the API above. Omitted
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

Changing direction, spacing, dimensions or pins in the producer's request with
`state.compare_set` and its current state revision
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
including `invalid_direction`, `invalid_graph`, `overlapping_pinned_nodes` and `bounds_exceeded`.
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

## Selected-node alignment

Align one authored coordinate to an existing node without rebuilding the rest
of an arrangement:

```python
from plaina.layout import align_graph

graph = {
    "nodes": [
        {"id": "c", "label": "C", "x": 90, "y": 40, "ports": []},
        {"id": "a", "label": "A", "x": -5, "y": 12,
         "ports": [{"id": "out", "label": "Output", "direction": "out"}]},
        {"id": "b", "label": "B", "x": 3, "y": 70,
         "ports": [{"id": "in", "label": "Input", "direction": "in"}]}],
    "edges": [{"id": "ab", "source": {"node": "a", "port": "out"},
               "target": {"node": "b", "port": "in"}}],
    "metadata": {"tags": ["authored", {"visible": True}]}}
proposal = align_graph(graph, node_ids=["b", "c"], anchor_node_id="a", axis="x")
assert [(n["id"], n["x"], n["y"]) for n in proposal["nodes"]] == [
    ("c", -5, 40), ("a", -5, 12), ("b", -5, 70)]
assert graph["nodes"][0]["x"] == 90
```

`align_graph(graph, *, node_ids, anchor_node_id, axis)` requires exactly the
built-in string `"x"` or `"y"`, a built-in list of unique nonempty existing
node IDs, and one nonempty existing anchor ID. The anchor may be outside the
selection or included in it. Each selected node receives the anchor's original
coordinate on that axis, including its integer/float type and floating zero
sign. Every other coordinate, unselected node, edge, port, ID, array order and
valid JSON metadata survives. Selection order makes no difference. Repeating
the alignment is idempotent. Returned containers are detached throughout.

Deliberate overlaps are allowed. Alignment does not infer dimensions, pack
rectangles or rank topology. An empty selection returns a detached unchanged
graph after validating the complete request, including the anchor and all
unselected records. An empty graph cannot supply an existing anchor.

Both the direct function and retained adapter validate/detach the entire combined
tagged request and validate the complete tagged result with
`Limits(max_bytes=1048576,max_depth=64,max_values=100000)`. They admit at most
1024 nodes and 4096 edges, inclusively. Graph structure uses the same validator
as `layout_graph`; all metadata must also be strict acyclic JSON with valid
Unicode and finite numbers. The direct function raises payload-free `LayoutError`
codes: `invalid_axis`, `invalid_node_ids`, `unknown_selected_node`,
`invalid_anchor_node`, `unknown_anchor_node`, `invalid_graph`, `invalid_geometry`,
`graph_count_limit`, or the strict serialization code. No rejection mutates
inputs or returns a partial proposal. These bounds do not change `layout_graph`.

For an ordinary retained node, use `alignment_definition(layout_code)` with the
captured installed `layout.py` bytes and normal source/artifact pins described
above. It selects `execute_alignment` and declares the same pure, empty-state,
no-effects ports as `layout_definition`. The tagged request payload has exactly
four fields:

```python
alignment_request = {"kind": "json", "value": {
    "graph": graph, "node_ids": ["b", "c"], "anchor_node_id": "a", "axis": "x"}}
```

Compose `producer.value -> alignment.request`, then
`alignment.value -> select.input -> encode_json.input`, using an empty `select`
path for the complete proposal. Specialize the existing `select` input to the
exact tagged-object schema shown above, just as for layout. No graph-schema
relaxation is needed. A state-bearing producer can retain this request and
expose its current state observation. An explicit sink remains separately run.

Publication, placement, wiring and preview create no execution records. To
capture the proposal, use the `execution.submit` example above with the
alignment node and its definition revision as target, a fresh command ID, and
empty explicit inputs when wired to the producer. Check `status="succeeded"`
before reading `execution_output`. The saved occurrence retains the original
request, consumed source state revision and captured code/topology identity.
Capture does not change authored topology, adopt the coordinates into a view,
save a presentation file or run a downstream sink.

Revise the producer's `request.graph` anchor coordinate, `node_ids` or `axis`
through `state.compare_set` using its current revision. Fresh previews and fresh
explicit submissions use that revision; earlier outputs and consumed observations
stay unchanged. A well-typed unknown-anchor request can be accepted and then
record `status="failed"`, `outputs=null`, with `invalid_result` and
`Layout proposal rejected: unknown_anchor_node`. Correct the producer and submit
a fresh command to recover, retaining the failed occurrence. Structural and
selection errors use the same sanitized `invalid_result` convention; byte,
depth, value and graph-count excess use `size_limit`. Missing/wrong-tag inputs
are pre-admission refusals with no occurrence.

Close and reopen the same workspace with `open_workspace(path)`, then read saved
`execution_output` references and inspect execution `inputs.request.sources`
for exact consumed revisions. Reading those records does not run producers.
Replaying an unchanged capture command returns its original receipt without
invoking either producer or alignment leaf. Reusing its ID with changed
arguments returns `command_conflict`.

After building/installing the candidate wheel into its own isolated target as
described above, set `PYTHONPATH` to that target and run:

```powershell
python -m pytest tests/test_layout_alignment.py tests/test_layout.py tests/test_layout_node.py -q -p no:cacheprovider
```

These focused checks cover alignment's literal coordinate oracles, complete
request/result limits, real retained FileStore captures, editable composition,
SQLite persistence, correction and reopen/replay. Full installed-product
qualification remains a separate check of the merged candidate.


## Selected-card separation

`separate_graph(graph, *, node_ids, node_dimensions, gap)` returns a detached
proposal that clears collisions for only the selected nodes. Dimensions must
supply one finite, positive `[width, height]` pair for every graph node; `gap`
is finite and nonnegative. Selection must contain unique existing IDs. Every
unselected rectangle stays fixed, including deliberate overlaps among them.
Selected nodes are processed in graph order, retain their x coordinate, and
start at their authored y. A selected card advances below the largest bottom
among its positive-area intersections plus `gap`; touching edges are clear.
Each selected card scans horizontally relevant obstacles once in vertical order,
finishing each collision window before advancing past its largest bottom.
The dimensions describe the caller's rendered cards, not an inferred style.

```python
from plaina.layout import separate_graph

proposal = separate_graph(
    graph,
    node_ids=["display", "review"],
    node_dimensions={node["id"]: [180, 90] for node in graph["nodes"]},
    gap=16,
)
# Inspect the proposal before adopting it in the browser embedding.
```

The browser adoption API accepts the complete workspace state, not a graph:

```js
const state = view.getState();
state.pages.find(page => page.id === "notes").graph = proposal;
view.setState(state);
```

`separation_definition(code)` selects the ordinary pure `execute_separation`
leaf. Its `request` value has exactly `graph`, `node_ids`, `node_dimensions`
and `gap`. It uses the layout proposal's complete strict JSON codec budget
(1 MiB, depth 64, 100,000 values) and graph limits (1,024 nodes, 4,096 edges).
Invalid or unrepresentable geometry is refused without a partial result. The
proposal neither changes authored graph state nor invokes a provider. A caller
chooses whether and when to adopt it. This is distinct from automatic placement:
opening, loading or fitting the canvas does not rearrange cards.

The installed Chrome check covers explicit adoption, Save/reload/Load/Fit and
actual top-hit accessibility, including a blocking-overlay negative control:

`python -B -m pytest -q -p no:cacheprovider tests/test_workflow_separation.py::test_separate_and_reopen_in_chrome`
