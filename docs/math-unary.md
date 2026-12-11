# Unary numeric operations

`plaina.math_unary` provides four stateless numeric leaves: `absolute(value)`,
`negate(value)`, `floor_number(value)` and `ceil_number(value)`.
All accept only built-in finite `int` and `float` values;
booleans and numeric subclasses are rejected. Integer operations keep Python
integer precision. Absolute value returns positive floating zero, and negation
reverses the sign of floating zero.

Floor rounds toward negative infinity; ceiling rounds toward positive infinity.
Both return a built-in `int`, including for integral floats and either floating
zero sign. They use standard-library `math.floor` and `math.ceil` without first
converting integers to floats, so `9007199254740993` remains exact.

| Input | Floor | Ceiling |
| --- | --- | --- |
| `3.5` | `3` | `4` |
| `-3.5` | `-4` | `-3` |
| `2.0` | `2` | `2` |
| `0.0` or `-0.0` | `0` | `0` |

There is no tolerance, decimal-place option, truncation toward zero, coercion or
fallback for nonfinite inputs.

Use the leaves through ordinary node composition. Retain the module source and
artifact identity in a `Code` record, then declare the operation:

```python
from plaina.math_unary import unary_definition

definition = unary_definition(code, "absolute")
# Use "floor" or "ceil" to select execute_floor or execute_ceil instead.
```

Each definition has one tagged JSON number input named `input` and one tagged
JSON number output named `value`. Its `run` action accepts one null value. The
definition has empty state, declares pure behavior and no effects, and uses the
normal retained Python leaf ABI. Connect Text to Decode JSON, then to Absolute
or Negate, and connect its output to Encode JSON or another numeric consumer.
This uses the existing Runtime and `plaina.node_library` leaves; no unary-specific
executor is needed. The standard Decode JSON and Encode JSON declarations accept
general JSON, while graph connections require matching schemas. Narrow the
decoder's output and encoder's input schemas to the unary port's numeric tagged
JSON schema when composing this typed path; the runtime still checks each value
against the declared number schema.

Absolute and Negate validate the complete input observation, including source
evidence, and their complete result with the public JSON serialization limits:
1 MiB, 64 levels of container nesting, and 100,000 value occurrences. Floor and
Ceiling use public `Limits(max_bytes=65536, max_depth=16, max_values=16384)`
for the complete request and tagged result, including in the direct helpers.
Limits are inclusive; Python's integer-to-decimal conversion guard also applies.
Runtime budgets are unchanged. Invalid shapes,
non-numeric or non-finite operands, and values beyond those limits raise
payload-free `ApiError`s: `invalid_command` for wrong/nonfinite inputs and
`size_limit` for codec or number-conversion excess. Unsupported operation names
raise `invalid_declaration`. Runtime publishes no partial output when a leaf fails.

For a fully typed arithmetic path, retain the installed `plaina.math_nodes` and
`plaina.math_unary` source bytes through FileStore, capture each source with
`source.capture`, and include its SHA256 and the non-null installed Runtime
artifact identity in its `Code` record. Publish ordinary definitions with
`definition.put`, then place and wire them with `graph.edit`:

```text
Numeric producer (state: 7) -> Divide(left, right=2) -> Floor -> Multiply(right=10)
                                                   -> Ceiling -> Multiply(right=10)
```

The producer declares the existing tagged number output schema and reads its own
revisioned numeric state. Divide, Multiply and GreaterEqual use their unchanged
`math_definition` declarations; no consumer schema changes or value adapters are
needed. Divide previews numeric `3.5`, Floor previews integer `3`, and Ceiling
previews integer `4`. Their Multiply outputs are integers `30` and `40`; comparing
each with GreaterEqual's `right=35` gives `False` and `True`. Revise the numerator
to `-7` using `state.compare_set` with the actual expected state revision: fresh
previews give `-4`/`-3` and `-40`/`-30` respectively.

Editing, connecting, and evaluating a pure value do not create executions or
send work to a connected effectful consumer. An explicit run on a leaf's `run`
action captures its resolved input and output for later reading or replay. A
later source-state revision affects new work while saved output retains the
original result and provenance. See [arithmetic and comparisons](math-nodes.md)
for binary numeric operations and composed calculations.

Submit each deliberate run with a fresh `execution.submit` command ID and the
current expected definition revision. Read its saved `value` with
`read({"kind": "execution_output", "execution": execution_ref, "port": "value"})`.
The succeeded execution retains the exact integer output, captured code identity
and ordered consumed Observations with their state and definition revisions.
Connected consumers stay inactive until separately run. Close and reopen the
workspace to read the same original output and evidence; reading saved output or
replaying the original accepted command does not evaluate the producer again.
Reusing that command ID with changed inputs returns `command_conflict`.

A malformed typed producer or wrong/missing tagged input is refused before an
occurrence exists. A schema-valid input with excessive captured source evidence
can be accepted by Runtime and then fail the leaf's smaller request budget: that
execution retains its failure and null outputs. Correct the producer through
revision-checked `state.compare_set`, then submit a fresh command ID. The old
failure and all earlier saved results remain readable after reopen.

Run the unary and adjacent regression checks with:

```powershell
python -B -m pytest tests/test_math_rounding.py tests/test_math_unary.py tests/test_math_nodes.py tests/test_definitions.py tests/test_serialization.py -q -p no:cacheprovider
```

Run against an isolated installed candidate wheel on `PYTHONPATH`, as described
in [development](development.md); do not install into a shared dependency cache.
