# Strict hexadecimal nodes

Use `plaina.hex_nodes` to compose protocol octets and hexadecimal Text. Preview
calculates a current value. Deliberately submitting `run` retains that result
and the observations consumed; connecting, editing and previewing submit nothing.

```python
from plaina.hex_nodes import encode_hex, decode_hex

assert encode_hex([]) == ""
assert decode_hex("") == []
assert encode_hex([0, 15, 16, 255]) == "000f10ff"
assert decode_hex("000F10fF") == [0, 15, 16, 255]
assert decode_hex("616263") == [97, 98, 99]
assert decode_hex("00ff10") == [0, 255, 16]
```

`encode_hex(octets)` requires a built-in list containing built-in integer octets
0 through 255, excluding booleans and subclasses. It emits exactly two lowercase
ASCII characters per octet, in order. `decode_hex(text)` requires a built-in
strict-Unicode string of even length containing only ASCII `0..9`, `a..f` or
`A..F`. Empty inputs succeed. Whitespace, `0x` prefixes, separators, odd lengths,
non-ASCII lookalikes, trailing data and invalid later members are refused. Neither
operation coerces inputs, trims text, decodes characters, parses JSON or accepts
a partial prefix. Conversion uses `bytes.hex` / `bytes.fromhex` after complete
preflight. Callers must not mutate inputs during validation; results are detached.

Malformed data raises a payload-free `ApiError` with code `invalid_command`;
invalid Unicode raises `invalid_utf8`. Count, codec and resource excess raises
`size_limit`. Unsupported factory operations raise `invalid_declaration`.

## Envelopes and limits

`hex_definition(code, operation)` accepts exactly `"encode"` and `"decode"`.
It detaches the caller's Code record and selects `execute_encode` or
`execute_decode`. It performs no source reads, registration or evaluation.
Retain the actual installed `plaina.hex_nodes` Python source using FileStore
through `file.reference` and `source.capture`; supply that capture, its SHA-256
and Runtime's non-null installed `artifact_sha256` in Code. Publish the returned
body with `definition.put`. Runtime verifies source and artifact pins.

Each definition is an ordinary pure leaf with `effects=[]`, empty object state,
no defaults, one required `input` value port, one `run` action (cardinality one,
null schema), and one `value` output. The port types match the existing
[UTF-8 node-library nodes](node-library.md) structurally:

| Direction | Input Value | Output Value |
| --- | --- | --- |
| Encode | `{"kind":"json","value":[0,15,16,255]}` | `{"kind":"text","value":"000f10ff"}` |
| Decode | `{"kind":"text","value":"000F10fF"}` | `{"kind":"json","value":[0,15,16,255]}` |

The octet payload is an integer array with members bounded by 0 and 255. The
opposite port uses the existing Text schema. The leaf consumes
`{"input":{"value":VALUE,"sources":[SOURCE,...]}}` and returns
`{"value":VALUE}`. It validates envelopes and payloads at consumption without
widening the schemas or introducing another Value kind.

The public JSON codec uses
`Limits(max_bytes=65536, max_depth=16, max_values=32768)` to validate and detach
raw helper inputs, helper tagged results, complete leaf requests (including
inherited sources), and complete leaf output maps. JSON punctuation counts.
Raw octets are independently capped at 16384, and raw Text at 65536 UTF-8 bytes.
Possible count and hex expansion are checked before conversion. These budgets
are inclusive and do not change Runtime's admission, cumulative evaluation or
retained-output bounds.

For example, `[0] * 16384` succeeds in both helpers. The raw encode request
`[255] * 16383 + [10]` occupies exactly 65536 compact JSON bytes; changing its
last octet to 100 occupies 65537 and is refused. Decode's tagged result
`{"kind":"json","value":[255,...,255,10]}` with 16377 leading 255s is exactly
65536 bytes; changing 10 to 100 exceeds the result budget. Leaf output-map
overhead is additional: 16374 leading 255s followed by `[10,0]` fit exactly,
while `[100,0]` exceed it. A raw helper success does not promise the larger
complete leaf request or output will fit. Valid hex cannot reach the raw Text
limit successfully because 32768 characters already represent 16384 octets.

