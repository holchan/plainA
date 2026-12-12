# Strict UTF-8 nodes

Use `plaina.utf8_nodes` to connect literal Text to protocol octet ports. Encoding
uses public `serialization.encode_text`; decoding uses `serialization.decode_text`.
Both operate on supplied values only and perform no file or provider I/O.

```python
from plaina.utf8_nodes import encode_utf8, decode_utf8

assert encode_utf8("") == []
assert decode_utf8([]) == ""
assert encode_utf8("A\u00e9\U0001f9ed\r\n") == [65, 195, 169, 240, 159, 167, 173, 13, 10]
assert decode_utf8([0]) == "\x00"
assert decode_utf8([239, 187, 191, 65]) == "\ufeffA"
assert encode_utf8("\ufeffA") == [239, 187, 191, 65]
```

`encode_utf8(text)` accepts only built-in `str` containing Unicode scalar values.
`decode_utf8(octets)` accepts only a built-in list of built-in integers 0 through
255. Booleans, subclasses, bytes, iterators and invalid later list members are
refused. Empty values succeed. NUL, BOM, whitespace, CRLF and decomposed Unicode
remain exact content. There is no trimming, normalization, newline conversion,
replacement decoding, JSON string encoding or implicit file read. Callers must
not mutate inputs during validation; returned arrays and envelopes are detached.

Malformed types raise `ApiError` with code `invalid_command`. Lone surrogates,
overlong encodings, encoded surrogates, isolated continuation bytes, truncated
sequences and other invalid UTF-8 raise `invalid_utf8`. Resource excess raises
`size_limit`. Conversion errors have the fixed message `UTF-8 conversion rejected`
and carry no supplied payload, source references or evidence.

## Declare and compose

`utf8_definition(code, operation)` accepts exactly `"encode"` or `"decode"` and
selects retained `execute_encode` or `execute_decode`. Other operations raise
`invalid_declaration`. The factory detaches the Code record without reading,
registering or executing source. Retain the actual installed `plaina.utf8_nodes`
module bytes through Runtime's `file.reference` and `source.capture`, and supply
that capture, its SHA-256 and Runtime's installed `artifact_sha256` in Code.
Publish the body through `definition.put`; Runtime checks the source/artifact pins.

Each leaf is pure with `effects=[]`, empty object state, no defaults, a required
`input` value port, one null `run` action, and one `value` output. Each port has
cardinality one. Text schemas exactly match the existing Text definitions; octet
schemas match [base64](base64-nodes.md) and [hex](hex-nodes.md):

| Operation | Input Value | Output Value |
| --- | --- | --- |
| Encode | `{"kind":"text","value":"é"}` | `{"kind":"json","value":[195,169]}` |
| Decode | `{"kind":"json","value":[195,169]}` | `{"kind":"text","value":"é"}` |

Wire ordinary value ports in an editable composition:

```text
Text("é") -> UTF-8 Encode -> Base64 Encode -> Base64 Decode -> UTF-8 Decode
                                                        -> Join.parts -> Template.pattern
```

Set Template's `values` to `{"kind":"json","value":{}}`. The base64 value is
exactly `"w6k="`; Join and Template each return exactly `"é"`. A literal Text edit
changes later reads. Construction, placement, wiring, preview and state edits do
not submit occurrences or activate downstream effects.

Preview with `runtime.evaluate({"node": instance, "port": "value"})`. Explicitly
submit `execution.submit` to that instance's `run` port with its current definition
revision, an empty `inputs` map, `parent=None` and a fresh command ID. Runtime
retains consumed observations, revisions, code pins and exact output. Derived
values inherit original sources; these leaves create no Capture or content digest.
Runtime may add its own retained Text capture when an explicit Run consumes Text.
Reading `execution_output` or replaying an unchanged command ID reads retained
evidence without executing producers, including after edits and workspace reopen.

An admissible octet input such as `[195]` reaches the decoder but fails with
`invalid_utf8`. Preview persists nothing. Explicit Run retains a failed occurrence
with `outputs=null`; reading it returns `execution_unsuccessful`. Correct the
producer to `[195,169]` and submit a fresh command ID. The earlier failure and
its consumed inputs remain unchanged after correction, replay and reopen.

## Resource boundaries

Raw UTF-8 is limited to 16384 octets in either direction. The public JSON codec
validates and detaches helper tagged requests/results, complete leaf requests
(including inherited sources), and complete leaf result maps using
`Limits(max_bytes=65536, max_depth=16, max_values=32768)`. The leaf ABI consumes
`{"input":{"value":VALUE,"sources":[SOURCE,...]}}` and returns `{"value":VALUE}`.
Complete observation records are validated before conversion. JSON punctuation
and escapes count, so raw helper success does not imply the larger leaf envelope
fits. All limits are inclusive; Runtime's existing budgets remain unchanged.

For example, a tagged octet value containing `[195,169]` repeated 8188 times
followed by `[10,100]` occupies exactly 65536 compact JSON bytes. Changing that
suffix to `[100,100]` exceeds the helper envelope budget by one byte. The complete
encode result map containing 8187 repetitions followed by `[10,0]` fits exactly;
changing its suffix to `[100,0]` exceeds that map's budget by one byte.

## Installed candidate check

From the checkout, use a fresh scratch directory for each build:

```powershell
$python = 'C:/wt/.venvs/f6b544f6baafc7423dd9/Scripts/python.exe'
& $python -B tests/test_utf8_nodes.py C:/tmp/plaina-utf8-candidate
$env:PYTHONPATH = 'C:/tmp/plaina-utf8-candidate/target'
$env:TEMP = 'C:/tmp/plaina-utf8-candidate/temporary'
$env:TMP = $env:TEMP
& $python -B -m pytest tests/test_utf8_nodes.py tests/test_base64_nodes.py -q -p no:cacheprovider
```

The script copies source, builds a wheel and installs into that scratch target,
leaving the shared dependency cache unchanged. `provenance.json` records wheel
and module SHA-256 identities. Tests publish actual installed source through real
FileStore/Runtime and check SQLite records, effects, retained inputs and reopen.
