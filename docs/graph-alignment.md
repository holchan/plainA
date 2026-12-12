# Align selected node origins

`plaina.graph_align.align_selection` sets the origins of selected presentation
nodes to an explicit `x` or `y` coordinate. It returns the complete detached
graph, preserving source node/edge order, IDs, ports, labels, metadata and every
unselected value. Selection order does not reorder nodes. Crossing, self and
parallel edges remain intact.

```python
from plaina.graph_align import align_selection

graph = {"nodes": [
    {"id": "c", "label": "Context", "x": -3, "y": 8, "ports": []},
    {"id": "a", "label": "Text", "x": 10, "y": 2, "ports": []},
    {"id": "b", "label": "Preview", "x": 4, "y": -1, "ports": []},
], "edges": [], "view": {"zoom": 1.25}}

aligned = align_selection(graph, ["b", "a"], axis="x", coordinate=7)
assert [(n["id"], n["x"], n["y"]) for n in aligned["nodes"]] == [
    ("c", -3, 8), ("a", 7, 2), ("b", 7, -1)]
vertical = align_selection(graph, ["b", "a"], axis="y", coordinate=-5)
assert [(n["x"], n["y"]) for n in vertical["nodes"]] == [
    (-3, 8), (10, -5), (4, -5)]
assert graph["nodes"][1]["x"] == 10
assert aligned["view"] == {"zoom": 1.25}
```

This is literal origin alignment. The target axis receives the supplied numeric
type and signed zero; the other axis retains its exact value and representation.
It does not infer card dimensions, avoid overlaps, resolve references or execute
nodes. Even an empty selection validates the axis, coordinate and entire graph
before returning independent unchanged contents.

## Use an ordinary retained node

Capture the installed `graph_align.py` through the workspace FileStore using
`file.reference` and `source.capture`. Pass the capture reference, source SHA-256,
installed artifact SHA-256 and an entrypoint in the ordinary Code record to
`alignment_definition(code)`. The factory returns a detached declaration with
entrypoint `execute_alignment`. Publish it with `definition.put`, then place it
with `graph.edit`. Runtime verifies the actual source and artifact pins.

The declaration has empty defaults and state, pure behavior, `effects=[]`, one
null-schema `run` action, one required tagged JSON object `request` input and one
tagged JSON object `value` output. The request payload contains exactly `graph`,
`selected_node_ids`, `axis` and `coordinate`. The output payload is the complete
aligned graph, without an additional `graph` wrapper.

An editable Text can contain the JSON serialization of those four request fields.
Connect Text → existing Decode JSON → Alignment → existing Select (empty path
to inspect the whole graph) → Encode JSON. Runtime requires conservatively equal
binding schemas: narrow Decode JSON's output and Select's input declarations to
the tagged JSON object schema while retaining their existing implementations.
Select's generic output already matches Encode JSON's input. A nonempty Select
path can inspect `nodes` or another literal graph field instead.

Current evaluation previews a proposal without creating an execution or writing
workspace state. Explicit `execution.submit` targeting Alignment's `run` captures
the consumed request, producer state/definition revisions, alignment definition
and full output. Editing the Text changes later evaluations and fresh submissions;
it does not replace earlier evidence. Saved-output reads and replaying the same
command ID return original evidence without recomputing or running connected
effects, including after close/reopen.

Alignment Run retains a proposal. Publishing coordinates to a presentation or
writing a file requires a separately authorized operation with the appropriate
current revision checks. Merely connecting a downstream effect does not run it.
This module supplies no browser gesture or workspace presentation adoption path.

## Admission, limits and recovery

Graph and selection admission reuse public `graph_clipboard.copy_selection`;
see [graph shape and bounds](graph-clipboard.md#graph-shape-and-bounds). Selection
must be a built-in list of unique existing node IDs. Axis is exactly `"x"` or
`"y"`. Coordinate is a built-in finite `int` or `float`, excluding booleans,
within inclusive ±`MAX_COORDINATE` (1,000,000,000 canvas units).

Public `GRAPH_LIMITS` apply to the complete combined tagged request and tagged
output: 1,048,576 compact UTF-8 bytes, 32 container levels and 100,000 key/value
occurrences. Unselected metadata counts. A longer coordinate representation can
make an output exceed the budget even when the request fits. The complete graph
also retains clipboard's node, edge, port and ID limits. Unsupported Python
objects, cycles, non-finite metadata and invalid Unicode are rejected without
coercion. Results and declarations share no mutable containers with inputs or
repeated calls. Avoid concurrent mutation while snapshotting.

Runtime limits remain unchanged and apply independently to observations and
retained evidence; a request fitting the graph codec can still exceed Runtime's
retained output budget. A failed accepted execution publishes no partial proposal.

Errors are payload-free `ApiError` records: `invalid_command` for malformed graph,
axis or coordinate; `invalid_selection` for malformed, duplicate or unknown
selection IDs; `invalid_utf8` for invalid Unicode; and `size_limit` for resource
excess. Runtime may reject malformed input envelopes before an occurrence exists.
An admissible request whose computation fails retains a failed occurrence with
the original inputs and no outputs. Correct the same producer and submit a fresh
command ID. The original failure remains available; replaying its ID does not
retry it. Reading its saved output returns `execution_unsuccessful`.

## Verification

Build a wheel and install it into a dedicated temporary target as described in
[development](development.md). Set `PYTHONPATH` to that installed target and run
from the checkout with the provided dependency interpreter:

```text
python -m pytest tests/test_graph_align.py -q
```

The suite captures actual installed module bytes through FileStore, composes
Text/Decode/Alignment/Select/Encode, compares independent SQLite snapshots around
preview, checks retained inputs/revisions and full results, corrects producers,
and closes/reopens before saved reads and replay. Independent computation counts
and real file sentinels check that inspection never runs connected effects. The
suite also exercises literal coordinates, detachment, complete codec budgets,
late unknown selection failure and real source/digest rejection. These checks
cover the Python proposal boundary; browser gestures and presentation publication
are outside its scope.
