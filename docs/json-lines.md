# JSON Lines records

Use Text or explicitly captured machine stdout as input to **Decode lines**,
then use ordinary JSON nodes to select, compose or retain records. For example:

```text
Text -> Decode lines -> Select(path=[0,"id"]) -> Encode JSON
                    -> Encode lines
```

`plaina.json_lines.decode_lines(text)` accepts only a built-in strict Unicode
string and returns an ordered list of JSON values. It splits only on literal LF
(`\n`). Each physical record must contain one complete strict JSON value.
An unterminated final record or one final LF is allowed. CR in CRLF is ordinary
surrounding JSON whitespace; CR alone never separates records. U+2028 and U+2029
inside strings remain data. Escaped newlines and NUL remain string contents.
Multiline JSON syntax, BOM, duplicate object keys (including equivalent escapes),
extra documents, invalid Unicode and nonfinite numbers are rejected.

Empty text produces `[]`; `""` as a JSON record produces `[""]`. Blank or
ASCII-whitespace-only records are errors, including a second trailing LF. No bad
record is skipped and no partial list is returned. Scalar, null and duplicate
records are preserved without type inference or header handling. For example:

```python
from plaina.json_lines import decode_lines, encode_lines

records = decode_lines('{"id":"α","ok":false}\r\nnull\n[0,"a\\nb"]\n')
# [{"id": "α", "ok": False}, None, [0, "a\nb"]]
wire = encode_lines([{"n": 1}, False, "x\ny"])
assert wire == '{"n":1}\nfalse\n"x\\ny"\n'
```

`encode_lines(records)` accepts only a built-in list of supported built-in JSON
values. It validates and detaches the entire list, emits compact strict JSON for
each record and appends one LF per record. An empty list produces empty text.
Order, duplicates, object insertion order, large supported integers, floats and
floating signed zero follow the existing strict codec. Encoding normalizes JSON
spelling, whitespace and terminators; it does not restore original spelling or
CRLF. Separate results and declarations do not share caller-owned mutable values.

Both operations have inclusive limits of 65536 UTF-8 bytes and 1024 records.
Source bytes are bounded before decode framing. The complete records list also
passes `Limits(max_bytes=65536, max_depth=16, max_values=16384)`, including its
outer list, object keys, JSON syntax and escaped output bytes. Individual records
fitting does not establish that the aggregate fits. Decode consumes records
incrementally and stops at the first excess. Encode counts cumulative wire bytes,
including final LFs, and never truncates. Existing Runtime observation/envelope
bounds still apply and can reject values that fit the standalone helpers.
For a nonempty list, compact aggregate JSON is one byte longer than its encoded
LF records, so the aggregate limit already caps successful encoded text at
65535 bytes; a 65536-byte candidate wire exceeds the aggregate budget.
Malformed values raise payload-free `ApiError` with `invalid_command`; resource
and number conversion limits use `size_limit`.

## Retained nodes and correction

Capture the installed `json_lines.py` through FileStore's public
`file.reference` and `source.capture` commands. Supply that capture, its SHA256
and the non-null installed artifact SHA256 as an ordinary Code record to
`json_lines_definition(code, "decode")` or `json_lines_definition(code, "encode")`.
Publish the resulting declaration with `definition.put`, place it with
`graph.edit`, and connect ordinary value ports. Construction itself performs no
I/O, registration or execution.

Decode output and Encode input use the same generic tagged-JSON schema, so the
published factories connect directly under the existing exact-schema graph
validator. Encode validates the built-in list payload at the transformation
boundary. A correctly tagged non-array JSON input is admitted, then retains a
failed occurrence with `invalid_command` and null outputs; it is never coerced
into records. Missing or wrongly tagged inputs are refused before admission.

Each declaration is a pure leaf with `effects=[]`, empty state and no defaults.
There is one required single `input`, a single null-schema `run` input action,
and a single `value` output. Decode consumes `{"kind":"text","value":text}`
and produces `{"kind":"json","value":records}` using the generic JSON output
schema. Encode consumes `{"kind":"json","value":records}` with the same generic
JSON input schema, requires an array payload, and produces
`{"kind":"text","value":wire}`. The existing leaf ABI
receives these values inside input Observations. Retained source selects
`execute_decode` or `execute_encode`; no callable is serialized.

