# Occurrence source reader

`occurrence_source_definition(code)` declares an ordinary `read` / `local_read`
leaf with a JSON `request` value, a null `run` action, and `text` and `identity`
outputs. The request is exactly `{ "execution": Ref, "node": Ref }`.

The reader inspects the named execution and its immutable closure through the
runtime, then requires the exact node reference to be present in that closure
and to contain a Python implementation. It reads only the retained capture
named by that historical `Code` record. It never follows the current placement,
opens the current File, imports or compiles the captured code, invokes the
provider, or submits a command.

The `text` observation preserves the capture's containing digest, encoding and
saved selection, and adds the historical definition source. The `identity`
JSON value is exactly the closure identity tuple: `execution`, `closure`,
`node`, `definition`, and the complete `code` record (including `entrypoint`
and `artifact_sha256`). The capture digest identifies the containing retained
bytes; the `Code.sha256` identifies the selected executable text, so selected
captures are not confused with their container digest.

Requests, including their source list, are detached and bounded to 65,536
bytes, depth 16, and 16,384 values. A missing or foreign reference, non-Python
composition, malformed selection, or integrity mismatch returns an explicit
error and no partial value. Runtime's existing output limits bound the complete
result.

## Follow a captured input wire

Use `occurrence_wiring_definition(code)` from `plaina.occurrence_source` when
you know the operation placement but not the preparation node. This companion
`read` / `local_read` leaf takes a tagged JSON `request` and returns a tagged
JSON `value`. For example, given the saved execution Ref `run` and the operation
instance Ref `op`, set the request to:

```python
{"kind": "json", "value": {"execution": run, "node": op, "port": "in.manifest"}}
```

The payload contains `execution` and `closure` Refs, `owner` (the composition's
`node` Ref and `definition` DefinitionRef), `target` (its child's `child` key,
`node`, `definition` and `port`), and `bindings`. Each row has those same four
endpoint fields for the source, plus `read` (`current` or `result`), `order`
and `request` (`execution` and source `node` Refs). Rows follow increasing
binding order, not placement order or display names. The observation cites the
captured owner, target and upstream definitions as Sources.

Connect `value` to Select's `input`, set its JSON `path` to
`["bindings", 0, "request"]`, and wire Select's `value` to the source reader's
`request`. If the original connection was `prep-a.value` and a later edit
wired `prep-b.value`, the first execution still selects `prep-a` and its old
Python text. Use the wiring reader's `run` action to retain the observation;
read that execution's `value` via `execution_output` after reopening.

This is declared topology, not evidence that a producer ran or supplied a
value. A submitted override does not remove a wire. A valid input without a
direct binding returns `bindings: []`, including when a setting or exposed
input could supply it. Do not select index zero from an empty list. The reader
does not follow exposures, evaluate sources, or traverse further upstream.
Only a child value input in the named closure is valid. Missing, foreign or
later placements, action or output ports, inconsistent captured endpoints and
oversized data fail without partial rows. The same 65,536-byte, depth-16,
16,384-value limits apply to the complete input and the leaf's output map,
including its Sources. Runtime adds inherited and reader Sources separately.

## Find where a captured output was wired

Keep the `execution` Ref from the original `execution.submit` receipt and the
producer's child instance Ref, not its name or definition. Reopen the same
workspace. Place `occurrence_consumers_definition(code)` from
`plaina.occurrence_source` using a retained capture of that module. Set the
reader's `request` to the three exact fields below. `out.report` is a literal
port ID, not a path.

```python
{"kind": "json", "value": {"execution": run, "node": op, "port": "out.report"}}
```

You can also save the reader with that setting before closing. After reopening,
POST `{"port": {"node": reader, "port": "value"}, "frame": null}` to
`/api/evaluate`, substituting the reader instance Ref for `reader`. Evaluation
creates no execution. The `read` / `local_read` leaf inspects the named
execution and closure, not the current wiring or the latest report.

The JSON payload identifies `execution`, `closure`, `owner` and `source` (the
selected `child`, `node`, `definition` and `port`). Each `bindings` row gives
the destination `child` key, `node` Ref, captured `definition` DefinitionRef,
input `port`, `read` (`current` or `result`) and `order`. Rows follow the saved
graph's binding list. `order` is local to an input, so two destinations can
both have order zero. Only direct child-to-child value wires count. Action
routes, exposed ports and further downstream nodes are excluded. A declared
output with no direct wires returns `bindings: []`. This includes a repeat
body's `step` output: the repeat reads it to control the loop, not through a
wire to another child. The input reader still requires a composition owner.

These wires do not establish that a report exists, a provider completed, or a
destination ran or read the value. Evaluation neither loads nor runs those
nodes. Select a value output on a child in that closure; inputs, actions and
unknown ports return `missing_port`. Foreign or later placements return
`missing_reference`. The same request and observation limits as for input
wiring apply; `size_limit` returns no partial list and leaves the record intact.

## Catalog and provider boundaries

Catalog inspection describes an authored definition. This reader starts from a
saved execution and resolves the definition captured in that occurrence, so a
later adoption of the placed node cannot change the answer. Reading an external
provider implementation is a different operation: it would require a provider
owned source reference and authority. This reader only reads plainA's retained
Python capture and performs no external operation.
