# Exact integer quotient and remainder

Use `plaina.integer_divmod.divide_integers(dividend, divisor)` to decompose
integer counts and offsets without converting to floating point. Both operands
must be built-in Python `int` values; booleans, subclasses, integral floats and
numeric strings are rejected. The divisor must be nonzero. Python floor division
semantics determine the signs: the remainder is zero or has the divisor's sign,
and `dividend = quotient * divisor + remainder`.

| Dividend | Divisor | Complete result |
| --- | --- | --- |
| 17 | 5 | `{"quotient":3,"remainder":2}` |
| -17 | 5 | `{"quotient":-4,"remainder":3}` |
| 17 | -5 | `{"quotient":-4,"remainder":-3}` |
| -17 | -5 | `{"quotient":3,"remainder":-2}` |
| 9007199254740993 | 2 | `{"quotient":4503599627370496,"remainder":1}` |
| 0 | 5 | `{"quotient":0,"remainder":0}` |

There is no coercion, rounding, truncation toward zero or zero-divisor fallback.
Malformed operands raise `ApiError` with `invalid_command`; a zero divisor raises
`invalid_selection`. Resource or decimal integer conversion excess raises
`size_limit`. These failures contain fixed messages without operand payloads.

## Ordinary node composition

`divmod_definition(code)` returns a detached pure definition with `effects=[]`,
empty object state, no defaults, one `run` action (one/null schema), required
single value inputs `dividend` and `divisor`, and a single `value` output. All
value ports use the existing generic tagged JSON schema. Payload integer checks
occur at consumption; unchanged Decode JSON, Select and Encode JSON declarations
connect without schema narrowing.

For example, place editable Text containing
`{"count":9007199254740993,"batch":2}`, connect it to Decode JSON, and connect
the decoded object to two Select nodes with paths `["count"]` and `["batch"]`.
Wire their outputs to Divmod's `dividend` and `divisor`. Its complete value is
`{"kind":"json","value":{"quotient":4503599627370496,"remainder":1}}`.
A further Select with path `["quotient"]` feeds unchanged Encode JSON, producing
Text `4503599627370496`. An ordinary state-bearing JSON producer can supply
negative operands through the same Select nodes.

The retained entrypoint `execute_divmod(context, inputs)` consumes two standard
Observations, for example:

```python
inputs = {
    "dividend": {"value": {"kind": "json", "value": 17}, "sources": []},
    "divisor": {"value": {"kind": "json", "value": 5}, "sources": []},
}
# Output port map:
# {"value": {"kind": "json", "value": {"quotient": 3, "remainder": 2}}}
```

This module emits JSON, so its output can also feed the ordinary Encode JSON →
Encode Text sequence when octets are needed; it introduces no new envelope.

## Limits, source identity and saved evidence

The combined object `{"dividend": dividend, "divisor": divisor}` and the complete
tagged result each pass through public serialization encode/decode with
`Limits(max_bytes=65536, max_depth=16, max_values=16384)`. The budgets are inclusive,
and include object keys and envelope overhead. Detached results do not alias
caller data. Full input Observations retain the ordinary public codec bounds;
Runtime bounds and Python's configured decimal integer conversion guard remain
unchanged. An integer beyond floating range can succeed; an integer beyond the
configured decimal conversion budget cannot.

Publish the installed module source with FileStore/public `file.create` and
`source.capture`, then supply its capture reference, source SHA256 and the host's
non-null installed artifact SHA256 as the Code record. The declaration selects
`execute_divmod`; construction performs no source reads, registration or execution.
Runtime verifies source/artifact identity at publication and retains code in the
accepted execution closure.

Placement, wiring, upstream edits and successful or refused value previews create
no occurrences and activate no connected consumers. Deliberately submit Divmod's
`run` with a fresh command ID and the expected definition revision to retain one
occurrence, the complete result and ordered consumed Observations. Those record
the actual producer state and definition revisions; retained Code identifies the
source capture and installed artifact.

Missing or wrong tagged inputs can be refused before admission. A well-formed
tagged zero divisor is admissible: its receipt is locally accepted, but the leaf
records `failed`, `invalid_selection` and null outputs. Inspect the execution
status instead of treating its receipt as a successful transformation. Correct
the same producer explicitly using revision-checked `state.compare_set`, then
submit a fresh command ID. The corrected result and the original failed evidence
both survive workspace close/reopen. Changing selector-path producers similarly
affects only subsequent reads and deliberate runs.

Read saved output with `runtime.read({"kind":"execution_output",
"execution": execution_ref,"port":"value"})`. Reading or replaying the original
accepted command returns retained evidence without reevaluating upstream values,
creating another occurrence or touching attached sinks. Reusing that ID with a
different command returns `command_conflict`.

## Focused verification

`tests/test_integer_divmod.py --install-candidate <new-task-scratch-directory>`
builds a wheel from copied candidate sources and installs only into that scratch
directory's `target`. Use the configured Python interpreter, put the printed
target on `PYTHONPATH`, then run:

```text
python -B -m pytest tests/test_integer_divmod.py tests/test_math_nodes.py tests/test_node_library.py tests/test_serialization.py tests/test_definitions.py -q -p no:cacheprovider
```

The tests compare installed source bytes against the candidate, verify the wheel
receipt/digest and non-null Runtime artifact, publish real captures, and inspect
SQLite directly. Decimal byte-boundary tests temporarily configure a larger host
conversion budget solely to reach the 64 KiB boundary and restore it afterward;
separate tests assert refusal under the unchanged default guard.