Publication, wiring, state edits and previews create no occurrences and launch
no child or connected sink. To retain records or normalized text, deliberately
submit `execution.submit` to the desired node's `run` port with a fresh command
ID. Only that node receives an occurrence; value dependencies are resolved
without activating explicit producers or consumers. Read its retained output
with `read({"kind":"execution_output", "execution":ref, "port":"value"})`.
The occurrence keeps consumed state revisions, definitions and retained code
source evidence. Close and reopen the workspace to read the same saved result.
Saved reads and replay of the original accepted command do not evaluate records
again. Reusing that ID for different arguments yields `command_conflict`.

Edit upstream Text with `state.compare_set` using its current revision. Fresh
previews and a fresh explicit capture see the correction; older outputs retain
their original values and evidence. Missing or wrongly tagged inputs are refused
before admission. A non-array JSON payload for encode, a well-typed malformed
later record, or transformation excess can instead be locally accepted and retain
a failed occurrence with null outputs.
Correct the producer and submit a fresh ID; the prior failure remains evidence.

For bounded machine output, call the existing public `run_process` explicitly,
inspect its separate outcome, return code, output completeness and truncation
facts, and explicitly supply its stdout through Text state. Parsing, preview,
correction and saved-result reopening never launch that process again. Parse
success describes only the supplied text: even valid JSON from a nonzero-exit
or timed-out process does not erase or upgrade its separately retained outcome,
completeness and truncation facts. This is local bounded protocol composition,
not streaming or live-provider completion detection.

## Publish a history from ordered wires

Use `ordered_json_lines_definition` instead of Encode lines when each wire
supplies one record rather than a single array. For example, keep both the
accepted response and the later successful inspection of `job-1`. Use the
published Invoke definition's `evidence` type for both saved readers and the
encoder. Supply retained Code for each module as described above.

```python
from plaina.capture_nodes import retain_text_definition
from plaina.definitions import ports
from plaina.json_lines import ordered_json_lines_definition
from plaina.saved_outputs import saved_output_definition

schema = ports(invoke_body)["evidence"]["type"]
reader = saved_output_definition(reader_code, "json", value_schema=schema)
history = ordered_json_lines_definition(lines_code, value_schema=schema)
writer = retain_text_definition(capture_code)
```

Place two instances of `reader`. Set each `request` to tagged JSON containing
`{"execution": ref, "port": "evidence"}` with the respective local execution
Ref, not the native job handle. Connect their `value` outputs as follows:

```text
Inspect evidence -> records (order 30) ┐
Invoke evidence  -> records (order 20) ┴-> history.value -> writer.content
```

The pure `execute_ordered` leaf has a `run` action, a many `records` input and
a Text `value` output. Supply a complete closed tagged JSON schema, including
any local definitions. Runtime checks each wire against that exact type and
resolves the Observation in binding order, regardless of insertion order.
Each tagged payload becomes one compact line, including duplicates and nulls
when allowed by the schema. No status is interpreted. Sources embedded in the
payload stay there; Runtime carries the input and definition Sources separately
on the Text Observation. The same `encode_lines` aggregate and record limits
apply, plus the receiving node's own Observation limits.

Set `writer.relative_path` to Text `reports/job-1.jsonl`. Preview `history.value`
to check the two lines without creating a File or contacting the provider.
Submit **writer.run** once to publish the immutable File. After reopening, read
the writer execution's `capture` output, then POST `{"kind":"capture",
"capture":ref}` to `/api/read` using that capture Ref. Replaying the same
command ID returns the original receipt. If a wire is incompatible, a saved
port is unavailable or the later record exceeds the limit, no partial report
is written. Correct the wire or selector, preview again and submit a fresh ID.

## Verification

The new suite compares installed module bytes with candidate source, requires a
non-null artifact identity, and exercises literal wire/type/sign oracles, real
FileStore/SQLite reopen and a test-owned bounded Python child. Build a wheel into
a task-owned temporary wheel directory, install it with `pip install --target`
into a separate temporary directory, then put only that target on `PYTHONPATH`.
Run the existing consumer suites unedited alongside the new suite:

```text
python -B -m pytest tests/test_workflow_observation_journal.py tests/test_json_lines.py tests/test_serialization.py tests/test_node_library.py tests/test_definitions.py tests/test_text.py -q -p no:cacheprovider
```
