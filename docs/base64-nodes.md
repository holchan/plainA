# Canonical base64 transport nodes

Use `plaina.base64_nodes` to compose standard-base64 text and integer octet
arrays. Both directions are ordinary pure nodes. Preview calculates the current
value; deliberately submitting `run` retains an occurrence and its consumed
observations. Editing, placement and value connections do not submit work.

```python
from plaina.base64_nodes import encode_base64, decode_base64

assert encode_base64([]) == ""
assert decode_base64("") == []
assert encode_base64([0, 255, 16]) == "AP8Q"
assert decode_base64("Zm9v") == [102, 111, 111]
assert encode_base64([102]) == "Zg=="
assert decode_base64("+w==") == [251]
assert decode_base64("/w==") == [255]
```

## Exact helper contract

`encode_base64(octets)` accepts only a built-in `list` of built-in `int` values
from 0 through 255. It checks every member before conversion. Booleans,
subclasses, bytes, tuples, generators, nested containers and coercion are
unsupported. It returns a built-in string without changing the input.

`decode_base64(text)` accepts only a built-in Unicode string containing ASCII
canonical standard-base64. It performs strict standard-library decoding and
requires exact equality with standard re-encoding. The alphabet includes `+`
and `/`; padding is required when needed and forbidden when unnecessary.
Unused pad bits must be zero: `Zg==` is valid, but `Zh==` is refused even though
a permissive decoder can return the same byte. Whitespace, line wrapping,
URL-safe `-`/`_`, data-URL prefixes, extra padding, trailing documents, NUL and
invalid Unicode are refused. An empty string returns a fresh empty list.
Every returned array is detached; no partial array, truncation, replacement or
fallback empty result is returned on failure.

Malformed data raises payload-free `ApiError` with `invalid_command`. Unsupported
factory operations raise `invalid_declaration`. Limits raise `size_limit`, with
fixed messages distinguishing these inclusive budgets:

| Boundary | Maximum |
| --- | ---: |
| Raw octet count, supplied or decoded | 16384 |
| Supplied or emitted base64 text in UTF-8 | 65536 bytes |
| Each direct input/result payload as compact strict JSON | 65536 bytes |
| JSON container depth / value occurrences | 16 / 32768 |

The JSON codec uses `Limits(max_bytes=65536, max_depth=16, max_values=32768)`.
JSON syntax counts toward its byte budget. For example, `[0] * 16384` fits, but
`[255] * 16384` exceeds the JSON budget despite meeting the raw-count limit.
`[255] * 16383 + [10]` is exactly 65536 JSON bytes and encodes as `"/" * 21844 +
"Cg=="`. Replacing the final 10 with 100 produces 65537 JSON bytes and is
refused in either direction. The supplied-text bound limits decoder allocation
before checking decoded count and expanded array JSON. A 65536-character ASCII
string also requires JSON quotation marks and exceeds the JSON budget.

These are direct payload budgets. Runtime's unchanged bounds also cover full
tagged Values, Observations, inherited sources, admission and accumulated
evaluation/output evidence. A direct helper success does not enlarge them.

## Typed ports and retained source

`base64_definition(code, operation)` supports exactly `"encode"` and `"decode"`.
It detaches the caller's Code record and selects `execute_encode` or
`execute_decode`. Retain the actual `plaina.base64_nodes` source with FileStore
and public Runtime commands, pin its SHA-256 and the installed artifact identity,
then publish the returned body through `definition.put`. This is the same leaf
ABI as [node-library](node-library.md). The factory does no source reading,
authored-code import, registration or execution; Runtime validates the real
source capture, digest and installed artifact at publication and use.

Both declarations have empty object state, no defaults, `pure` behavior,
`effects=[]`, one required `input` value port, one `run` action with cardinality
one and null schema, and one `value` output. The envelopes are:

| Direction | Input | Output |
| --- | --- | --- |
| Encode | `{"kind":"json","value":[0,255,16]}` | `{"kind":"text","value":"AP8Q"}` |
| Decode | `{"kind":"text","value":"AP8Q"}` | `{"kind":"json","value":[0,255,16]}` |

The octet schema is structurally identical to the existing UTF-8 nodes' tagged
array schema (integer members bounded by 0 and 255). There is no binary Value
kind or separate runner. Leaf calls receive ordinary input Observations and
return tagged Values; Runtime preserves inherited provenance and adds each
definition observation. Derived octets never receive a fabricated Source digest.
Original captured base64-text hashes continue to identify that text, not the
derived bytes.

## Compose, inspect and retain

Connect value ports in this order:

