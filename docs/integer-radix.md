# Exact integer radix nodes

Use `plaina.integer_radix` to prepare canonical protocol or report integers in
an explicitly supplied base from 2 through 36. Integer arithmetic preserves
values above `2**53` without converting through float.

```python
from plaina.integer_radix import encode_integer, decode_integer

assert encode_integer(255, 16) == "ff"
assert decode_integer("-101", 2) == -5
assert encode_integer(0, 36) == "0"
assert decode_integer("z", 36) == 35
assert encode_integer(9007199254740993, 16) == "20000000000001"
assert decode_integer("20000000000001", 16) == 9007199254740993
```

Both helpers require a built-in integer base. Encode requires a built-in integer
value; Decode requires built-in Text. Booleans, subclasses, coercible objects,
nonfinite numbers and other payload families are refused. Integer values and
results have at most 256 magnitude bits: `-(2**256-1)` through `2**256-1`.
Text has at most 257 ASCII characters, including a possible minus sign.

Digits are lowercase `0-9a-z`. Only nonzero negative values have a leading minus;
there is no positive sign, prefix, padding or implicit base inference. Decode
accepts only complete canonical text. Empty input, whitespace, `+1`, `FF`, `00`,
`-0`, `0x10`, separators, non-ASCII lookalikes and out-of-base digits fail.
Text length is checked before integer conversion, and the complete text is
checked before conversion starts. No trimming, partial result or truncation is
performed. In base 36, letters such as `e` are ordinary digits.

Malformed data raises payload-free `ApiError(code="invalid_command")`; invalid
Unicode uses `invalid_utf8`; resource or integer magnitude excess uses
`size_limit`. Unsupported factory operations and malformed Code records use
`invalid_declaration`. Conversion errors have the fixed message
`Integer radix conversion rejected`.

## Ordinary retained leaves

`radix_definition(code, operation)` accepts `"encode"` or `"decode"`, detaches
the supplied Code and declaration, and selects `execute_encode` or
`execute_decode`. Construction reads no source and performs no execution.
Capture the actual installed `plaina.integer_radix` module through FileStore's
public `file.reference` and `source.capture` commands. Supply its capture Ref,
source SHA-256, Runtime's non-null installed `artifact_sha256` and an entrypoint
in the ordinary Code record. Publish the returned body with `definition.put`.
Runtime independently verifies source and installed artifact identity.

Each definition has pure behavior, `effects=[]`, empty object state, no defaults,
required cardinality-one `input` and `base` value inputs, a cardinality-one null
`run` action and one `value` output. Numeric ports use exactly the existing math
numeric schema, and Text ports use exactly the existing Text schema. Integer-only
and radix restrictions are checked by the leaf; they do not narrow schemas and
prevent composition with existing numeric nodes.

| Operation | `input` | `base` | `value` output |
| --- | --- | --- | --- |
| Encode | `{"kind":"json","value":255}` | `{"kind":"json","value":16}` | `{"kind":"text","value":"ff"}` |
| Decode | `{"kind":"text","value":"-101"}` | `{"kind":"json","value":2}` | `{"kind":"json","value":-5}` |

The Runtime ABI consumes both observations together:

```json
{
  "input": {"value": {"kind":"json","value":255}, "sources": []},
  "base": {"value": {"kind":"json","value":16}, "sources": []}
}
```

The Encode result is `{"value":{"kind":"text","value":"ff"}}`. Runtime
owns consumed sources and retained output observations; the codec invents no
Source or digest for derived integers or Text.

## Validation and budgets

The public serialization codec validates and detaches the complete combined
tagged request before transformation, including inherited sources, unexpected
fields and later members. Its limits are
`Limits(max_bytes=65536, max_depth=16, max_values=16384)`. Both direct helpers
validate a combined tagged payload/base request and the complete tagged result;
entrypoints validate the complete observation map and complete output map.
JSON punctuation and envelopes count toward these inclusive budgets. The output
is checked under the same limits. Cycles, non-built-in JSON families, nonfinite
numbers and invalid Unicode anywhere in the request are refused. Caller-owned
data must not be mutated during validation.

