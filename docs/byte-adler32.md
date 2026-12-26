# Compose an Adler-32 protocol field

`plaina.byte_adler32.adler32_octets(octets)` calculates standard Adler-32 over
exactly the supplied bytes using standard-library `zlib.adler32` with initial
state one. The result is a built-in unsigned integer in 0..4294967295.

```python
from plaina.byte_adler32 import adler32_octets

assert adler32_octets([]) == 1
assert adler32_octets([0]) == 65537
assert adler32_octets([97, 98, 99]) == 38600999
assert adler32_octets([87, 105, 107, 105, 112, 101, 100, 105, 97]) == 300286872
```

The last vector is ASCII `Wikipedia`. Supply the complete protocol payload,
including any NUL or non-UTF-8 octets. The operation does not decode text, checksum
JSON spelling, choose a field byte order, or substitute a source capture digest.
Adler-32 detects accidental corruption; it provides no authenticity. SHA-256
identities, CRC32 and compression operations have separate contracts.

## Inputs and bounds

Supply a built-in list of at most 16,384 built-in integers in 0..255. Booleans,
floats, subclasses, bytes objects and arbitrary iterables are refused. The leaf
snapshots up to 16,385 entries before checking the count and members. Seeing
the extra entry rejects the entire request. Only a complete, checked snapshot
reaches byte conversion. An invalid last member produces no checksum.

The complete helper request `{"kind":"json","value":[...]}` and tagged helper
result use public `Limits(max_bytes=65536,max_depth=16,max_values=32768)`.
`execute_adler32(context, inputs)` additionally bounds and detaches the entire
input port map, validates its complete public Observation including every Source,
and bounds and detaches the complete tagged output map. Metadata consumes the
same direct-call budget; it cannot bypass validation by being unused. Runtime's
existing observation and cumulative execution limits remain unchanged.

The port map (`input`), Observation (`value`, `sources`) and tagged value
(`kind`, `value`) require exactly those built-in string keys. The leaf checks
key types before lookup. A missing, extra or renamed field still counts toward
the original request's encoding and resource limits. For example, an extra
port containing 65,536 characters causes `size_limit`, not `invalid_command`.

All budgets are inclusive. Count and encoded size apply independently: 16,384
zeroes fit, whereas 16,385 do not. For the helper, `[25] + [255] * 16377` has
exactly 65,536 tagged JSON bytes; `[255] * 16378` has 65,537 and is refused.
Direct calls include the additional Observation, Sources and input map, so their
remaining payload budget is smaller. There is no partial result or truncation.

Errors are payload-free `ApiError` records with the fixed message
`Adler-32 rejected`, empty refs and empty evidence. Wrong families, malformed
members, invalid Source records and cycles use `invalid_command`; malformed
Unicode metadata uses `invalid_utf8`; count, byte, depth and value-budget excess
uses `size_limit`.

## Publish and compose

`adler32_definition(code)` returns a detached ordinary declaration selecting
`execute_adler32`. It declares pure execution, `effects: []`, empty object state
and empty defaults. Construction performs no registration, file access, network
access or execution.

| Port | Mode and direction | Value |
| --- | --- | --- |
| `input` | Required single value input | `{"kind":"json","value":[97,98,99]}` |
| `run` | Single action input | Null schema |
| `value` | Single value output | `{"kind":"json","value":38600999}` |

The octet schema is taken from the public `node_definition(code, "encode_text")`
output, and the number schema from the public `math_definition(code, "equal")`
input. They match exactly, so ordinary wiring needs no schema override:

```text
Text("abc") -> Encode Text -> Adler32 -> Equal
                                        right = 38600999
```

Use `text_definition(text_code)`, `node_definition(library_code, "encode_text")`,
`adler32_definition(adler_code)` and `math_definition(math_code, "equal")`.
Place Equal with settings `{"right":{"kind":"json","value":38600999}}`.
Wire Text `value` to Encode Text `input`, Encode Text `value` to Adler32 `input`,
and Adler32 `value` to Equal `left`. Previewing Equal returns tagged JSON `true`.

Retain each installed module's actual source through public `file.reference`
and `source.capture` commands, verify capture readback, and supply its source
SHA-256 plus Runtime's non-null installed `artifact_sha256` in Code. Publish
through `definition.put`; Runtime verifies the pins. Code captures of `text.py`,
`node_library.py`, `byte_adler32.py` and `math_nodes.py` remain ordinary editable
definitions. Tests exercise these commands with a real FileStore.

Construction, placement, wiring, state editing and previews create no occurrences
and activate no downstream effects. An explicit sink needs its own Run.

## Retain, correct and reopen

Submit Adler32's `run` through `execution.submit` with a fresh command ID, the
current expected definition revision, `inputs: {}` and `parent: null`. Inspect
the occurrence status before using `execution_output`: acceptance alone does not
establish successful execution. A successful run retains the checksum, exact
consumed octets, original upstream state and definition revisions, and captured
Code identity in its execution closure.

Edit Text to empty with revision-checked `state.compare_set`. Current Adler32
preview becomes `1`, while the original retained checksum stays `38600999`.
Close and reopen the workspace before submitting again. Reading retained
outputs and replaying the exact original command reevaluate nothing. A fresh
command retains `[]` and checksum `1` separately. Reusing a command ID with
different arguments returns `command_conflict`.

A well-typed oversized input, such as 16,385 zero octets, reaches the leaf. A
preview reports `size_limit` without persistence; a Run admits a failed occurrence
with null outputs and retains its consumed input and error. Correct the input
and use a fresh command ID to retain success. Both failure and success survive
SQLite reopen; replaying the failed command preserves its original failure.
Missing inputs, wrong tags and schema-invalid octets are refused before admission.
Trusted direct leaf calls also enforce the stricter built-in integer requirement.

## Verify the installed candidate

From the repository root, use the development interpreter and a fresh scratch
path. The existing Base32 test script builds the whole package from a scratch
copy and installs the wheel into its own target. In PowerShell, replace any
source `PYTHONPATH` for the test session so the wheel supplies both code and
distribution metadata.

```powershell
$scratch = Join-Path $env:TEMP ("adler-" + [guid]::NewGuid())
python -B tests/test_base32_nodes.py $scratch
if ($LASTEXITCODE) { throw "Candidate installation failed" }
$env:PYTHONPATH = Join-Path $scratch "target"
python -m pytest tests/test_byte_adler32.py -q
```

Keep the wheel and target together during verification. Pytest's `-o pythonpath=`
does not clear an inherited `PYTHONPATH`. When started from checkout source,
the Adler suite runs direct checks locally, builds a temporary wheel and runs
the three workspace scenarios in separate processes against that installation.
Each scenario checks module paths and bytes before publishing captured Code.
Full installed-package qualification remains required.
See [Runtime](runtime.md), [Files](files.md), [math nodes](math-nodes.md) and
[serialization](serialization.md).
