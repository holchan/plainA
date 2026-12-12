# Inspect supplied Text lines

Use `plaina.text_lines.line_records(text)` to inspect a message without reading a
file or changing its line endings. Each record contains exactly a one-based
`number`, a zero-based code-point `start`, `text` without its terminator, and the
exact `ending`: CRLF, CR, LF or the empty string.

```python
from plaina.text_lines import line_records

message = "A\r\n\nB\rC"
records = line_records(message)
assert records == [
    {"number": 1, "start": 0, "text": "A", "ending": "\r\n"},
    {"number": 2, "start": 3, "text": "", "ending": "\n"},
    {"number": 3, "start": 4, "text": "B", "ending": "\r"},
    {"number": 4, "start": 6, "text": "C", "ending": ""},
]
assert "".join(row["text"] + row["ending"] for row in records) == message
assert line_records("") == []
assert line_records("\n") == [{"number": 1, "start": 0, "text": "", "ending": "\n"}]
assert line_records("x\r\n") == [{"number": 1, "start": 0, "text": "x", "ending": "\r\n"}]
```

CRLF is one terminator. Adjacent endings produce empty-text records; a terminal
ending adds no synthetic record. Astral characters occupy one code point and
combining characters occupy their own positions. Offsets are neither byte offsets
nor grapheme boundaries. NUL, whitespace, U+2028, U+2029 and other Unicode
separators remain literal content. There is no trimming or normalization.

## Connect ordinary nodes

Publish the actual installed `plaina.text_lines` module bytes through public
`file.reference` and `source.capture` commands, then pass the retained Code record
to `lines_definition(code)`. Code names `source`, its exact `sha256`, the installed
wheel's `artifact_sha256` from `runtime.describe()`, and an `entrypoint` replaced
by the factory with `execute_lines`. The factory detaches its input and performs
no registration or source read. Explicit `definition.put` verifies both source
and artifact identity. Place and wire the definition with `graph.edit` as described
in [Runtime](runtime.md) and the [node library](node-library.md).

The leaf is pure, has `effects: []`, empty state and no defaults. Every port has
cardinality one:

| Port | Direction | Value |
| --- | --- | --- |
| `input` | in | Required Text: `{"kind":"text","value":"message"}` |
| `value` | out | Generic JSON: `{"kind":"json","value":[...]}` |
| `run` | in, action | Single null-schema action |

For selected-line inspection, connect editable Text to Lines, Lines `value` to
the existing Select `input`, and Select `value` to Encode JSON `input`. Set
Select `path` to `{"kind":"json","value":[2,"text"]}`. The example message
selects the JSON string `B`; Encode JSON returns Text containing `"B"`.
There is no special line selector or file-reading path.

## Preview, retain and correct

Construction, placement, wiring, editing and repeated
`runtime.evaluate({"node": lines_ref, "port": "value"})` create no occurrences
and activate no downstream effects. Preview is a derived value, not a saved run.

Explicit `execution.submit` targets Lines `run` with a fresh command ID, its
current `expected_definition`, `inputs: {}` for a wired input, and `parent: null`.
Runtime retains the exact consumed Observation, producer state and definition
revisions, source capture and line records. Only the selected leaf gets an
occurrence. Lines performs no file access or capture publication itself.

Read saved results with `runtime.read({"kind":"execution_output",
"execution": execution_ref, "port":"value"})`. Later Text edits affect current
preview and fresh commands. Previous outputs, consumed inputs and captured code
remain unchanged, including after actual workspace close/reopen. Saved-output
reading and exact accepted-command replay perform no upstream evaluation.
Reusing an ID with different command contents returns `command_conflict`;
correction requires a fresh command.

## Limits and failures

Only built-in strict-Unicode `str` is admitted; subclasses, bytes and coercion are
excluded. Raw Text is limited to 65536 UTF-8 bytes and scanning refuses a 1025th
record before allocating it. Both the **complete tagged request**
`{"input":{"kind":"text","value":text}}` and emitted tagged JSON Value
`{"kind":"json","value":records}` are validated with public
`Limits(max_bytes=65536, max_depth=16, max_values=16384)`. JSON escaping and record
metadata count, so a raw 65536-byte string cannot fit, and output expansion can
refuse a smaller request. No prefix, truncated success or replacement Unicode is
returned. Runtime's own limits and provenance handling remain unchanged.

Fixed payload-free `ApiError` codes are `invalid_command` for invalid types or
tagged shapes, `invalid_utf8` for invalid Unicode, and `size_limit` for resource
excess. Complete supplied Text is validated before scanning, including invalid
Unicode after earlier valid lines. Observation provenance remains Runtime-owned.

Missing or schema-invalid inputs are refused before admission. Well-typed Text
can pass Runtime admission but exceed this leaf's budgets: 1024 LF characters
followed by another character require 1025 records. An explicit run then retains
an accepted failed occurrence, exact consumed input, `size_limit` and null
outputs. Saved-output reading reports `execution_unsuccessful`. Correct the Text
through `state.compare_set` and submit a fresh command. The earlier failure
remains inspectable and replayable after correction and workspace reopen.

## Verify an isolated candidate

Build a candidate wheel into task-owned scratch storage and install with
`pip install --no-index --no-deps --target <isolated-target> <candidate.whl>`.
Put that target on `PYTHONPATH`; never install into the shared dependency cache.
From the checkout, use the configured interpreter:

```powershell
python -B -m pytest tests/test_text_lines.py tests/test_text_range.py tests/test_text_split_node.py -q -p no:cacheprovider
```

The Lines tests compare installed source bytes with the checkout, verify wheel
and source digests, publish through real FileStore commands, and inspect real
SQLite records across close/reopen. They cover exact literal records, roundtrip,
Unicode, tagged byte limits, record limits, detached results, editable composition,
unchanged previews, retained provenance and failure/correction. A connected real
filesystem sink verifies that these operations never activate downstream effects.