Valid provenance can exhaust the combined budget even when the integer and base
are small. A helper success does not guarantee a larger leaf observation request
will fit. Runtime admission, cumulative evaluation, persistence and output limits
are unchanged. The 256-bit numeric and 257-character Text bounds apply in addition
to serialization budgets.

## Compose, inspect and retain

These are ordinary editable compositions:

```text
State-bearing exact integer producer -> Encode Radix -> Text Join -> effect sink
Text producer                       -> Decode Radix -> Math Add  -> effect sink
```

Connect the integer producer's numeric `value` to Encode's `input`, supply
`{"kind":"json","value":16}` to `base`, and connect Encode's Text `value` to
the existing Join node's `parts` input. With `9007199254740993`, the result is
`"20000000000001"`. Supply that same Text to Decode and connect its numeric
`value` to Math Add's `left`; supplying 2 on `right` gives `9007199254740995`.

Inspect a current result with
`runtime.evaluate({"node": encoder, "port": "value"})`. Publication, wiring,
editing and preview create no execution occurrences and do not run an attached
effect sink. Explicitly retain a selected leaf using a fresh command ID:

```python
args = {
    "target": {"node": encoder, "port": "run"},
    "expected_definition": definition_revision,
    "inputs": {}, "parent": None,
}
receipt = runtime.invoke({"id": "retain-integer-1", "op": "execution.submit", "args": args})
execution = receipt["refs"]["execution"]
evidence = runtime.inspect(execution)["body"]
saved = runtime.read({"kind": "execution_output", "execution": execution, "port": "value"})
```

Inspect `status` and `error`: admission alone does not establish successful
conversion. A deliberate run retains the exact consumed observations, state and
definition revisions, captured code and output. Text input captures identify the
original consumed Text. Pure upstream resolution creates no producer occurrence,
and consumers require their own explicit submission for retained execution.

Edit upstream state with `state.compare_set`, supplying its current
`state_revision`, then submit a fresh command ID to retain the revised result.
The original output and evidence survive actual workspace close/reopen. Replaying
an identical command and reading saved outputs do not reevaluate nodes or run
consumers. Changing arguments under an accepted command ID gives
`command_conflict`.

Missing inputs or wrong Value tags fail before admission. Well-typed but invalid
payloads, such as Text `"20000000000001g"` in base 16 or a floating numeric base,
can be admitted and fail at the leaf. A failed occurrence retains its consumed
inputs, failed status and `outputs=null`; reading its output gives
`execution_unsuccessful`. Correct the producer and submit a fresh ID. Correction
and reopen preserve the original failure; replaying its command never retries it.

## Candidate verification

Build and install into a fresh task-owned scratch target, leaving the shared
dependency environment unchanged. From the checkout on Windows:

```powershell
$python = 'C:/wt/.venvs/f6b544f6baafc7423dd9/Scripts/python.exe'
& $python -B tests/test_integer_radix.py C:/tmp/plaina-integer-radix-candidate
$env:PYTHONPATH = 'C:/tmp/plaina-integer-radix-candidate/target'
$env:TEMP = 'C:/tmp/plaina-integer-radix-candidate/temporary'
$env:TMP = $env:TEMP
& $python -B -m pytest tests/test_integer_radix.py -q -p no:cacheprovider
```

Use a new scratch directory per candidate build. The build script writes
`provenance.json` with wheel/module SHA-256. Tests compare installed source bytes
with the candidate, require installed artifact identity, exercise real FileStore
captures and public Runtime commands, and inspect persisted database rows across
close/reopen. The focused suite includes literal base-2/10/16/36 vectors, boundary
and refusal cases, exact large integers and retained failure correction.
