# UTC calendar reports

Use `plaina.timestamp_calendar` to derive calendar fields from supplied integer
epoch milliseconds. The pure leaf uses UTC date/integer arithmetic without a
clock, local timezone, locale or floating timestamp conversion.

```python
from plaina.timestamp_calendar import calendar_fields
from plaina.timestamp_nodes import parse_timestamp

assert calendar_fields(0) == {
    "year": 1970, "month": 1, "day": 1, "hour": 0, "minute": 0, "second": 0,
    "millisecond": 0, "weekday": 3, "day_of_year": 1,
    "iso_year": 1970, "iso_week": 1, "iso_weekday": 4,
}
assert calendar_fields(-1)["millisecond"] == 999
assert calendar_fields(parse_timestamp("2000-02-29T00:00:00Z"))["day_of_year"] == 60
assert calendar_fields(parse_timestamp("2021-01-01T00:00:00Z"))["iso_year"] == 2020
```

`calendar_fields(milliseconds)` returns a detached dictionary with exactly the
twelve fields shown above. `weekday` counts Monday=0 through Sunday=6;
`iso_weekday` counts Monday=1 through Sunday=7. `day_of_year` starts at 1.
ISO week/year can differ from calendar year: 2021-01-01 is ISO year 2020,
week 53. Negative milliseconds retain the preceding day and exact fractional
millisecond: -1 means 1969-12-31 23:59:59.999 UTC.

Only built-in integers in the inclusive range
`-62135596800000..253402300799999` are accepted (UTC years 0001 through 9999).
Booleans, floats, subclasses, unsupported values and out-of-range integers are
refused with payload-free `ApiError` code `invalid_command`. Invalid Unicode
uses `invalid_utf8`; serialization/count excess uses `size_limit`. The complete
direct request, complete input Observation including every Source, and complete
output port map are validated and detached using public serialization limits
of 65,536 UTF-8 bytes, 16 container levels and 16,384 value occurrences. No
partial result is returned. Runtime's existing budgets remain unchanged.

## Compose and retain a report

Publish the actual installed `plaina.timestamp_calendar` module through
`file.reference` and `source.capture`. Supply `calendar_definition(code)` with
a valid Code record containing that capture, its source SHA-256, Runtime's
non-null installed `artifact_sha256`, and an entrypoint placeholder. The helper
validates/detaches Code and selects `execute_calendar`; it performs no source
read or registration. Publish the returned body with `definition.put`, which
verifies the captured source and artifact pins. Import and construction do no
I/O. See [runtime](runtime.md) for public commands and
[timestamp interchange](timestamp-nodes.md) for Parse.

The ordinary Python leaf has required one-cardinality `input` and `value`
ports, one null-schema `run` action, empty defaults/state, pure behavior and
`effects=[]`. Its input is the existing math-number tagged JSON schema;
integer range validation occurs at consumption. Output is generic tagged JSON.

Build this editable graph using the existing definitions:

```text
Text -> Timestamp Parse -> Calendar Fields -> Select -> Encode JSON
```

Use `text_definition(code)`, `timestamp_definition(code, "parse")`,
`calendar_definition(code)`, and `node_definition(code, "select")` /
`node_definition(code, "encode_json")` from `plaina.node_library`. Capture each
definition's installed module bytes as above. Connect each `value` output to
the following `input`. Set Select's `path` setting to
`{"kind":"json","value":["day_of_year"]}`. Text
`2000-02-29T00:00:00Z` yields literal report Text `60`. Every adjacent schema
already matches; no Runtime compatibility change or host conversion is needed.

Preview the encoder with `runtime.evaluate({"node": encoder, "port": "value"})`.
Editing, wiring and preview create no occurrences or downstream effects.
Deliberately submit Calendar Fields' `run` with `execution.submit`, its current
definition revision, empty input overrides, `parent=null` and a fresh
caller-owned command ID. This retains the entire calendar object, exact
consumed numeric input and upstream source revisions, captured code/topology
and output. Running Encode JSON separately retains the report Text.

Change Text through revision-checked `state.compare_set` to
`2021-01-01T00:00:00Z`. Current preview becomes `1`; a fresh Run retains the
new calendar fields. The original occurrence still contains leap-day fields
and original revisions after real workspace close/reopen. Read it through
`execution_output`; exact-command replay returns the same receipt without
reevaluating leaves or reading source files. Changed arguments under that old
ID return `command_conflict`.

Check execution status before treating an accepted receipt as success. A
numeric float such as `0.0` matches the port schema but fails integer validation
when consumed. Explicit Run retains a failed occurrence with original input,
error and `outputs=null`; saved output reads return `execution_unsuccessful`.
Correct the input/settings and use a fresh ID. Replaying the failed ID preserves
the original failed evidence, including across reopen. Invalid types may be
refused before admission instead. A new ID is a deliberate new occurrence.

## Verify the isolated installed candidate

From the checkout with development dependencies in `.venv`, choose a new owned
scratch directory for each build. The tests exercise a fresh import under I/O
guards and check that the Python example matches the tested helper calls.

```powershell
$python = '.venv/Scripts/python.exe'
& $python -B tests/test_timestamp_calendar.py C:/tmp/plaina-calendar-candidate
$env:PYTHONPATH = 'C:/tmp/plaina-calendar-candidate/target'
$env:TEMP = 'C:/tmp/plaina-calendar-candidate/temporary'
$env:TMP = $env:TEMP
& $python -B -m pytest tests/test_timestamp_calendar.py tests/test_timestamp_nodes.py -q -p no:cacheprovider
```

The builder installs a wheel into its own temporary target and records wheel
and module hashes in `provenance.json`. It never installs into the shared
dependency environment. Tests require actual installed bytes, a non-null
artifact pin, real FileStore/Runtime publication and real SQLite reopen.
Configured merged-candidate qualification remains a separate integration step.
