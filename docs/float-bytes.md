# Finite IEEE-754 fields

Use `plaina.float_bytes` to prepare or inspect one supplied binary measurement
field. Width and byte order are always explicit. No operation reads a File,
interprets text, submits work or activates a downstream consumer.

```python
from plaina.float_bytes import encode_float, decode_float

assert encode_float(1.5, width=32, byte_order="big") == [63, 192, 0, 0]
assert encode_float(1.5, width=32, byte_order="little") == [0, 0, 192, 63]
assert encode_float(-2.5, width=64, byte_order="big") == [192, 4, 0, 0, 0, 0, 0, 0]
assert decode_float([63, 192, 0, 0], width=32, byte_order="big") == 1.5
assert encode_float(-0.0, width=32, byte_order="big") == [128, 0, 0, 0]
assert encode_float(1.0000000596046448, width=32, byte_order="big") == [63, 128, 0, 0]
```

`encode_float(value, *, width, byte_order)` requires a built-in finite float;
integers, booleans, numeric subclasses and coercible values are refused.
`decode_float(octets, *, width, byte_order)` requires a built-in list of exactly
four or eight built-in integer octets in `0..255`, and returns a built-in float.
It checks every member and refuses short fields, trailing bytes and subclasses.
Width is a built-in integer `32` or `64`; byte order is exactly the built-in
string `"big"` or `"little"`. There is no native-order default or alignment.

Conversion uses standard-library `struct` formats `>f`, `<f`, `>d` and `<d`.
Binary32 uses nearest-even rounding. Normal/subnormal values and signed zero
are supported; underflow can round to signed zero. Binary32 overflow and decoded
NaN/infinity are refused with `invalid_result`, without saturation or null success.
Callers must not mutate inputs during validation. Results and requests are detached.

All codec errors are payload-free `ApiError` records with message
`Float conversion rejected` and empty refs/evidence. Invalid width/order uses
`invalid_selection`; wrong operand families, malformed observations and nonfinite
encode operands use `invalid_command`. Unsupported factory operations or malformed
Code records use `invalid_declaration`. Resource excess uses `size_limit`.

## Ordinary retained nodes

`float_definition(code, operation)` accepts `"encode"` or `"decode"` and selects
`execute_encode` or `execute_decode`. It validates the entire original Code record
before replacing the entrypoint, and performs no I/O. Capture the actual installed
module source with FileStore through public `file.reference` and `source.capture`
commands. Supply that capture, its SHA-256, and Runtime's non-null installed
`artifact_sha256` in Code; publish with `definition.put`. Runtime verifies the
source/artifact pins.

Both definitions have empty state/defaults, pure behavior, `effects=[]`, required
single value inputs `input`, `width`, `byte_order`, one null-schema `run` action,
and one `value` output. Values are ordinary `{"kind":"json","value":...}`
records. Encode's numeric input and Decode's numeric output exactly match
[math nodes](math-nodes.md); the octet schemas exactly match
[Hex nodes](hex-nodes.md). Width/order use generic JSON schemas so their selector
values are validated when consumed, rather than hidden in factory configuration.

The retained ABI consumes a map of Observations, for example:

```json
{"input":{"value":{"kind":"json","value":1.5},"sources":[]},"width":{"value":{"kind":"json","value":32},"sources":[]},"byte_order":{"value":{"kind":"json","value":"big"},"sources":[]}}
```

It returns `{"value":{"kind":"json","value":[63,192,0,0]}}`.
It validates original envelopes and all source metadata before transformation,
including data that will be discarded. Opaque source references stay data; the
codec does not resolve them or fabricate captures for derived bytes.

Helpers validate combined tagged `input`/`width`/`byte_order` requests and tagged
results. Leaves validate complete original requests, tagged results and output
maps using `Limits(max_bytes=65536,max_depth=16,max_values=16384)`. These inclusive
public JSON limits count punctuation, metadata and wrapper overhead. The complete
request can fail even when a raw field fits. Runtime budgets remain unchanged.

## Compose, correct and reopen

Connect an editable Text containing `3fc00000` to existing Hex Decode, then Float
Decode (`width=32`, `byte_order="big"`), then existing `greater_than` with
`right=1.0`. Preview gives octets `[63,192,0,0]`, float `1.5` and comparison
`true`. In the other direction, an editable numeric producer containing `1.5`
feeds Float Encode and existing Hex Encode, yielding `3fc00000`.

Construction, wiring, editing and `runtime.evaluate({"node": target,
"port":"value"})` create no occurrences. Deliberately invoke `execution.submit`
with `target={"node":target,"port":"run"}`, its current `expected_definition`,
`inputs={}`, `parent=null` and a fresh command ID to retain one selected codec
occurrence. Inspect the execution's `status` and `error`; admission alone is not
transformation success. Read it through `execution_output`. Runtime preserves
complete consumed observations and original state, definition and code revisions.
Downstream consumers and effects are not submitted.

Correct the producer with revision-checked `state.compare_set`; fresh preview
uses the correction. A fresh command ID retains the new result. Original output
and failed evidence survive correction and workspace close/reopen. Replaying the
original command returns its receipt without reevaluation or another occurrence.

Missing inputs and wrong tagged operands fail admission. Admissible short octet
lists, unsupported JSON selectors, binary32 overflow and nonfinite wire fields
can fail after admission. Such executions retain inputs and `outputs=null`;
reading them gives `execution_unsuccessful`. Correct inputs and submit a fresh ID;
replaying the failed command is not a retry.

## Candidate verification

From the checkout, use a fresh scratch path to build/install a copied candidate
wheel outside the shared dependency environment:

```powershell
$python = 'C:/wt/.venvs/f6b544f6baafc7423dd9/Scripts/python.exe'
& $python -B tests/test_float_bytes.py C:/tmp/plaina-float-candidate
$env:PYTHONPATH = 'C:/tmp/plaina-float-candidate/target'
$env:TEMP = 'C:/tmp/plaina-float-candidate/temporary'
$env:TMP = $env:TEMP
& $python -m pytest tests/test_float_bytes.py tests/test_hex_nodes.py -q -p no:cacheprovider
```

The builder writes `provenance.json` with wheel/module hashes. Tests compare
installed bytes with checkout bytes, publish actual installed modules through
FileStore, exercise public Runtime commands, inspect persisted SQLite rows and
reopen the workspace. No source checkout is placed on `PYTHONPATH`.
