# Structural JSON set operations

Use `plaina.json_sets.intersect_values(left, right)` to keep members present in
both supplied collections, or `difference_values(left, right)` to keep members
present only on the left. Both return detached, distinct values in order of
their first occurrence on the left. They compare complete JSON values rather
than joining records by an identifier field.

For example, with these literal operands:

```json
{"left":[1,true,1,1.0,null,{"x":1}],"right":[true,null,{"x":1}]}
```

Intersection returns `[true,null,{"x":1}]`; difference returns `[1,1.0]`.
Booleans, integers and floating numbers are different types. Positive and
negative floating zero are different. Objects ignore key insertion order,
including nested objects, while arrays retain element order. Duplicate right
members do not change the result. JSON-shaped references remain literal data.
The public `distinct_values` operation supplies stable left uniqueness.

## Compose and retain a reconciliation

`set_definition(code, operation)` accepts exactly `"intersection"` or
`"difference"`. It returns a detached ordinary Python leaf declaration with
required single generic tagged JSON inputs `left` and `right`, a single null
`run` action and a single generic tagged JSON output `value`. State and defaults
are empty objects, execution is pure and `effects=[]`. The entrypoints are
`execute_intersection(context, inputs)` and `execute_difference(context, inputs)`;
Runtime supplies resolved Observations and owns retained execution evidence.

Publish the installed `json_sets.py` module bytes through FileStore and
`source.capture`, then pass the Code record (capture, source SHA-256 and installed
wheel artifact SHA-256) to `set_definition`. Publish the existing Text and
`node_library` modules the same way. Use `definition.put` and `graph.edit` to
place and wire this editable graph:

```text
Text left  -> Decode JSON -> left  \
                                  Intersection or Difference -> Encode JSON
Text right -> Decode JSON -> right /
```

Use the example's two arrays as the Text states. Construction, state editing,
wiring and preview create zero executions. Preview the Encode JSON output to
see the literal results above. Deliberately submit the set leaf's `run` action
with a fresh command ID to retain both exact decoded observations, their Text
state revisions, upstream definition revisions, the set definition/code pins
and its result. The connected Encode JSON consumer remains an ordinary pure
node; it does not create another occurrence during preview.

Change the left Text to `["fresh","fresh",true]` and submit a fresh command ID.
Intersection now returns `[true]`, while difference returns `["fresh"]`.
The original occurrence retains its original inputs and output after closing
and reopening the workspace. Replaying its exact accepted command returns the
original receipt without reevaluating code or reading source captures.

## Limits and recovery

Each operand must be a built-in list of at most 1024 members. Before comparison,
the complete combined request `{"left":left,"right":right}` is validated and
detached with public serialization limits of 65536 UTF-8 bytes, 16 container
levels and 16384 value occurrences. Keys and envelopes count toward those
budgets. The complete tagged result `{"kind":"json","value":result}` must fit
the same limits. Runtime's separate admission, retention and execution budgets
continue to apply.

Both complete operands are validated even when one side is empty or an invalid
later member could not qualify. Cycles, subclasses, nonfinite numbers,
unsupported values or object keys are refused with `invalid_command`; invalid
Unicode uses `invalid_utf8`; count, byte, nesting or numeric serialization
overflows use `size_limit`. Unsupported operation names use `invalid_selection`.
Transformation errors use the fixed payload-free message
`Structural JSON set operation rejected the request`. Invalid Code declarations
are checked by the public declaration validator.

A well-tagged non-array, such as a right input
`{"kind":"json","value":{"private":"not-array"}}`, is admitted but retains
a failed occurrence with no output. Supply a valid array and submit a fresh
command ID; the earlier failed evidence remains readable after reopening.
A wrong tag or missing required input is refused before admission and creates
no occurrence. Malformed source text is rejected by Decode JSON before the set
leaf runs. Correct the responsible Text/input and use a fresh command ID.

## Focused verification

Build a wheel from an owned scratch copy of the candidate and install it only
into an isolated target. Set `PYTHONPATH` to that target and run from the checkout
with the configured dependency interpreter:

```text
python -m pytest tests/test_json_sets.py -q
```

The tests require an actual installed wheel receipt and compare its SHA-256,
archive modules and installed modules with the candidate source. They exercise
both retained graphs, exact original observations, editing, replay without
evaluation, reopen, semantic failure recovery and pre-admission refusals in real
temporary workspaces. Source-only execution does not satisfy this check.
