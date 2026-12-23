# Inspect selected origin extents

`plaina.graph_bounds.selection_bounds(graph, selected_node_ids)` reports the
authored coordinate origins of selected presentation nodes. It does not infer
card sizes, measure rendered pixels, move nodes, fit a browser camera or publish
a graph. IDs follow stored graph order, regardless of selection order.

```python
from plaina.graph_bounds import selection_bounds

graph = {"nodes": [
    {"id": identity, "label": identity, "x": origin_x, "y": origin_y, "ports": []}
    for identity, origin_x, origin_y in (("c", 30, -2), ("a", 0, 8), ("b", 4, 3), ("u", 99, 99))
], "edges": []}
assert selection_bounds(graph, ["b", "c", "a"]) == {
    "node_ids": ["c", "a", "b"], "bounds": {
        "min_x": 0, "min_y": -2, "max_x": 30, "max_y": 8,
        "width": 30, "height": 10}}
assert selection_bounds(graph, []) == {"node_ids": [], "bounds": None}
```

A singleton has zero width and height. Width and height are the maximum minus
minimum origins on each axis; they can span twice the permitted coordinate
magnitude. The input graph, metadata, order and coordinates remain unchanged.
References in metadata remain literal data and are never read.

The complete graph and selection are admitted through public
`graph_clipboard.copy_selection`, including unselected nodes, ports, edges and
metadata. Duplicates, unknown selected IDs, dangling endpoints, boolean
coordinates, nonfinite numbers and coordinates outside ±1,000,000,000 are refused
atomically. No partial result is returned.

## Retain an editable report

Use an installed wheel and `open_workspace` from `plaina.runtime`. Reference the
installed `plaina.graph_bounds.__file__` with `file.reference`, then capture it
with `source.capture`. Construct a Code record with that capture as `source`,
the SHA-256 of the exact captured bytes as `sha256`, the workspace's
`describe()["artifact_sha256"]` as `artifact_sha256`, and a nonempty `entrypoint`.
`bounds_definition(code)` returns a detached declaration selecting
`execute_bounds`; publish it with `definition.put` and place it with `graph.edit`.
Publication verifies source and wheel identity.

The declaration has empty object state, no defaults, pure behavior and no
effects. Its `request` input and `value` output use the existing generic tagged
JSON schema and cardinality `one`. Its `run` action accepts null. Supply exactly
this tagged request via settings or an editable connected JSON producer:

```json
{"kind":"json","value":{"graph":{"nodes":[{"id":"c","label":"c","x":30,"y":-2,"ports":[]},{"id":"a","label":"a","x":0,"y":8,"ports":[]},{"id":"b","label":"b","x":4,"y":3,"ports":[]},{"id":"u","label":"u","x":99,"y":99,"ports":[]}],"edges":[]},"selected_node_ids":["b","c","a"]}}
```

Connect `value` to an existing Select node's `input`, with its `path` setting
`{"kind":"json","value":["bounds","width"]}`. Connect Select `value` to a
`value_adapters.adapter_definition(code, "json_to_number")` node's `input`.
The resulting numeric report is 30. A second Select with path
`["bounds","height"]` followed by `json_to_number` reports 10. Publish Select
from retained `node_library.py` and the adapter from retained
`value_adapters.py`. These exact schemas wire without modifying declarations.
An empty selection's null bounds require an explicit alternative selection or
handling branch before numeric extraction.

Publishing, editing, wiring and current evaluation create zero occurrences and
do not activate a connected effectful sink. Submit `execution.submit` explicitly
to the bounds node's `run`, with its current `expected_definition`, empty
`inputs`, `parent: null` and a fresh caller-owned command ID. Inspect the
accepted execution's status. A successful run retains the exact request, ordered
consumed state/definition revisions and tagged result. It does not execute
downstream consumers or adopt presentation coordinates. Run a numeric consumer
explicitly if its derived report also needs retention.

## Limits and recovery

The complete combined tagged request, every complete input Observation including
all Source records, and the complete tagged output must satisfy public
serialization limits of 65,536 UTF-8 bytes, 16 container levels and 32,768 value
occurrences. Limits are inclusive and include envelope overhead. Graph limits
also apply; Runtime keeps its own unchanged admission and retention budgets.
Subclasses, cycles, unsupported values, invalid Unicode and nonfinite numbers
are rejected without coercion or payload-bearing errors.

Boundary failures use `invalid_command`, `invalid_selection`, `invalid_utf8` or
`size_limit` with a fixed payload-free message. Missing or wrongly typed inputs
can be refused before admission. A semantically invalid graph or selection can
be admitted and then fail; its failure retains the consumed inputs and has null
outputs. An empty valid selection instead succeeds with `bounds: null`.

Correct the producer through its normal state edit or graph commands, then
submit a fresh ID. The earlier success or failure remains unchanged. After
closing and reopening the SQLite workspace, use `read` with
`{"kind":"execution_output","execution": execution_ref,"port":"value"}`
to read original successful output. Failed runs remain inspectable; output reads
return `execution_unsuccessful`. Replay the exact original accepted command ID
and body to recover its original receipt without reevaluating or creating new
effects. Reusing an ID for another request is a command conflict.

The installed workflow, source/artifact checks, numeric consumers, failure,
correction and reopen/replay are exercised by
`python -m pytest tests/test_graph_bounds.py -q -p no:cacheprovider` against an
isolated installed candidate wheel. Worker checks are scoped evidence;
independent review and merged-tree qualification remain separate.
