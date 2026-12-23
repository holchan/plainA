# Select and retain a measurement percentile

Connect Text to Decode JSON, then Percentile's `input`. Supply tagged JSON
integer `95` to the required `percentile` input. Connect `value` to Greater Than's
`left`, with tagged JSON number `35` on `right`:

```text
Text('[40,10,30,20]') -> Decode JSON -> Percentile(percentile=95) -> Greater Than(right=35)
```

Preview returns integer `40` and comparison `true`. Publication, wiring, state
and settings edits, and preview create no execution occurrences. Deliberately
submit Percentile's `run` action to retain the selected value, exact consumed
array and percentile, upstream Text state and definition revisions, and captured
code/topology evidence. This does not activate the comparator or replay an
upstream effectful producer. Effectful upstream work still requires its own
explicit activation and result binding.

Change Text to `[4,1,3,2]` and the percentile setting to `50`. Preview now returns
integer `2` and comparison `false`. A fresh command ID retains a new occurrence;
the original remains `40` with its original consumed revisions. Read saved
outputs after reopening without evaluating the graph. Replaying the original
command ID with identical arguments returns its original receipt without new
evaluation or occurrences. Reusing that ID with changed arguments is a conflict.

## Convention and public interface

`plaina.numeric_percentile` exports `percentile_value(values, percentile)`,
`percentile_definition(code)` and `execute_percentile(context, inputs)`.
The convention is **nearest rank**, extended so percentile zero selects the
minimum. For `n` measurements, stably sort a detached copy using exact numeric
comparisons and select zero-based index `max(0, (n*percentile+99)//100 - 1)`.
There is no interpolation, normalization or conversion of integers to floats.

For `[40,10,30,20]`, percentiles `0` and `25` select `10`, `50` selects `20`,
`75` selects `30`, and `95` and `100` select `40`. Every accepted percentile of
a singleton selects its sole member. This differs from the existing median:
the same four measurements have even median `25`. Median behavior is unchanged.
Stable ties retain the selected operand's type and zero sign:
`percentile_value([0.0,-0.0,0], 50)` is float negative zero. Huge integers such as
`10**400` remain exact and do not overflow through float conversion.

Measurements must be a built-in list of 1..1024 finite built-in integers/floats;
booleans, subclasses, strings and nested containers are refused. The selector
must be a built-in integer in `0..100`; even `50.0` is refused by the leaf.
The tagged integer port follows the existing JSON Schema convention, which may
admit an integral float before the leaf retains its semantic failure.

The factory detaches caller Code and declares a pure `effects=[]` leaf with
empty object state and defaults, required single value inputs `input` (existing
generic tagged JSON) and `percentile` (tagged JSON integer bounded to 0..100),
one/null action `run`, and the existing math-number output `value`. It does not
read or import caller source, register, publish or execute anything. The ABI is:

```python
from plaina.numeric_percentile import execute_percentile

assert execute_percentile(None, {
    "input": {"value": {"kind": "json", "value": [40,10,30,20]}, "sources": []},
    "percentile": {"value": {"kind": "json", "value": 95}, "sources": []},
}) == {"value": {"kind": "json", "value": 40}}
```

Runtime owns inherited provenance and retained occurrences. To publish, use a
Code record capturing the installed module's actual bytes and SHA-256 through
FileStore, pinned to `runtime.describe()['artifact_sha256']`. Pass the factory
result to `definition.put`. The installed workflow test in
`tests/test_numeric_percentile.py` demonstrates real immutable File publication,
capture, graph construction, editing, explicit retention and reopen.

## Explicit retention and recovery

Given the published Percentile instance `node` and its definition revision,
submit and retain the full command for later replay:

```python
command = {"id": "retain-percentile", "op": "execution.submit", "args": {
    "target": {"node": node, "port": "run"},
    "expected_definition": definition_revision, "inputs": {}, "parent": None,
}}
receipt = runtime.invoke(command)
assert receipt["error"] is None
output_request = {"kind": "execution_output", "execution": receipt["refs"]["execution"],
                  "port": "value"}
output = runtime.read(output_request)
```

After `open_workspace` reopens the same directory, `runtime.read(output_request)`
reads the saved output and `runtime.invoke(command)` returns the original
receipt. An accepted receipt establishes admission; inspect the execution's
`status`, `error` and `outputs` to distinguish success from an admitted failure.

For example, Text `[1,true,3]` is valid JSON but fails numeric validation.
Deliberate Percentile submission retains `status='failed'`, a payload-free
`invalid_command` error and null outputs. Correct Text and submit a fresh command
ID. Replaying the failed command retains the old receipt and failed evidence;
correction never overwrites it. Missing inputs and wrong tagged input kinds are
refused before admission and create no occurrence. An upstream resolution
failure can also prevent downstream admission.

## Resource limits and verification

The combined request `{'values': values, 'percentile': percentile}`, complete ABI
Observations including source metadata, and complete tagged output all pass
through public serialization with inclusive
`Limits(max_bytes=65536,max_depth=16,max_values=16384)`. Invalid later members,
source metadata, cycles, Unicode and oversized requests fail even at percentile
0 or 100. No partial result escapes and previous returned results are untouched.
Python's integer decimal conversion guard remains enabled.

Empty measurement lists yield `invalid_selection`; malformed inputs/selectors,
unsupported types, cycles and nonfinite numbers yield `invalid_command`.
Invalid Unicode yields `invalid_utf8`. More than 1024 measurements or byte,
depth, value-count or integer-serialization excess yields `size_limit`. Messages
use fixed text `Numeric percentile rejected: <code>` without input payloads.
When multiple defects coexist, whole-boundary serialization can reject the
request before semantic validation.

Runtime budgets remain 1,048,576 retained bytes, 30,000 ms, depth 4, 8 descendants
and 2 iterations. These are trusted Python leaves. No provider conformance,
queue, scheduler or telemetry behavior is added.

From the checkout, with the configured dependency interpreter and an isolated
candidate wheel installation on `PYTHONPATH`, run:

```text
python -m pytest tests/test_numeric_percentile.py tests/test_numeric_median.py tests/test_json_sort.py -q -p no:cacheprovider
```

Build and install only into task-owned temporary targets, as described in
[development](development.md). Tests verify installed module bytes against the
candidate, installed wheel artifact identity, actual filesystem effects and
SQLite reopen/replay behavior. These are worker checks; independent review and
configured merged-candidate verification remain separate delivery gates.