```text
Text -> node_library.encode_text -> Base64 Encode -> Base64 Decode
     -> node_library.decode_text -> explicit scratch sink
```

For Text `é`, NUL, `🚀`, CR/LF (`"é\x00🚀\r\n"`), the UTF-8 octets are
`[195,169,0,240,159,154,128,13,10]`, the base64 text is `w6kA8J+agA0K`, and the
final text is identical. Empty text and line endings are preserved. Binary
`[0,255,16]` successfully round-trips through the two transport nodes. Sending
those bytes to the existing UTF-8 decoder visibly refuses `invalid_utf8`.
Base64 does not parse JSON or establish that the payload represents text.

Call `runtime.evaluate({"node": encoder, "port": "value"})` for a current preview.
Deliberately retain Encode with the public command shape below, using the placed
instance and its current definition revision:

```python
# runtime, encoder and definition_revision come from placement/inspection.
request = {
    "id": "retain-transport-1",
    "op": "execution.submit",
    "args": {
        "target": {"node": encoder, "port": "run"},
        "expected_definition": definition_revision,
        "inputs": {},
        "parent": None,
    },
}
receipt = runtime.invoke(request)
execution = receipt["refs"]["execution"]
saved = runtime.read({"kind": "execution_output", "execution": execution, "port": "value"})
consumed = runtime.inspect(execution)["body"]["inputs"]
```

Only the selected codec occurrence is submitted. Connected consumers and the
scratch sink remain unsubmitted. With Encode's JSON octet input, retention
creates no File or capture. For Decode's text input, Runtime retains a consumed
text capture using its existing admission behavior; the codec itself owns no
capture store. Output reads use retained observations without evaluating a codec
or reading upstream archives. Replaying the identical accepted command ID returns
its receipt without reevaluation; changing that command under the same ID gives
`command_conflict`.

Change upstream Text through `state.compare_set` with its current
`state_revision` and `{"text":"foo"}`. Fresh preview shows `Zm9v`; deliberately
submit a fresh command ID to retain it. The original output and consumed state
and definition revisions survive workspace close/reopen unchanged. Reading saved
output or restoring a workspace does not execute the sink.

For archive transport, connect the existing public `archive_definition(code,
"export")` node's `value` to Base64 Decode's `input`. Supply Export's ordinary
`selections` tagged JSON array, for example
`[{"name":"研究/café.txt","capture":retained_unicode_capture}]`. The result is
the octets of the **whole ZIP container**. Open `bytes(result["value"]["value"])`
with Python's `zipfile.ZipFile` to inspect member names, contents and CRC. This
does not select or decode member bytes. To retain the complete transport without
minting a new input-text capture, connect Decode to Base64 Encode and submit
Encode. The retained consumed octets and original source evidence remain
inspectable. Preview, wiring and producer edits create no occurrences or File
publication and do not change original files or effect sentinels.

## Refusal and recovery

Missing inputs and wrong tagged values are refused before admission and create
no occurrence. The octet port schema also rejects malformed later members
(booleans, nested values or integers outside 0..255) before admission. Direct
helper/leaf calls reject these as `invalid_command`; schema validation is never
bypassed to force an occurrence.

A well-typed noncanonical string such as `Zh==`, excessive decoded count, or
JSON expansion excess reaches the selected transformation: preview reports an
error, while explicit submission can be locally accepted and retain a **failed**
occurrence with `outputs=null` and the exact consumed inputs. Reading its output
returns `execution_unsuccessful`. Correct the producer state, preview again and
explicitly submit a fresh command ID. The new success does not erase the prior
failure; replaying the old ID does not retry it.

Transport decoding establishes no provider completion, authenticates no content,
refreshes no File and changes no source authority.

## Candidate verification

From the checkout, use the assigned Python interpreter to build/install a copied
candidate into a fresh task-owned scratch directory (never into the shared
dependency environment):

```powershell
$python = 'C:/wt/.venvs/f6b544f6baafc7423dd9/Scripts/python.exe'
$env:TEMP = 'C:/tmp'
$env:TMP = $env:TEMP
& $python -B tests/test_base64_nodes.py C:/tmp/plaina-base64-candidate
$env:PYTHONPATH = 'C:/tmp/plaina-base64-candidate/target'
& $python -B -m pytest tests/test_base64_nodes.py tests/test_node_library.py tests/test_serialization.py tests/test_archives.py tests/test_definitions.py -q -p no:cacheprovider
```

Use a new scratch path on each build. `provenance.json` records the wheel hash,
module hash and target path. Composition tests require a non-null installed
artifact identity and compare installed module bytes to the candidate's source;
they exercise real Runtime, SQLite and FileStore boundaries.
