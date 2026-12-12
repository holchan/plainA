# Check supplied octets with CRC32

`plaina.byte_crc32.crc32_octets(octets)` computes IEEE CRC32 using standard-library
`zlib.crc32` with initial value zero. It returns a built-in unsigned integer from
0 through 4294967295:

```python
from plaina.byte_crc32 import crc32_octets

assert crc32_octets([]) == 0
assert crc32_octets([49, 50, 51, 52, 53, 54, 55, 56, 57]) == 3421780262
assert crc32_octets([97, 98, 99]) == 891568578
```

Supply precisely the bytes covered by the protocol checksum field. Every byte,
including NUL and non-UTF-8 octets, participates unchanged. This operation does
not decode or normalize text, interpret a path, open an archive, or choose a
protocol field's byte order. Its result is a number, rather than a hexadecimal
string or native-endian bytes. CRC32 detects accidental errors; it provides no
authentication or cryptographic identity. Archive validation and SHA-256 source,
artifact and content identities remain separate and unchanged.

## Input and limits

The argument must be a built-in list of at most 16,384 built-in integers in
0..255. Booleans, subclasses, bytes objects, strings and arbitrary iterables are
refused. The function copies the list before validating its count and every
member, then converts and checksums only that validated snapshot. Invalid later
members cannot be coerced or silently omitted.

The complete tagged input `{"kind":"json","value":[...]}` and tagged output
`{"kind":"json","value":3421780262}` each use strict JSON
`Limits(max_bytes=65536, max_depth=16, max_values=32768)`. These inclusive budgets
include envelope keys, values and punctuation. Count and bytes apply independently:
16,384 zeroes fit; 16,385 do not. `[25] + [255] * 16377` uses exactly 65,536
tagged bytes; `[255] * 16378` uses 65,537 and is refused. The complete envelope
budget differs from the SHA-256 leaf's array-only input budget. Runtime observation
and cumulative execution budgets also apply unchanged.

Invalid types, tags or members raise payload-free `ApiError` with
`invalid_command`. Count or serialization budget excess raises `size_limit`.
Messages are fixed; there is no partial or truncated checksum. Correct the input
and use a fresh command ID after an admitted failure.

## Compose a comparison

`crc32_definition(code)` returns a detached ordinary pure declaration with
`effects: []`, empty state and defaults, selecting `execute_crc32` as its
entrypoint. Publish it with `definition.put`; construction alone performs no I/O.

| Port | Direction | Tagged value |
| --- | --- | --- |
| `input` | Required single value input | `{"kind":"json","value":[49,50,51,52,53,54,55,56,57]}` |
| `run` | Single action input | Null schema |
| `value` | Single value output | `{"kind":"json","value":3421780262}` |

The input schema exactly matches `byte_digest` and Encode Text octets. The output
declares the existing math numeric schema for direct wiring to Equal; the
implementation always returns an unsigned integer. Tagged envelopes contain only
`kind` and `value`. `execute_crc32(context, inputs)` consumes the resolved
Observation at `inputs["input"]` and returns a port map of derived Values;
Runtime owns consumed observations, revisions and output provenance.

Retain the installed candidate's actual `byte_crc32.py` bytes through public
`file.reference` and `source.capture` commands. Verify readback, pin the source's
SHA-256, and use the non-null installed `artifact_sha256` from `runtime.describe()`
in Code. Publication refuses wrong source or artifact pins. Retain `text.py`,
`node_library.py` and `math_nodes.py` in the same way.

Build the editable composition:

```text
Text("[49,50,51,52,53,54,55,56,57]") -> Decode JSON -> CRC32 -> Equal
                                                               right = 3421780262
```

Runtime requires equal schemas at connected ports. Decode JSON normally declares
generic JSON; explicitly narrow its editable `value` port to the CRC32 octet input
schema before publishing this protocol-specific declaration:

```python
from copy import deepcopy
from plaina.node_library import node_definition
from plaina.byte_crc32 import crc32_definition

crc_body = crc32_definition(crc_code)
decoder_body = node_definition(library_code, "decode_json")
decoder_body["ports"][-1]["type"] = deepcopy(crc_body["ports"][0]["type"])
```

Use `text_definition(text_code)` and `math_definition(math_code, "equal")`
for the other nodes, and Equal settings `{"right":{"kind":"json","value":3421780262}}`.
Runtime validates actual decoded output against the narrowed octet schema.
Previewing Equal returns `{"kind":"json","value":true}`. Construction,
placement, wiring, edits and repeated previews create no occurrences and send
nothing to a connected explicit sink. A sink requires its own Run.

## Retain, correct and reopen

Submit CRC32's `run` with a fresh command ID, current expected definition revision,
`inputs: {}` and `parent: null` through `execution.submit`. Inspect the occurrence's
status and read `execution_output`; a locally accepted receipt alone does not
establish success. A successful Run retains the exact consumed octets, producer
state and definition revisions, captured code and numeric output.

Edit Text with revision-checked `state.compare_set`. A fresh preview reflects the
edit; a fresh Run captures it. The original occurrence retains its original
checksum and revisions. Saved-output reads and exact accepted-command replay,
including after workspace close/reopen, perform no upstream evaluation or effects.
Reusing an ID with changed arguments returns `command_conflict`.

Wrong tags or out-of-range members are refused by schema validation before CRC32
admission. A valid octet array exceeding the count or tagged byte budget reaches
the leaf: preview reports `size_limit` without persistence, while an explicit Run
retains a failed occurrence with null outputs and its exact consumed observation.
For example, put a JSON array of 16,385 zeroes in Text. Correct Text to the check
vector and Run with a fresh ID. The failure and corrected checksum both survive
real SQLite reopen; replay of the failed command preserves the original failure.

See [Runtime](runtime.md), [Files](files.md), [math nodes](math-nodes.md), and
[serialization](serialization.md). With an isolated candidate wheel target on
`PYTHONPATH`, run from the repository root:

```powershell
python -B -m pytest tests/test_byte_crc32.py tests/test_byte_digest.py -q -p no:cacheprovider
```

The suites check installed source identity, real FileStore captures, fixed vectors,
complete tagged boundaries, strict member validation, real persistence and effects.
Install wheels only into an owned temporary target or environment.
