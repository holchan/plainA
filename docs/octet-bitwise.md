# Pairwise octet operations

Use `plaina.octet_bitwise` to combine supplied protocol bytes in order. Choose
exactly `and`, `or` or `xor`; both operands remain ordinary wired octet inputs.
This is supplied-byte computation with no cryptographic-security claim.

```python
from plaina.octet_bitwise import combine_octets

left = [0, 15, 170, 255]
right = [255, 240, 85, 15]
assert combine_octets(left, right, "and") == [0, 0, 0, 15]
assert combine_octets(left, right, "or") == [255, 255, 255, 255]
assert combine_octets(left, right, "xor") == [255, 255, 255, 240]
assert combine_octets([], [], "xor") == []
```

Each operand must be a built-in list of built-in integer octets 0 through 255.
Booleans, subclasses, references, text, nested data and nonfinite numbers are
refused. Both complete operands are validated before length or operation
selection. Lengths must match: nothing pads, truncates, cycles a mask or infers
text encoding. Results are independent detached lists. Do not mutate supplied
containers during validation.

Malformed data raises payload-free `ApiError` code `invalid_command`, invalid
Unicode raises `invalid_utf8`, and resource excess raises `size_limit`. Unequal
lengths or an unsupported helper operation raise `invalid_selection`. An
unsupported factory operation raises `invalid_declaration`.

## Declare and connect

`bitwise_definition(code, operation)` returns a detached pure Python leaf with
`effects=[]`, empty object state and defaults, required one-cardinality `left`
and `right` value inputs, a one-cardinality null `run` action, and a `value`
output. All three value ports use exactly the existing [Hex](hex-nodes.md) and
[Base64](base64-nodes.md) octet-array schema:
`{"kind":"json","value":[0,15,170,255]}`. The operation fixes the retained
entrypoint `execute_and`, `execute_or` or `execute_xor`.

Capture the actual installed module with the public `file.reference` and
`source.capture` commands. Supply its capture reference, SHA-256 digest and
Runtime's installed `artifact_sha256` as Code, then publish the definition with
`definition.put` and place/wire it with `graph.edit`. Source or artifact mismatch
is refused. Factory construction performs no source read or execution and
registers nothing globally.

Each raw operand has an inclusive 16384-octet cap. Public serialization uses
`Limits(max_bytes=65536,max_depth=16,max_values=32768)` on the helper's complete
tagged `{left,right,operation}` request and tagged result, and on the retained
leaf's complete input Observation map and output Value map. Tags, keys, sources
and JSON escapes count. The explicit 32768-occurrence limit replaces the generic
leaf limit only here. Two maximum arrays cannot both fit the combined budgets;
even minimum-width octets can exhaust bytes before the value count. A successful
helper call does not promise the larger Observation envelope fits. Runtime's
admission, provenance and cumulative evaluation budgets remain unchanged.

The leaf ABI consumes
`{"left":{"value":VALUE,"sources":[]},"right":{"value":VALUE,"sources":[]}}`
and returns `{"value":VALUE}`. It validates every supplied source and operand;
JSON-shaped references are never dereferenced.

## Preview, retain and recover

The installed-wheel test executes this public composition:

```text
Text("000faaff") -> Hex Decode -> left  \
                                        XOR -> Hex Encode -> explicit scratch sink
Text("fff0550f") -> Hex Decode -> right /
```

Use `text_definition(text_code)`, `hex_definition(hex_code,"decode")`,
`bitwise_definition(bitwise_code,"xor")`, and `hex_definition(hex_code,"encode")`
with their captured installed sources. Set each Text instance's initial state
to `{"text": "..."}` and connect ordinary `value` outputs to the illustrated
ports. Preview with `runtime.evaluate({"node": encoder,"port":"value"})` yields
exactly `{"kind":"text","value":"fffffff0"}`. XOR's intermediate octets are
`[255,255,255,240]`. Construction, placement, wiring, producer edits and repeated
preview create no occurrences or connected-sink effects.

Explicitly retain XOR through this command, using the placed instance's current
definition revision:

```python
request = {"id": "retain-original", "op": "execution.submit", "args": {
    "target": {"node": xor_node, "port": "run"},
    "expected_definition": definition_revision, "inputs": {}, "parent": None}}
receipt = runtime.invoke(request)
execution = receipt["refs"]["execution"]
evidence = runtime.inspect(execution)["body"]
saved = runtime.read({"kind": "execution_output", "execution": execution, "port": "value"})
```

Check `evidence["status"]` and `error`. A successful run retains the exact two
input Observations, ordered consumed state/definition revisions, pinned code and
literal octet result. Pure producers and connected consumers gain no separate
occurrences. Original source captures remain readable after close/reopen; saved
outputs need no re-decoding or producer evaluation.

To exercise recovery, change the right Text to `"ff"` using `state.compare_set`
with its current `state_revision` and `value={"text":"ff"}`. Preview reports
`invalid_selection` without persistence. Submit a fresh command ID to retain
the admitted failure: `status="failed"`, `outputs=null`, exact consumed inputs,
and `execution_unsuccessful` on saved-output reads. Missing inputs or wrongly
tagged/invalid octets instead refuse admission and create no occurrence.

Correct the same Text to `"00000000"` through another revision-checked state
command and submit a fresh ID. The retained corrected octets are `[0,15,170,255]`.
The original success and failed occurrence remain unchanged across actual
workspace close/reopen. Replaying each exact command returns its original
receipt without reevaluating producers or repeating effects. Reading retained
outputs never activates the connected sink; explicitly running that sink does.

## Verify the candidate

Build and install only into a fresh task-owned scratch directory:

```powershell
$python = 'C:/wt/.venvs/f6b544f6baafc7423dd9/Scripts/python.exe'
& $python -B tests/test_octet_bitwise.py C:/tmp/plaina-octet-candidate
$env:PYTHONPATH = 'C:/tmp/plaina-octet-candidate/target'
$env:TEMP = 'C:/tmp/plaina-octet-candidate/temporary'
$env:TMP = $env:TEMP
& $python -B -m pytest tests/test_octet_bitwise.py -q -p no:cacheprovider
```

The build writes wheel/module hashes to `provenance.json`. Tests verify installed
bytes against the candidate, real FileStore source readback, artifact/digest
refusals, exact budgets, SQLite persistence, actual reopen and a file-writing
effect sentinel. Full installed-product qualification belongs to integration.
