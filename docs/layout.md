# Deterministic canvas layout

Use `plaina.layout.layout_graph` to propose a left-to-right arrangement of a
browser canvas graph. It returns a deep copy with new node `x` and `y` values.
The caller owns adopting, displaying and saving that proposal. Layout performs
no I/O, execution, callbacks or implicit state changes.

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
metadata. There is no hard graph size budget or measured latency guarantee.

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
and execution adapters are separate integration boundaries; this Python module
does not wire a browser layout command.
