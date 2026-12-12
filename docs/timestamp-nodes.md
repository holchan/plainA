# Zoned timestamp interchange

Use `plaina.timestamp_nodes` to convert supplied response/report Text into exact
integer UTC milliseconds for comparisons, or format those integers as UTC Text.
These pure leaves read no clock, File, local timezone or locale. They do not
change telemetry timestamps, trigger planning or existing persisted timestamps.

```python
from plaina.timestamp_nodes import parse_timestamp, format_timestamp

assert parse_timestamp("1970-01-01T00:00:00Z") == 0
assert parse_timestamp("1970-01-01T01:00:00+01:00") == 0
assert parse_timestamp("1969-12-31T23:59:59.999Z") == -1
assert parse_timestamp("1970-01-01T00:00:00.1Z") == 100
assert format_timestamp(-1) == "1969-12-31T23:59:59.999Z"
assert format_timestamp(100) == "1970-01-01T00:00:00.100Z"
```

`parse_timestamp(text)` accepts only a built-in string containing one complete
ASCII `YYYY-MM-DDTHH:MM:SS[.f{1,3}](Z|[+-]HH:MM)` timestamp. `T` and `Z` must be
uppercase; fractions contain one through three digits. Calendar years are
0001 through 9999, hours 00 through 23, and minutes/seconds 00 through 59.
Offset hours may be 00 through 23 and offset minutes 00 through 59. `+00:00`
and `Z` mean UTC; `-00:00` is refused because it denotes an unknown offset.
The result is a built-in integer counting milliseconds from
`1970-01-01T00:00:00Z`. Calendar and integer arithmetic preserve pre-epoch
fractions exactly; no float timestamp conversion is used.

Missing zones, whitespace, trailing content, lowercase separators, Unicode
lookalikes, leap seconds, invalid calendar dates and precision finer than
milliseconds are refused. Nothing is trimmed, rounded or partially parsed.
UTC conversion must also remain within years 0001 through 9999. For example,
`0001-01-01T00:00:00+00:01` is refused despite its valid local calendar date.

`format_timestamp(milliseconds)` accepts only built-in integers, excluding
booleans, floats and subclasses. Its inclusive range is
`-62135596800000..253402300799999`. Output always has exactly the form
`YYYY-MM-DDTHH:MM:SS.mmmZ`, including a four-digit year and three fractional
digits. The endpoints format as `0001-01-01T00:00:00.000Z` and
`9999-12-31T23:59:59.999Z`.

Invalid types, grammar, calendar dates or ranges raise a payload-free `ApiError`
with code `invalid_command`. Invalid Unicode raises `invalid_utf8`; serialized
resource excess raises `size_limit`. There is no partial output.

## Ordinary node composition

`timestamp_definition(code, operation)` accepts exactly `parse` or `format` and
selects retained `execute_parse` or `execute_format`. It detaches the supplied
Code record without source reads, registration or execution. Retain the actual
installed `plaina.timestamp_nodes` module bytes through FileStore's
`file.reference` and `source.capture` commands. Supply the resulting capture,
its SHA-256, and Runtime's installed `artifact_sha256` in Code, then publish
the returned body through `definition.put`. Runtime verifies the pins. See
[runtime](runtime.md) for the command interface.

Each leaf has pure behavior, `effects=[]`, empty object state and defaults,
one required `input` value port, a `run` action with cardinality one and null
schema, and one `value` output with cardinality one.

| Operation | Input | Output |
| --- | --- | --- |
| Parse | `{"kind":"text","value":"1970-01-01T00:00:01Z"}` | `{"kind":"json","value":1000}` |
| Format | `{"kind":"json","value":1000}` | `{"kind":"text","value":"1970-01-01T00:00:01.000Z"}` |

Text uses the existing Text schema. Numbers use exactly the existing
[math](math-nodes.md) tagged-number schema so numeric connections remain
compatible. Format additionally checks built-in integer type and range when
consuming the input; a numeric float such as `0.0` is refused.

The ordinary leaf request is
`{"input":{"value":VALUE,"sources":[SOURCE,...]}}`; the result is
`{"value":VALUE}`. Complete requests, including inherited sources, and complete
results are validated and detached through the public JSON codec under
`Limits(max_bytes=65536, max_depth=16, max_values=16384)`. Raw helper inputs and
tagged helper results use the same limits. JSON punctuation counts toward the
byte budget. These limits do not replace Runtime's admission/output budgets.

Connect two independently editable Text instances to two Parse nodes, then
connect their numeric outputs to Subtract's `left` and `right`, and Subtract
to the existing Encode JSON implementation. Graph admission currently requires
exact schema equality: before publishing the editable Encode JSON declaration,
set its `input` port type to Subtract's numeric output type. This narrows the
encoder's accepted values without changing its retained code. Text values
`1970-01-01T01:00:01+01:00` and `1970-01-01T00:00:00Z` produce exactly the
report Text `1000`. Connect either Parse to Format to obtain a UTC report.
Editing, publishing, connecting and previewing create no occurrence.

## Retain and recover a conversion

Preview with `runtime.evaluate({"node": parser, "port": "value"})`. Explicitly
submit `run` through `execution.submit` with the current definition revision,
empty input overrides and a fresh caller-owned command ID to retain a result.
Only the submitted node creates an occurrence; pure upstream resolution does
not submit the Text producers or downstream consumers.

Inspect the execution's status and error before treating an accepted receipt
as a successful conversion. An admissible Text such as
`2023-02-29T00:00:00Z` reaches Parse but fails calendar validation. Its explicit
Run retains a failed occurrence, original consumed inputs and sources, with
`outputs=null`; reading its output returns `execution_unsuccessful`. Preview
reports the error without saving an occurrence. Missing inputs or wrong tagged
types may instead be refused before admission.

Correct the Text through revision-checked `state.compare_set`, then submit a
fresh command ID. Replaying the earlier ID returns its original receipt and
does not retry. A valid saved conversion retains its exact consumed Text,
original state, source and definition revisions, output and receipt across
later edits and real workspace close/reopen. Read it through `execution_output`.
Saved reads and replay do not reevaluate the conversion or read its source.
Use a new ID to deliberately retain the revised value.

## Focused installed-candidate checks

From the checkout, choose a new scratch directory for each candidate build:

```powershell
$python = 'C:/wt/.venvs/f6b544f6baafc7423dd9/Scripts/python.exe'
& $python -B tests/test_timestamp_nodes.py C:/tmp/plaina-timestamp-candidate
$env:PYTHONPATH = 'C:/tmp/plaina-timestamp-candidate/target'
$env:TEMP = 'C:/tmp/plaina-timestamp-candidate/temporary'
$env:TMP = $env:TEMP
& $python -m pytest tests/test_timestamp_nodes.py -q -p no:cacheprovider
```

The build writes wheel/module hashes to `provenance.json`. Tests compare real
installed module bytes, publish them through FileStore/Runtime, check independent
calendar/timedelta oracles and exercise saved success/failure recovery across
real SQLite close/reopen and command replay. Full merged-candidate qualification
belongs to the configured integration checks.
