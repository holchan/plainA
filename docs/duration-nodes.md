# Exact signed durations

Use `plaina.duration_nodes` to parse or format supplied durations as exact integer
milliseconds. These pure operations read no clock or timezone, admit no queue
work and apply no calendar or day rollover.

```python
from plaina.duration_nodes import parse_duration, format_duration
from plaina.timestamp_nodes import parse_timestamp
from plaina.math_nodes import calculate
from plaina.text import template

assert parse_duration("25:01:01.002") == 90061002
assert format_duration(0) == "0:00:00.000"
assert format_duration(-1) == "-0:00:00.001"
assert format_duration(360000000) == "100:00:00.000"
difference = calculate("subtract", parse_timestamp("1970-01-02T01:01:01.002Z"),
                       parse_timestamp("1970-01-01T00:00:00Z"))
assert template("report duration $duration", {"duration": format_duration(difference)}) == (
    "report duration 25:01:01.002")
```

`parse_duration(text)` accepts a built-in string matching exactly
`[-]H+:MM:SS.mmm`. Hours have at least one ASCII digit and no leading zero except
zero itself. Minutes and seconds each have two digits in `00..59`; milliseconds
have exactly three digits. Negative zero is refused. Whitespace, dates, zones,
plus signs, Unicode digit lookalikes, implicit units and extra fractional digits
are refused. The whole value is consumed without trimming, rounding or truncation.

`format_duration(milliseconds)` requires a built-in integer, excluding booleans,
floats and subclasses. Both helpers support absolute values up to `2**63-1`
inclusive. The endpoints are `2562047788015:12:55.807` and
`-2562047788015:12:55.807`. Parse preflights the hour length and complete magnitude
before integer conversion. Values outside this symmetric range raise `size_limit`.
Invalid types or grammar raise `invalid_command`; invalid Unicode raises
`invalid_utf8`. Errors are sanitized `ApiError` records with no supplied payload.

## Ordinary retained nodes

`duration_definition(code, operation)` accepts `parse` or `format`, selecting
`execute_parse` or `execute_format`. Supply a Runtime Code record containing the
actual installed module's source capture, its SHA-256 and Runtime's installed
`artifact_sha256`. Capture those bytes with FileStore's `file.reference` and
`source.capture`, then publish the returned body with `definition.put`. Runtime
verifies source and artifact identity; construction and publication do not
convert durations. See [runtime](runtime.md) for commands and records.

Each definition is detached, with empty object state/defaults, pure behavior,
`effects=[]`, a required one-cardinality `input` value, a one-cardinality null
`run` action and a one-cardinality `value` output.

| Operation | Input | Output |
| --- | --- | --- |
| Parse | `{"kind":"text","value":"25:01:01.002"}` | `{"kind":"json","value":90061002}` |
| Format | `{"kind":"json","value":90061002}` | `{"kind":"text","value":"25:01:01.002"}` |

Ports use exactly the existing Text and Math number schemas. Format checks
integer type at consumption even though the numeric port admits floats.
Complete direct requests, all supplied Runtime Observations and Sources, and
complete tagged outputs are validated and detached through public serialization
with `Limits(max_bytes=65536, max_depth=16, max_values=32768)`. JSON punctuation
counts toward the inclusive byte budget. Unused invalid data, cycles, unsupported
types and nonfinite numbers are refused. Excess resource use raises `size_limit`,
never a truncated successful result. Runtime's record and cumulative execution
budgets still apply independently.

## Editable report composition

The focused installed-candidate test verifies this editable graph:

```text
Text later   -> Timestamp Parse -> Subtract left
Text earlier -> Timestamp Parse -> Subtract right
Subtract -> Duration Format -> Object input -> Template values
Text duration literal -> Duration Parse
```

Use `text_definition(code)` for the Text producers, `timestamp_definition(code,
"parse")`, `math_definition(code, "subtract")`, `duration_definition(code,
"format")`, `node_definition(code, "object")` and `text_definition(code,
"template")`. Each Code record captures that operation's actual installed module.

Graph admission requires exact schema equality. In the editable generic Object
declaration, set its `input` port type to Template's Text `pattern` port type,
and its `value` output type to Template's string-map `values` port type. This
narrows the declaration for the existing Object implementation; its retained code
stays the same. Set Object's `key` input to Text `duration`, and Template's
`pattern` to Text `report duration $duration`. The two timestamps in the Python
example produce exactly `report duration 25:01:01.002`. Separately connect Text
`25:01:01.002` to Duration Parse to retain integer `90061002`.

Preview through `runtime.evaluate({"node": report, "port": "value"})` creates no
occurrence. Editing, wiring and saved-output reads also submit no work. Explicit
`execution.submit` to `run`, with the current definition revision, empty input
overrides and a caller-owned command ID, retains one occurrence at the target.
Pure upstream evaluation creates no additional occurrences or external effects.

## Failure and correction

Text `0:00:00.0019` is structurally admissible but fails duration validation.
Its explicit Run retains a failed occurrence with original consumed inputs and
Sources, a sanitized error and `outputs=null`. Reading that execution's output
returns `execution_unsuccessful`. Wrong tags or missing required inputs are
refused before admission. Source digest or installed artifact mismatches refuse
definition publication.

Correct the Text through revision-checked `state.compare_set`, then submit a
fresh command ID. Replaying the original command returns the original receipt
without reevaluation. Existing saved outputs retain their original values,
state/definition revisions and code identity after producer edits and real
SQLite close/reopen. A fresh Run alone retains the correction.

## Focused installed-candidate verification

From the checkout, choose a new scratch directory for each build:

```powershell
$python = '.venv/Scripts/python.exe'
$scratch = Join-Path ([System.IO.Path]::GetTempPath()) ([guid]::NewGuid().ToString())
& $python -B tests/test_duration_nodes.py $scratch
if ($LASTEXITCODE -ne 0) { throw 'Candidate build failed' }
$env:PYTHONPATH = Join-Path $scratch 'target'
$env:TEMP = Join-Path $scratch 'temporary'
$env:TMP = $env:TEMP
& $python -m pytest tests/test_duration_nodes.py -q -p no:cacheprovider
```

The build records wheel/module hashes in `provenance.json` and verifies the
installed duration module matches this checkout. Tests publish actual installed
module bytes through real FileStore/Runtime commands and check literal vectors,
limits, retained provenance, replay and failure recovery across SQLite reopen.
Configured integration checks qualify the exact merged candidate separately.