## Compose, retain and reopen

Connect ordinary value ports:

```text
Text("abc") -> node_library.encode_text -> Hex Encode -> Hex Decode
            -> node_library.decode_text -> explicit scratch sink
```

The complete intermediate values are `[97,98,99]`, `"616263"`, `[97,98,99]`,
and `"abc"`. The sink stays inactive until separately submitted. Hex Decode
also accepts `"00ff10"` as `[0,255,16]`; the existing UTF-8 decoder independently
refuses those octets with `invalid_utf8`. Hex establishes no text encoding or
content authenticity and reads no File itself.

Preview either codec through
`runtime.evaluate({"node": encoder, "port": "value"})`. To retain Encode, submit
the following command using the placed instance and its current definition
revision (use the decoder instance to retain Decode):

```python
request = {
    "id": "retain-hex-1", "op": "execution.submit",
    "args": {
        "target": {"node": encoder, "port": "run"},
        "expected_definition": definition_revision,
        "inputs": {}, "parent": None,
    },
}
receipt = runtime.invoke(request)
execution = receipt["refs"]["execution"]
evidence = runtime.inspect(execution)["body"]
saved = runtime.read({"kind": "execution_output", "execution": execution, "port": "value"})
```

Check `evidence["status"]` and `error`: an accepted receipt alone does not prove
transformation success. Only the selected codec occurrence is retained; pure
upstream resolution does not submit producer or consumer occurrences. Evidence
preserves the consumed ordered Observations, actual state/definition revisions
and captured code identity. JSON octet inputs create no Capture. Runtime's
existing admission retains Text inputs as captures, with digests identifying
that original hex Text. Derived octets never receive a fabricated Source digest.

Change the Text producer through `state.compare_set`, providing its actual
current `state_revision` and `{"text":"xyz"}`. Fresh preview gives `"78797a"`
or `[120,121,122]`; submit a fresh command ID to retain it deliberately. The
original result and evidence remain unchanged across actual workspace close and
reopen. Reading saved outputs and replaying the original accepted command return
retained evidence without upstream/codec evaluation, new occurrences or sink
effects. Changing a command under an already accepted ID gives `command_conflict`.

Missing inputs and wrong tagged Values fail before admission. The octet schema
also rejects invalid later members at that boundary; do not bypass it to create
failed occurrences. An admissible Text such as `"616263gg"`, excessive count,
combined request or expanded output can reach the leaf and fail. Preview returns
the error without persistence. Explicit submission retains a failed occurrence
with `outputs=null` and the consumed inputs; reading its output returns
`execution_unsuccessful`. Correct the same producer with revision-checked
`state.compare_set`, preview and submit a fresh ID. The failed evidence survives
correction and reopen; replaying its ID does not retry the transformation.

## Candidate verification

From the checkout, build the exact candidate only into a new task-owned temporary
wheel/target directory, then test the isolated installed package:

```powershell
$python = 'C:/wt/.venvs/f6b544f6baafc7423dd9/Scripts/python.exe'
& $python -B tests/test_hex_nodes.py C:/tmp/plaina-hex-candidate
$env:PYTHONPATH = 'C:/tmp/plaina-hex-candidate/target'
$env:TEMP = 'C:/tmp/plaina-hex-candidate/temporary'
$env:TMP = $env:TEMP
& $python -B -m pytest tests/test_hex_nodes.py tests/test_node_library.py tests/test_serialization.py tests/test_definitions.py -q -p no:cacheprovider
```

Use a fresh scratch path per build. The build entrypoint writes `provenance.json`
with wheel and module hashes. Tests compare installed module bytes with candidate
source and require Runtime's installed artifact identity. Real FileStore source
publication and complete SQLite table snapshots verify retained workflows.
