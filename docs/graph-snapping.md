# Grid snapping proposals

Use `plaina.graph_snap.snap_selection(graph, selected_node_ids, *, spacing, origin)`
to round selected presentation nodes' authored `x`/`y` origins to a supplied grid.
It returns a complete detached graph dictionary. The caller owns applying or
saving that proposal. Snapping does not execute the supplied graph's nodes,
resolve references, or add browser controls.

`spacing` is a built-in integer from 1 through 1,000,000,000. `origin` is a
two-element built-in integer list, each axis within ±1,000,000,000. Booleans and
float options are refused. Coordinates retain the existing
[clipboard graph contract](graph-clipboard.md#graph-shape-and-bounds): built-in
integers or finite floats within those same bounds. Selected coordinates become
integer grid coordinates. Unselected coordinates retain their representation.

Each axis rounds to the nearest `origin + k * spacing`. Exact halfway ties choose
the greater coordinate, including negative ties. With spacing `10` and origin
`[0, 0]`, `(14, -15)` becomes `(10, -10)` and `(-16, 25)` becomes `(-20, 30)`.
Floating coordinates are compared using their exact binary rational values;
subtraction or division does not round a value onto a halfway tie.

Node/edge order, IDs, ports, endpoints, viewport and all metadata remain intact.
Selections must be built-in lists of unique existing node IDs. An empty selection
still validates the complete graph and options. All original data is validated
before transformation, including data that would be overwritten. Invalid
unselected records, duplicate/unknown selections and rounded coordinates outside
the coordinate bounds refuse the entire proposal without mutating inputs.
Repeated aliases become independent result trees. Opaque references remain data.

The complete combined tagged request and complete tagged result each use public
`GRAPH_LIMITS`: 1,048,576 compact UTF-8 bytes, 32 container levels and 100,000
key/value occurrences. These envelopes count toward the limits, as does
unselected metadata. Rounding can increase encoded size and refuse output even
when the input fits. Graph/selection validation reuses public clipboard
operations, including their node, edge, port and identity bounds.

## Compose and retain

`snap_definition(code)` declares an ordinary retained Python leaf. Supply a
FileStore source capture of the installed `graph_snap.py` bytes, their SHA-256 and
the installed Runtime artifact digest. Publish through `definition.put`, then
place and wire the node with public Runtime graph commands. The factory only
constructs a detached declaration, setting entrypoint `execute_snap`.

The leaf has required single value input `request`, single value output `value`,
one null-schema action input `run`, empty defaults/state and pure behavior with
`effects=[]`. Input and output are generic tagged JSON objects. The request
payload must contain exactly `graph`, `selected_node_ids`, `spacing` and `origin`:

```json
{"kind":"json","value":{"graph":{"nodes":[{"id":"a","label":"Notes","x":14,"y":-15,"ports":[]}],"edges":[],"viewport":{"zoom":1}},"selected_node_ids":["a"],"spacing":10,"origin":[0,0]}}
```

The output is the complete proposed presentation:

```json
{"kind":"json","value":{"nodes":[{"id":"a","label":"Notes","x":10,"y":-10,"ports":[]}],"edges":[],"viewport":{"zoom":1}}}
```

Connect an editable JSON request producer to Snap `request`, then Snap `value` to
the existing JSON Select `input`. Select path `["nodes", 0, "y"]` returns tagged
JSON `-10`. Runtime bindings require matching schemas; narrow Select's input
declaration to the same tagged-object schema while retaining its implementation.
See [ordinary collection nodes](node-library.md) and [Runtime](runtime.md).

Construction, publication, wiring, edits and current evaluation create no
execution occurrence. Deliberate `execution.submit` on Snap `run` retains one
occurrence with the complete original request, consumed state/definition sources
and captured code. Correcting the producer changes later evaluation; the original
saved output remains unchanged after close/reopen. Replaying the same command
returns its original receipt without reevaluating. Retaining a proposal does not
save or adopt the presentation. Runtime's cumulative evaluation, input and
retained-output budgets remain independently applicable and unchanged.

## Refusal and correction

The direct helper raises payload-free `ClipboardError` codes. Options use
`invalid_spacing` or `invalid_origin`; graph/selection/codec codes follow the
clipboard contract. `execute_snap` maps size/count/depth failures to `size_limit`
and other transformation refusals to `invalid_result`, with a sanitized category
message. No error includes graph values or reference contents.

Missing/wrong tagged inputs refuse admission without an occurrence. A valid
tagged object with invalid transformation operands can be admitted and retained
as failed with null outputs and complete consumed inputs. Correct the producer
or options and Run with a fresh command ID. The original failed evidence stays
available. Source digest, missing capture and artifact mismatches refuse
definition publication. Large operands may fit the leaf codec but exceed the
Runtime's cumulative retained budget; reduce metadata rather than raising host
limits.

## Verification

Build a wheel and install it into a dedicated temporary target using the
[development instructions](development.md). With that installed target on
`PYTHONPATH`, run from the checkout:

```text
python -m pytest tests/test_graph_snap.py -q -p no:cacheprovider
```

The suite checks exact rounding, alias isolation, full operand and output limits,
source/artifact refusal and real FileStore/Runtime composition with JSON Select.
It compares durable database state around previews, retains success/failure
evidence, and checks correction, close/reopen and command replay. It supplies no
browser interaction or background execution claim.
