# Exact numeric schema bounds

Node port and state schemas accept `minimum` and `maximum` as built-in Python
integers or finite built-in floats. Every built-in integer is finite, including
integers outside the native float range. Bounds and operands are compared without
conversion to float. Boolean bounds, numeric subclasses, strings, other types,
NaN and positive/negative infinity are unsupported schemas. Admission reports a
sanitized `ApiError` with code `unsupported_schema`.

`integer` and `number` retain their existing JSON Schema meanings: `number`
accepts integers and floats; `integer` also accepts integral floats such as `1.0`,
but refuses fractional floats. Booleans are separate values. Float bounds retain
their actual floating-point values; author an integer literal when exact integer
endpoints matter.

## Declare bounded state

This state declaration can be placed in an ordinary retained Python definition:

```python
N = 10**1000
scalar = {"type": "integer", "minimum": N, "maximum": N + 2}
state = {
    "schema": {
        "type": "object",
        "required": ["count"],
        "additionalProperties": False,
        "properties": {"count": scalar},
    },
    "initial": {"count": N},
}
value_type = {
    "type": "object",
    "required": ["kind", "value"],
    "additionalProperties": False,
    "properties": {"kind": {"const": "json"}, "value": scalar},
}
```

Both endpoints are inclusive: `N`, `N+1` and `N+2` satisfy this declaration;
`N-1` and `N+3` do not. Likewise, a `maximum` of `-N` accepts `-N` and `-N-1`
and refuses `-N+1`. The same bound rules apply inside properties, array items and
supported local references.

Retain executable UTF-8 source through `file.create` and `source.capture`, pin its
SHA-256 and the installed runtime artifact in the definition's Python code
declaration, and publish with `definition.put`. A leaf can read the state through
the public interface and return its consumed revision with its value:

```python
def execute(context, inputs):
    state = context.runtime.read({"kind": "state_current", "instance": context.instance})
    return {"value": {
        "value": {"kind": "json", "value": state["value"]["value"]["count"]},
        "sources": state["sources"],
    }}
```

Declare this output using `value_type`. Publication, placement and inspection do
not import or execute the leaf. An explicit `runtime.evaluate` of its current
output runs a pure leaf and returns the exact tagged integer, consumed state
revision and definition source. It creates no execution occurrence and does not
activate value-connected consumers. Preview is a current observation, not a saved
execution result.

## Correct and capture

Read the current state revision with `runtime.inspect(instance)` or
`runtime.read({"kind": "state_current", "instance": instance})`. Invoke
`state.compare_set` with that `expected_revision` and `value={"count": N+2}`.
An attempted `N+3` returns a rejected receipt with `error.code="invalid_state"`;
the definition, instance identity, state and revision remain unchanged. The
registered rejection retains its command reservation and receipt. Correct the
value to `N+1` using a fresh command ID and the still-current revision. A stale
revision instead reports `conflict`.

Malformed schema publication reports `unsupported_schema`. Correct the schema
and publish with a fresh command ID; prior definitions and placed state survive
the refusal. Reusing a rejected ID returns its original receipt; changing its
request under that ID produces `command_conflict`.

To retain a result, invoke `execution.submit` on the node's declared `run` action
with its expected definition revision. Read the returned execution reference using
`runtime.read({"kind": "execution_output", "execution": ref, "port": "value"})`.
A captured `N+2` result retains that integer, the consumed state revision, and the
captured definition/code identity even after state changes to `N+1`. Close and
reopen the workspace to read it again. Replaying the original accepted command
returns the original receipt without evaluating again or creating another
occurrence. A fresh ID deliberately requests another capture.

## Resource limits and verification

This admission correction does not change codec limits, schema vocabulary,
interface hashes, persistence formats or execution budgets. Values still pass
the strict UTF-8 JSON codec: the API retains its 1,048,576-byte and depth-64
limits, plus the interpreter's existing integer-to-decimal conversion limits.
`10**1000` encodes as exactly 1,001 ASCII bytes; accepting its bound does not waive
any surrounding declaration or retained-data limit.

The focused suite is `tests/test_schema_numeric_bounds.py`. Run it with an
isolated installed wheel on `PYTHONPATH`, together with `tests/test_definitions.py`,
`tests/test_runtime.py` and `tests/test_serialization.py`. It requires the real
installed artifact identity and exercises FileStore capture, canonical SQLite
records, current preview, revision-checked correction, saved execution evidence,
actual close/reopen and accepted-command replay.
