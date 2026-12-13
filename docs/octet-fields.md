# Packed protocol fields

`plaina.octet_fields` inspects and replaces unsigned fields in supplied octets.
Offset zero is the most significant bit of octet zero; selected bits are read
most significant first. These pure operations perform no I/O or encoding.

In `b26c` (`10110010 01101100`), the seven bits starting at offset 3 are
`1001001` (73). Clearing them leaves `a02c`.

```python
from plaina.octet_fields import extract_field, replace_field
from plaina.hex_nodes import decode_hex, encode_hex
from plaina.math_nodes import calculate

packet = decode_hex("b26c")
assert extract_field(packet, 3, 7) == 73
assert calculate("equal", extract_field(packet, 3, 7), 73) is True
assert replace_field(packet, 3, 7, 0) == [160, 44]
assert encode_hex(replace_field(packet, 3, 7, 0)) == "a02c"
assert packet == [178, 108]
```

Supply a built-in list of at most 16384 built-in integer octets in 0..255.
Offset must be a nonnegative built-in integer, width a built-in integer in
1..256, and the complete field must fit in the packet. Empty packets contain
no fields. Replacement values must be built-in integers in `0 <= value < 2**width`.
Booleans, numeric/container subclasses and coercible strings are refused.
Every octet is validated, including unselected suffixes. Results are detached;
do not mutate supplied containers during validation.

Malformed payloads raise sanitized `ApiError` code `invalid_command`; invalid
selectors or replacement ranges raise `invalid_selection`. Invalid Unicode is
`invalid_utf8` and resource excess is `size_limit`. No partial output is returned.

## Declare and compose

Capture the entire installed `plaina.octet_fields` module through `file.reference`
and `source.capture`. Use the successful capture receipt's `refs["capture"]` as
`capture_ref` and supply all four fields of the `Code` record.

```python
from plaina.octet_fields import field_definition

capture = runtime.read({"kind": "capture", "capture": capture_ref})
field_code = {
    "source": capture_ref,
    "sha256": capture["sources"][-1]["sha256"],
    "artifact_sha256": runtime.describe()["artifact_sha256"],
    "entrypoint": "unused",
}
extract = field_definition(field_code, "extract")
replace = field_definition(field_code, "replace")
```

`field_definition` validates `Code` before choosing the operation's entrypoint.
A missing or empty `entrypoint` raises `invalid_declaration`. The factory
replaces `"unused"` with `execute_extract` or `execute_replace` in its detached
copy, so both declarations can share the original `field_code`.
Construction and `definition.put` perform no field transformation. Publication
validates the source and artifact identities; mismatches are refused.

Both declarations have empty object state/defaults, pure behavior, `effects=[]`,
required one-cardinality value inputs `input`, `offset`, `width`, a null `run`
action and a `value` output. Replace also requires `replacement`. Input and
replacement output use exactly the existing [Hex](hex-nodes.md) octet schema;
extract output and replacement input use the [Math](math-nodes.md) number schema.
Selectors use the generic tagged JSON schema and enforce strict integers when
consumed.

The installed-candidate test constructs and exercises these editable branches:

```text
Text("b26c") -> Hex Decode -> Extract(offset=3,width=7) -> Math Equal(right=73)
                          -> Replace(offset=3,width=7,replacement=0) -> Hex Encode
```

Publish with `text_definition(text_code)`, `hex_definition(hex_code,"decode")`,
`field_definition(field_code,"extract")`, `field_definition(field_code,"replace")`,
`math_definition(math_code,"equal")` and `hex_definition(hex_code,"encode")`.
Place with `graph.edit`, Text initial state `{"text":"b26c"}`, and the illustrated
literal tagged values as instance settings, for example
`{"offset":{"kind":"json","value":3},"width":{"kind":"json","value":7}}`.
Connect the illustrated `value` outputs to `input`, or `left` on Math Equal.
Preview with `runtime.evaluate({"node":encoder,"port":"value"})` gives tagged
Text `a02c`; Equal gives tagged JSON `true`. Editing, wiring and preview create
zero occurrences and never activate a connected explicit output sink.

The helper's complete combined tagged request, all retained input Observations
(including every Source), and complete tagged outputs use public serialization
`Limits(max_bytes=65536,max_depth=16,max_values=32768)`. Envelopes, keys and JSON
escapes count. A raw length under 16384 does not guarantee the request fits.
Replacement preflights the complete result before allocating its octet list.
Runtime record limits and cumulative execution budgets remain unchanged.

## Retain and recover

Submit `execution.submit` with a fresh command ID, `target={"node":replace_node,
"port":"run"}`, the instance's current `expected_definition`, `inputs={}` and
`parent=None`. One explicit Run retains one occurrence with exact consumed
Observations, state/definition revisions, pinned code and output `[160,44]`.
Pure upstream producers and connected consumers create no extra occurrences.
Read with `runtime.read({"kind":"execution_output","execution":execution,
"port":"value"})`; saved output does not reevaluate producers.

Changing Text to `ff` through revision-checked `state.compare_set` makes this
field exceed the packet. Preview returns `invalid_selection`. A fresh Run is
admitted but retains `status="failed"`, the consumed inputs, `outputs=null` and
the error. Saved-output reads then return `execution_unsuccessful`. Correct
Text to `ffff` and submit a new command ID to get `[224,63]`.

For literal Replace inputs, check both the receipt and the execution status.

- Missing required inputs, wrong tags and octets such as `true`, `256` or `1.5`
  fail admission. Runtime rejects the command and creates no occurrence.
- The octet schema accepts `1.0` as an integer. With `[178,108,1.0]`, offset 3,
  width 7 and replacement 0, Runtime accepts the command. Replace requires a
  built-in `int` even in the unselected suffix, so Runtime retains one failed
  execution with `invalid_command` and `outputs=null`. Submit `[178,108,1]`
  with a fresh command ID to get `[160,44,1]`.

Earlier success/failure records retain their original inputs and outcomes.
SQLite close/reopen preserves outputs, provenance and captured source bytes.
Replaying the exact original command returns its receipt without reevaluation
or effects; correction requires a fresh command.

## Verify an installed candidate

Run from the checkout using a fresh task-owned scratch directory:

```powershell
$python = 'C:/wt/.venvs/f6b544f6baafc7423dd9/Scripts/python.exe'
& $python -B tests/test_octet_fields.py C:/tmp/plaina-fields-candidate
$env:PYTHONPATH = 'C:/tmp/plaina-fields-candidate/target'
$env:TEMP = 'C:/tmp/plaina-fields-candidate/temporary'
$env:TMP = $env:TEMP
& $python -B -m pytest tests/test_octet_fields.py -q -p no:cacheprovider
```

The build writes wheel/module hashes in `provenance.json`. Tests compare installed
module bytes, use real FileStore and SQLite, verify literal bit vectors and
composition outputs, check admission/failure/correction, and observe a real
file-writing sink as an effect control. Full product qualification belongs to
integration.
