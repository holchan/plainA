# Unary numeric operations

`plaina.math_unary` provides two stateless numeric leaves: `absolute(value)` and
`negate(value)`. Both accept only built-in finite `int` and `float` values;
booleans and numeric subclasses are rejected. Integer operations keep Python
integer precision. Absolute value returns positive floating zero, and negation
reverses the sign of floating zero.

Use the leaves through ordinary node composition. Retain the module source and
artifact identity in a `Code` record, then declare the operation:

```python
from plaina.math_unary import unary_definition

definition = unary_definition(code, "absolute")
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

The leaf validates the complete input observation, including source evidence,
and its complete result with the public JSON serialization limits: 1 MiB,
64 levels of container nesting, and 100,000 value occurrences. Invalid shapes,
non-numeric or non-finite operands, and values beyond those limits raise
payload-free `ApiError`s. Runtime publishes no partial output when a leaf fails.

Editing, connecting, and evaluating a pure value do not create executions or
send work to a connected effectful consumer. An explicit run on a leaf's `run`
action captures its resolved input and output for later reading or replay. A
later source-state revision affects new work while saved output retains the
original result and provenance. See [arithmetic and comparisons](math-nodes.md)
for binary numeric operations and composed calculations.

Run the unary and adjacent regression checks with:

```powershell
python -m pytest tests/test_math_unary.py tests/test_math_nodes.py tests/test_definitions.py tests/test_serialization.py -q
```
