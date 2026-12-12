# Space selected presentation origins

`plaina.graph_distribute.distribute_origins(graph, selected_node_ids, axis)`
returns a complete detached graph proposal. Choose `"x"` or `"y"`. Selected
origins sort by that coordinate, with ties resolved by stored node order. The
first and last selected origins stay exact; intermediate origins receive equal
coordinate intervals. Stored node order, the other axis, IDs, labels, ports,
edges and unrelated metadata remain unchanged. Empty, single and pair selections
are validated no-ops. Widths do not affect spacing.

```python
from plaina.graph_distribute import distribute_origins

graph = {
    "nodes": [
        {"id": "c", "label": "C", "x": 30, "y": 8, "ports": []},
        {"id": "a", "label": "A", "x": 0, "y": 9, "ports": []},
        {"id": "b", "label": "B", "x": 4, "y": 10, "ports": []},
        {"id": "u", "label": "Unselected", "x": 99, "y": 11, "ports": []},
    ],
    "edges": [],
    "name": "Saved presentation",
}
proposal = distribute_origins(graph, ["b", "c", "a"], "x")
assert [node["id"] for node in proposal["nodes"]] == ["c", "a", "b", "u"]
assert [node["x"] for node in proposal["nodes"]] == [30, 0, 15, 99]
assert [node["y"] for node in proposal["nodes"]] == [8, 9, 10, 11]
assert graph["nodes"][2]["x"] == 4
```

Only built-in JSON types are accepted. Every operand and all graph metadata are
validated before selection, including unselected nodes and later records.
JSON-shaped references remain literal data. Aliased containers are detached into
independent output containers; no-op proposals are detached too. Integral endpoint
coordinates produce integers for exactly integral intervals; fractional intervals
use ordinary Python floating point arithmetic. Endpoint representations, including
signed zero, are retained.

The public [graph clipboard](graph-clipboard.md) constraints apply: at most 1000
nodes, 5000 edges, 256 ports per node, valid unique identities and endpoints, and
finite coordinates within ±1000000000. Every selected identity must be valid,
unique and present; the selection contains at most 1000 IDs. Proposed coordinates
are validated again before return.

The complete combined tagged request and complete tagged result use public
`GRAPH_LIMITS`: 1048576 compact strict UTF-8 JSON bytes, container depth 32 and
100000 value occurrences, inclusive. Object keys count as values; escaped
characters count at their serialized byte size. These graph-specific budgets
replace the smaller supplied-data leaf budgets. Coordinate growth can exceed the
result budget even when the request fits. Runtime's Observation, provenance and
retained-execution limits still apply unchanged. No partial output is returned.

Errors have the fixed payload-free message `Graph distribution request rejected`:

| Code | Meaning |
| --- | --- |
| `invalid_command` | Wrong request, axis, graph, coordinate or unsupported/cyclic JSON |
| `invalid_selection` | Malformed, duplicate, unknown or excessive selected IDs |
| `invalid_utf8` | Invalid Unicode scalar text anywhere in the operands |
| `size_limit` | Graph count or complete request/result serialization budget exceeded |

## Compose, inspect and retain

Capture the installed `graph_distribute.py` using public `file.reference` and
`source.capture` commands. Pass its capture reference, source SHA-256, installed
Runtime artifact SHA-256 and an entrypoint in a Code record to
`distribution_definition(code)`. It returns a detached ordinary pure Python leaf
selecting `execute_distribute`, with `effects=[]`, empty object state and no
defaults. Construction performs no reads, registration or evaluation.
`definition.put` verifies the source digest and artifact identity.

The required single value input is `request`, using the existing generic JSON
schema and this envelope:

```json
{"kind":"json","value":{"graph":{"nodes":[{"id":"c","label":"C","x":30,"y":8,"ports":[]},{"id":"a","label":"A","x":0,"y":9,"ports":[]},{"id":"b","label":"B","x":4,"y":10,"ports":[]},{"id":"u","label":"Unselected","x":99,"y":11,"ports":[]}],"edges":[]},"selected_node_ids":["b","c","a"],"axis":"x"}}
```

The request object contains exactly `graph`, `selected_node_ids` and `axis`.
Output `value` contains the complete graph in the same generic JSON envelope.
The single `run` action has a null schema.

The installed composition exercised by `tests/test_graph_distribute.py` is:
ordinary state-bearing request producer → Distribution → existing Select
(`path=["nodes",2,"x"]`) → Encode JSON → connected explicit file sink. Select
returns the JSON integer `15`; Encode JSON returns Text `15`. Each leaf uses
public retained source captures and normal `graph.edit` current-value bindings.
A separately saved presentation remains at its original coordinates.

Construction, placement, wiring, `state.compare_set` producer edits and repeated
previews create no occurrences and never activate the sink. Distribution does
not save or adopt the graph, execute graph contents, call callbacks or perform
automatic topology layout. To retain the whole proposal, submit
`execution.submit` to Distribution's `run`, with a fresh command ID, current
`expected_definition` revision, wired inputs (or an explicit tagged `request`)
and `parent=null`. Inspect the occurrence status; admission alone is not success.
The successful occurrence retains exact inputs, ordered consumed state and
definition revisions, pinned code and the complete graph proposal.

Read the saved proposal with `runtime.read` using
`{"kind":"execution_output","execution":receipt["refs"]["execution"],"port":"value"}`.
This reads retained evidence rather than evaluating current producers. To publish
the proposal to a presentation, the caller must separately own its save/revision
boundary; Distribution supplies no persistence command.

For failure recovery, change the producer's `selected_node_ids` to `["unknown"]`.
Preview reports `invalid_selection` without creating an occurrence. An explicit
Run with this otherwise admissible request is accepted and finishes failed with
null outputs. Correct the producer using `state.compare_set` with its current
revision, restore `["b","c","a"]`, and submit a fresh command ID. The new
occurrence uses the corrected revision; the earlier success and failure remain
unchanged. Missing inputs and wrong tags instead refuse admission and create no
occurrence.

After actual workspace close/reopen, saved-output reads and exact command replay
do not evaluate producers or repeat effects. Replaying a failed command does not
retry it. Only explicitly running the connected sink writes its file; running
Distribution does not activate downstream consumers.

## Verification

Build and install the candidate wheel into a dedicated temporary target as
described in [development](development.md), put that target on `PYTHONPATH`, then
run with the configured Python interpreter:

```text
python -B -m pytest tests/test_graph_distribute.py -q -p no:cacheprovider
```

The suite also builds and installs its own candidate wheel into test-owned
scratch, compares all installed Python module bytes with the checkout and verifies
wheel artifact identity. It exercises real FileStore captures, public Runtime
commands, independent SQLite snapshots, an actual database reopen, source and
artifact refusal, literal spacing oracles, alias detachment, complete metadata
validation, inclusive/one-over graph and serialization budgets, correction and
the real connected sink. A test-only producer read counter verifies that replay
and saved reads perform no producer evaluation. No shared dependency environment
is modified. Neighboring graph clipboard and node-library suites provide
supporting regressions; full product qualification belongs to the integrator.
