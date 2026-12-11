# Supplied gzip nodes

Use `plaina.gzip_nodes` to compress supplied protocol octets or inspect one gzip
member. Both operations return octets; neither infers a text encoding, reads a
File, extracts entries, refreshes Files, publishes output or launches a process.

```python
import gzip
from plaina.gzip_nodes import compress_octets, decompress_octets

hello_member = list(bytes.fromhex(
    "1f8b0800000000000003cb48cdc9c9070086a6103605000000"))
assert decompress_octets(hello_member) == [104, 101, 108, 108, 111]
compressed = compress_octets([104, 101, 108, 108, 111])
assert gzip.decompress(bytes(compressed)) == b"hello"
assert compress_octets([104, 101, 108, 108, 111]) == compressed
assert decompress_octets(compress_octets([])) == []
```

`compress_octets(octets)` and `decompress_octets(octets)` require a built-in list
of built-in integers from 0 through 255. Booleans, subclasses, invalid later
members and coercible values are refused before byte conversion. Callers must
not mutate inputs during validation; returned arrays are detached.

Compression uses the standard library at fixed level 6, with `mtime=0`, no
filename and no comment. Repeated input gives identical bytes within the same
installed candidate. Byte identity across standard-library or zlib versions is
not promised. Empty uncompressed data produces a valid nonempty gzip member.

Decompression uses zlib's streaming gzip decoder with an output ceiling of
16384 plus one byte to detect overflow before allocating a complete expanded
body. It requires end-of-stream with a valid header, CRC32 and uncompressed-size
trailer, and no leftover input. Empty compressed input, truncation, corruption,
concatenated members and all trailing bytes (including zero padding) raise
payload-free `ApiError("invalid_command", ...)`. Optional gzip header fields are
accepted when valid. CRC32 detects corruption; it does not authenticate data.
Expansion beyond the ceiling raises `size_limit`, with no partial result.

## Declarations and budgets

`gzip_definition(code, operation)` accepts exactly `"compress"` or
`"decompress"`, detaches Code and nested declarations, and chooses
`execute_compress` or `execute_decompress`. Construction performs no I/O.
Unsupported operations or malformed Code raise `invalid_declaration`.

Retain the actual installed `plaina.gzip_nodes` module bytes through ordinary
`file.reference` and `source.capture` Runtime commands. Supply the resulting
capture, its SHA-256, Runtime's installed `artifact_sha256`, and an entrypoint
in Code. Publish the factory's body through `definition.put`; Runtime checks
source and artifact identity and refuses mismatches.

Each leaf has empty object state, empty defaults, `behavior="pure"`, `effects=[]`,
one required `input` value port, one null-schema `run` action and one `value`
output, all cardinality one. Both value ports use exactly the existing tagged
JSON integer-octet-array schema, compatible with Encode/Decode Text and
[base64](base64-nodes.md): `{"kind":"json","value":[104,101,108,108,111]}`.
The ABI consumes `{"input":{"value":VALUE,"sources":[SOURCE,...]}}` and returns
`{"value":VALUE}`; inherited sources identify original evidence, not a newly
minted capture of derived bytes.

Raw input and output arrays each have an inclusive 16384-octet limit. The
public JSON codec validates complete raw helper inputs, tagged helper outputs,
complete leaf requests (including sources), and complete leaf output maps with
`Limits(max_bytes=65536,max_depth=16,max_values=32768)`. Punctuation and wrapper
overhead count. Excess raises `size_limit`. For example:

- Raw input `[255] * 16383 + [10]` occupies exactly 65536 JSON bytes; replacing
  10 with 100 exceeds the input budget.
- Expanded tagged output with 16377 leading 255s followed by 10 occupies exactly
  65536 bytes; replacing 10 with 100 exceeds the output budget.
- A complete leaf output map with 16374 leading 255s followed by `[10,0]` fits
  exactly; `[100,0]` exceeds it even though the helper's tagged result fits.

Compression can exceed the raw output budget for incompressible input that fits
the input budget. A helper success does not promise the larger leaf request or
output will fit. Runtime admission, cumulative evaluation, persistence validation
and retained-output budgets remain unchanged. There are no new dependencies.

## Compose, retain and correct

Use ordinary editable value bindings:

```text
Text -> Encode Text -> Compress -> base64 Encode -> request-body consumer
supplied compressed octets -> Decompress -> Decode Text
```

The second composition decodes Text only because the user explicitly connected
Decode Text. Gzip itself also supports binary bodies such as `[0,255,16]`.
Publication, editing, wiring, preview and reopen submit no occurrences and do
not activate an attached effect sink. Preview with
`runtime.evaluate({"node": gzip_instance, "port": "value"})`.

Deliberately retain a result using `execution.submit`:

```python
request = {
    "id": "gzip-request-1", "op": "execution.submit",
    "args": {
        "target": {"node": gzip_instance, "port": "run"},
        "expected_definition": definition_revision,
        "inputs": {}, "parent": None,
    },
}
receipt = runtime.invoke(request)
execution = receipt["refs"]["execution"]
evidence = runtime.inspect(execution)["body"]
saved = runtime.read({"kind": "execution_output", "execution": execution, "port": "value"})
```

An accepted receipt does not imply success: inspect `status` and `error`.
Success retains the consumed observations, state/definition revisions, captured
code identity and output. Change an upstream producer with revision-checked
`state.compare_set`, then use a fresh explicit command ID to retain the changed
result. Old output and evidence survive actual close/reopen.

Reading saved outputs or replaying an identical command uses retained evidence
without reevaluation or consumer activation. Changing arguments under an old ID
gives `command_conflict`. Missing input and wrong tags refuse before admission.
A well-typed corrupt gzip member or excessive expansion reaches the leaf and
retains a failed occurrence with `outputs=null`; reading that output gives
`execution_unsuccessful`. Correct the supplied octets and submit a fresh ID.
The failed record survives correction and reopen; replaying its ID never retries
the transform or an external producer.

## Candidate checks

From the checkout, use a fresh scratch path for each build:

```powershell
$python = 'C:/wt/.venvs/f6b544f6baafc7423dd9/Scripts/python.exe'
& $python -B tests/test_gzip_nodes.py C:/tmp/plaina-gzip-candidate
$env:PYTHONPATH = 'C:/tmp/plaina-gzip-candidate/target'
$env:TEMP = 'C:/tmp/plaina-gzip-candidate/temporary'
$env:TMP = $env:TEMP
& $python -B -m pytest tests/test_gzip_nodes.py -q -p no:cacheprovider
```

The builder copies source, builds a wheel without adding dependencies, installs
only into its temporary target, and records wheel/module SHA-256 in
`provenance.json`. Tests require installed candidate bytes, real FileStore
captures and Runtime artifact identity. Fixed member fixtures, independent gzip
readback, exact boundaries, capped real decoder calls and traced allocation
exercise codec behavior. Real workspace close/reopen and SQLite row snapshots
exercise retention and absence of implicit effects.
