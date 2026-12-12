# Canonical base32 transport nodes

Use `plaina.base32_nodes` to convert integer octet arrays to RFC 4648 uppercase
padded base32 text and back. These are ordinary pure nodes using the existing
tagged JSON octet and Text ports. Preview reads current values; an explicit
`run` retains an occurrence. Placement, publication, wiring and edits submit no
work and do not activate connected consumers.

```python
from plaina.base32_nodes import encode_base32, decode_base32

assert encode_base32([]) == ""
assert decode_base32("") == []
assert encode_base32([102]) == "MY======"
assert decode_base32("MZXW6===") == [102, 111, 111]
assert encode_base32([0, 255]) == "AD7Q===="
```

## Exact payload contract

`encode_base32(octets)` accepts a built-in list containing only built-in integers
0 through 255. Every member is checked before conversion. Booleans, subclasses,
bytes, tuples, iterators, nested containers and coercion are refused. The input
is unchanged and results are detached.

`decode_base32(text)` accepts a built-in string using only uppercase `A-Z2-7`,
with exactly the required `=` padding. Empty text is valid. Strict decoding is
followed by re-encoding to establish the exact canonical spelling, including zero
unused bits. `MY======` is valid; `MZ======` is refused. Lowercase, whitespace,
NUL, ambiguous digits `0`/`1`, missing or excess padding and trailing data are
refused. This transport does not decode UTF-8 or parse JSON documents.

Malformed payloads/canonicality raise payload-free `ApiError("invalid_command", ...)`;
invalid Unicode scalar text raises `invalid_utf8`; size excess raises `size_limit`.
Unsupported factory operations raise `invalid_declaration`. No partial output,
truncation or fallback empty success is returned.

| Inclusive boundary | Maximum |
| --- | ---: |
| Raw supplied/decoded octets | 16384 |
| Supplied base32 text, checked before decoder allocation | 65536 UTF-8 bytes |
| Each complete tagged helper input/result or combined leaf inputs/results | 65536 compact JSON bytes |
| JSON container depth / value occurrences | 16 / 32768 |

The JSON boundary uses `Limits(max_bytes=65536,max_depth=16,max_values=32768)`.
Syntax and tags count, including returned octet expansion. For example,
`[255] * 16377 + [10]` occupies exactly 65536 bytes as a tagged JSON Value;
replacing 10 with 100 requires 65537 and is refused in either helper direction.
The combined leaf envelope has additional overhead: even when a helper result
fits, the complete leaf result may exceed the same budget. Sources also count
toward combined input limits. Runtime retains its existing independent bounds
for admission, observations, closure and accumulated evidence.

## Definitions and retained execution

`base32_definition(code, operation)` accepts exactly `"encode"` or `"decode"`.
It detaches Code and the returned declaration, selecting `execute_encode` or
`execute_decode`. Both leaves have empty object state/defaults, `pure` behavior,
`effects=[]`, a required `input` value, a null-schema `run` action, and one
`value` output, all with cardinality one. Their schemas exactly match the
existing [node library](node-library.md) UTF-8 octet/Text schemas.

| Operation | Input Value | Output Value |
| --- | --- | --- |
| Encode | `{"kind":"json","value":[0,255]}` | `{"kind":"text","value":"AD7Q===="}` |
| Decode | `{"kind":"text","value":"AD7Q===="}` | `{"kind":"json","value":[0,255]}` |

Capture the actual installed `plaina.base32_nodes` module through public
`file.reference` and `source.capture` Runtime commands. Supply its capture Ref,
SHA-256, installed artifact SHA-256 and an entrypoint in the ordinary Code
record, then publish the factory body using `definition.put`. Construction
performs no I/O. Runtime checks the source and artifact pins at publication/use;
missing captures and mismatched hashes are visible refusals. See
[base64 nodes](base64-nodes.md#typed-ports-and-retained-source) for the same
retained-source boundary.

Connect this ordinary editable chain:

```text
Text -> node_library.encode_text -> Base32 Encode -> Base32 Decode
     -> node_library.decode_text -> explicit scratch sink
```

For `"é\x00🚀\r\n"`, the independent UTF-8 octets are
`[195,169,0,240,159,154,128,13,10]`; the transport text is
`YOUQB4E7TKAA2CQ=`. The final Text preserves the literal Unicode, NUL and CR/LF.
Empty Text also round-trips.

Preview with `runtime.evaluate({"node": encoder, "port": "value"})`. Deliberately
retain either direction with the placed node's current definition revision:

```python
receipt = runtime.invoke({
    "id": "retain-base32-1", "op": "execution.submit",
    "args": {
        "target": {"node": encoder, "port": "run"},
        "expected_definition": definition_revision,
        "inputs": {}, "parent": None,
    },
})
execution = receipt["refs"]["execution"]
saved = runtime.read({"kind": "execution_output", "execution": execution, "port": "value"})
consumed = runtime.inspect(execution)["body"]["inputs"]
```

Only the selected occurrence is submitted. The attached effect sink remains
idle. Retained observations preserve the consumed upstream state/definition
revisions and the closure pins the original code captures/artifact. Derived
octets do not acquire a fabricated Source digest. Decode's consumed text capture
belongs to Runtime's existing admission behavior; the leaf owns no capture store.

Edit upstream Text using `state.compare_set`, then submit a fresh command ID to
retain the changed result. For `foo`, transport becomes `MZXW6===`. Old output
and evidence survive actual close/reopen. Saved-output reads and identical ID
replay do not evaluate sources or activate consumers. Changing arguments under
the same accepted ID gives `command_conflict`.

Missing inputs and wrong tags are refused before admission. A well-typed
noncanonical string reaches the leaf: explicit submission retains a failed
occurrence with `outputs=null` and exact consumed observations. Output reads
report `execution_unsuccessful`. Correct the upstream producer and explicitly
submit a fresh ID; success preserves the previous failure through reopen.

## Installed candidate check

From the assigned checkout, build/install into a fresh task-owned scratch path
using the assigned dependency interpreter. Never install into the shared cache:

```powershell
$python = 'C:/wt/.venvs/f6b544f6baafc7423dd9/Scripts/python.exe'
$env:TEMP = 'C:/tmp'
$env:TMP = $env:TEMP
& $python -B tests/test_base32_nodes.py C:/tmp/plaina-base32-candidate
$env:PYTHONPATH = 'C:/tmp/plaina-base32-candidate/target'
& $python -B -m pytest tests/test_base32_nodes.py -q -p no:cacheprovider
```

Use a new scratch path on each build. `provenance.json` records wheel/module
hashes and the installed target for inspection. Tests also support ordinary pip
wheel installs: they read the installed distribution's `direct_url.json`, verify
the retained wheel's SHA-256 against the Runtime artifact identity, and compare
its module bytes with the installed capture and candidate source. Keep the wheel
at its installation URL while running the tests; no adjacent `provenance.json`
is required. The tests exercise public commands, FileStore, SQLite, effects and
close/reopen without replacing validation or persistence.
