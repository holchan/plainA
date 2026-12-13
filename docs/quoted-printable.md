# Quoted-printable transfer bodies

Use `plaina.quoted_printable` to exchange an exact supplied octet body as Text.
These ordinary pure nodes perform no message sending, header interpretation,
charset conversion or source access. They are distinct from base64 and URL
percent encoding.

```python
from plaina.quoted_printable import encode_quoted_printable, decode_quoted_printable

octets = [65, 32, 61, 0, 255, 13, 10]
assert encode_quoted_printable(octets) == "A=20=3D=00=FF=0D=0A"
assert decode_quoted_printable("A=20=3D=00=FF=0D=0A") == octets
assert encode_quoted_printable([]) == ""
assert decode_quoted_printable("") == []
assert decode_quoted_printable("a_b") == [97, 95, 98]
assert decode_quoted_printable("=ff=\r\nA\r\n") == [255, 65, 13, 10]
```

## Exact body contract

`encode_quoted_printable(octets)` accepts a built-in list of built-in integers
from 0 through 255. Booleans, subclasses, bytes, tuples, generators and nested
containers are refused without coercion. Printable ASCII 33 through 126 remains
literal except `=`; every other octet becomes uppercase `=HH`. Spaces, tabs and
original CR/LF are therefore always escaped. Soft breaks use `=\r\n` and keep
physical lines at most 76 characters, including the break's equals sign. Escapes
are never split. Nonfinal lines reserve one column for that sign; the final token
may use column 76. No terminal newline is added.

`decode_quoted_printable(text)` accepts a built-in ASCII string. It validates the
whole grammar before converting any octet. Hex escapes accept either case;
`=\r\n` disappears, while literal CRLF becomes octets 13,10. Other literals must
be printable ASCII, space or tab. Bare CR/LF, trailing literal space/tab at any
physical line end (including end of input), lines longer than 76, non-ASCII,
dangling equals signs and malformed later escapes are refused. Whitespace before
a soft-break equals sign is interior and is preserved. Underscores remain octet
95; this is a body codec, never a header encoded-word codec.

Inputs and outputs are detached through public strict JSON serialization with
`Limits(max_bytes=65536, max_depth=16, max_values=32768)`. Helpers validate their
complete request (`{"octets": ...}` or `{"text": ...}`), and the complete output
map `{"value":{"kind":...,"value":...}}`. Leaf entrypoints also validate and
detach the full input map, each Observation and every Source. A supplied Source
digest must contain exactly 64 lowercase hexadecimal characters. Selection
offsets must be built-in integers satisfying `0 <= start <= end`. Even `0.0`
and `1.0` are invalid offsets. The codec checks these fields without reading
the referenced content.

The raw octet count has an additional inclusive limit of 16384 in both
directions. JSON syntax, escaped characters, provenance and tags count toward
the serialization budgets. A raw array meeting the count limit may still exceed
the JSON budget. Runtime admission and cumulative evidence limits stay unchanged.
Callers must not mutate input containers during validation.

Failures raise sanitized `ApiError`: `invalid_command` for malformed grammar,
envelopes, cycles or unsupported types; `invalid_utf8` for invalid Unicode;
`size_limit` for exceeded budgets. No partial result, replacement decoding or
permissive standard-library fallback is returned.

## Compose and retain

`quoted_printable_definition(code, operation)` supports exactly `encode` and
`decode`, selecting retained entrypoints `execute_encode` and `execute_decode`.
The factory detaches the Code record without reading its source. Publish the
actual installed module through FileStore's `file.reference` and `source.capture`
commands, then use its capture reference, source SHA-256 and installed artifact
SHA-256 in Code. Runtime verifies those pins through `definition.put` and use.
See [node library](node-library.md) for the ordinary retained Python ABI.

Both definitions declare pure execution, `effects=[]`, empty defaults and empty
object state. Each has one required `input` value port, a one-cardinality `run`
action with null schema, and a `value` output. Encode consumes the existing tagged
JSON octet-array schema and outputs the existing tagged Text schema; Decode
reverses them. These are structurally identical to the existing UTF-8 nodes'
ports, with no separate executor or registry.

Connect the ordinary value ports:

```text
Text -> node_library.encode_text -> Quoted-printable Encode
     -> Quoted-printable Decode -> node_library.decode_text
```

Text `"caf\u00e9\r\n\U0001f680\x00"` produces octets
`[99,97,102,195,169,13,10,240,159,154,128,0]`, transfer Text
`caf=C3=A9=0D=0A=F0=9F=9A=80=00`, and the exact original Text at the end.
Preview with `runtime.evaluate({"node": node, "port": "value"})`. Construction,
wiring, preview and state edits create no occurrence and activate no consumers.

To retain a deliberate Run, invoke `execution.submit` with a fresh command ID,
`target={"node": node, "port":"run"}`, the node's current `expected_definition`
revision, `inputs={}` and `parent=None`. Inspect the returned execution to see
the consumed Observations, exact state/definition revisions and captured code.
Read `{"kind":"execution_output","execution":execution,"port":"value"}` for
the retained output. Runtime owns source captures and inherited provenance; the
codec does not assign new source authority to derived octets.

Later Text edits affect previews and new Runs. Original octets, transfer results
and final Text remain inspectable across close/reopen. Replaying an accepted
command ID returns its original receipt without evaluating producers.

A well-typed malformed body such as `A=00=Q0` fails semantically: preview returns
an error without persistence; explicit Run retains a failed execution, original
consumed Text and no output. Output reads return `execution_unsuccessful`.
Correct the producer to `A=00=FF` and submit a fresh command to retain
`[65,0,255]`. Editing or replaying the old command does not retry or erase the
failure. Wrong tags and missing required inputs are refused before admission.

## Installed candidate verification

Build/install into a new scratch target, using the assigned dependency interpreter
without installing into its shared environment:

```powershell
$python = 'C:/wt/.venvs/f6b544f6baafc7423dd9/Scripts/python.exe'
& $python -B tests/test_quoted_printable.py C:/tmp/plaina-quoted-printable-candidate
$env:PYTHONPATH = 'C:/tmp/plaina-quoted-printable-candidate/target'
& $python -m pytest tests/test_quoted_printable.py -q
```

Use a fresh scratch path for each build. `provenance.json` records wheel/module
hashes and the installed target. The named behavioral test
`test_installed_text_octet_composition_retains_revisions_replays_and_reopens`
compares installed/source bytes, verifies the wheel artifact identity, publishes
real source captures and exercises Runtime, FileStore and SQLite. It retains
original octets and final Unicode/CRLF Text, verifies exact consumed revisions,
reopens and replays without producer execution. A separate recovery scenario
preserves a malformed-body failure through correction and reopen.
