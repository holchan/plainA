# Select records by a literal value

`plaina.json_filter` selects complete supplied JSON records in source order,
including duplicates and every nested field. It is a pure ordinary node, with
editable inputs and no effects, defaults or mutable state.

```python
from plaina.json_filter import filter_values

records = [
    {"id": "a", "state": "ready"},
    {"id": "b", "state": "held"},
    {"id": "a", "state": "ready"},
]
assert filter_values(records, ["state"], "ready") == [
    {"id": "a", "state": "ready"},
    {"id": "a", "state": "ready"},
]
```

## Inputs and equality

`filter_values(values, path, equals)` accepts a built-in list of at most 1024
JSON values. `path` is a built-in list of at most 32 built-in strings or
nonnegative built-in integers. Strings select exact object keys; integers select
array indices. `['items', 0, 'state']` traverses an object, an array and an object.
`__proto__`, dots, slashes, empty keys and Unicode are literal keys, with no
expression syntax. An empty path selects each member itself.

`equals` is exactly null, a built-in bool, strict Unicode string, integer or
finite float. Equality requires identical types: `False` differs from `0`, and
`1` differs from `1.0`. Floating `0.0` and `-0.0` differ by sign. Objects and
arrays at the selected path never match a scalar. Present null matches null;
a missing field does not become null. Empty or nonmatching input yields `[]`.
JSON data shaped like a reference stays opaque data and is never dereferenced.

The complete combined object `{"values": values, "path": path, "equals": equals}`
is validated and detached before traversal using serialization limits of 65536
UTF-8 bytes, 16 container levels and 16384 value occurrences (including keys).
The complete output is validated under the same limits. Wrapper bytes and depth
count. Even an unselected field must be valid. Cycles, subclasses, unsupported
values, nonfinite numbers and invalid Unicode are rejected. Operand validation
also applies to an empty input list. Inputs, results and declarations are detached.

Failures return payload-free `ApiError` records: `invalid_command` for malformed
operands, `invalid_selection` for any missing key/index or wrong container,
`invalid_utf8` for Unicode, and `size_limit` for count, byte, depth, value or
integer conversion limits. A failure in a later row fails the complete request;
no partial or truncated result is returned. Runtime observation and execution
budgets also apply unchanged.

## Compose, preview and retain

Publish the module's actual UTF-8 source with `file.create`, retain it with
`source.capture`, and supply that capture, its SHA256 and the installed host's
non-null `describe()['artifact_sha256']` in the ordinary Code record.
`filter_definition(code)` detaches the record and selects `execute_filter`.
Construction performs no publication, registration, reading or execution.
Publish the resulting definition with `definition.put`, then place and wire it
using `graph.edit`. See [Runtime](runtime.md) and [node library](node-library.md).

The required single value inputs `input`, `path` and `equals`, and the single
output `value`, use the existing generic JSON envelope
`{"kind": "json", "value": payload}`. `input` holds the array, `path` the path
array, and `equals` the scalar. The leaf consumes ordinary Observations
`{"value": envelope, "sources": [...]}`. Payload shapes are checked when
consumed; Runtime schemas are unchanged. The single action input `run` has a
null schema and one cardinality.

Compose an editable Text node containing the three-record JSON document above,
connect its `value` to existing Decode JSON's `input`, connect that decoded
`value` to Filter's `input`, and set Filter's `path` to
`{"kind":"json","value":["state"]}` and `equals` to
`{"kind":"json","value":"ready"}`. Connect Filter's `value` to existing
Encode JSON's `input`. Its exact text output is:

```json
[{"id":"a","state":"ready"},{"id":"a","state":"ready"}]
```

Publication, placement, wiring, state editing and repeated `evaluate` previews
create no occurrences and do not activate a downstream consumer. A sink connected
only by value remains inactive until its own explicit action.

Submit `execution.submit` to Filter's `run`, with its current definition revision,
an explicit command ID, `inputs: {}` and `parent: null`. Local acceptance and
successful transformation are separate facts: inspect the receipt's execution
reference for `status`, `inputs`, `outputs` and `error`. Read its retained value
with `{"kind":"execution_output","execution": execution_ref,"port":"value"}`.
Only Filter's occurrence is created. It retains the complete selected records and
the original consumed Observations, including Text's state and upstream definition
revisions. Definitions retain their original captured code sources.

Use `state.compare_set` with Text's expected state revision to edit the document.
Fresh previews and fresh explicit command IDs consume the changed state. Earlier
outputs and evidence survive workspace close/reopen. Saved-output reads and replay
of an accepted command ID do not reevaluate or activate consumers. Reusing that
ID with different arguments returns `command_conflict`.

Missing or wrongly tagged inputs are refused before admission. A correctly tagged
but malformed path, invalid later record or transformation budget excess is locally
accepted and retains a failed occurrence with null outputs and its consumed inputs.
Correct Text/path and submit a fresh command ID to recover. The old failed evidence
remains readable after reopen. Digest and installed-artifact checks remain enforced
by Runtime; a declaration cannot bypass them.

## Compare several native states

Use `filter_any_definition(code)` for an editable `choices` port instead of
`equals`. It selects `execute_filter_any` and keeps the same generic JSON
ports, pure behavior and single `run` action. The original factory still
accepts only one scalar. The direct equivalent is:

```python
from plaina.json_filter import filter_any_values

reports = [{"native": {"handle": job, "status": status}} for job, status in [
    ("J1", "running"), ("J2", "succeeded"), ("J3", "accepted"), ("J4", "running")]]
choices = ["accepted", "running", "running", "unknown"]
pending = filter_any_values(reports, ["native", "status"], choices)
assert [row["native"]["handle"] for row in pending] == ["J1", "J3", "J4"]
```

For full reports, connect four [saved JSON readers](saved-outputs.md), each
targeting an exact execution's `evidence` port, to Collect's `items` in that
order. Wire Collect to `input`, supply `["native","status"]` to `path`, and
wire Text through Decode JSON to `choices`. Preview a downstream Projection
at `["native","handle"]` to see the three handles. Run only Filter to retain
the complete records. Edit Text to `["succeeded"]`: preview now shows J2.
After reopening, read the earlier execution's `value` for the original three
reports and inspect its inputs for the original choices and source revisions.

`choices` must be a built-in list of at most 1024 scalars, including repeats.
Each input occurrence matches at most once, using the same exact equality as
`equals`. The combined `{values, path, choices}` request and complete tagged
JSON result each have the limits above. Even `[]` checks every path. A missing
last status fails the whole selection; correct the input and use a new command
ID. An explicit null status is present and matches only a null alternative.

Local success is not native completion. An `unknown` report with a null handle
is kept intact when selected. Filtering neither infers a job nor inspects,
cancels or retries it. Reconcile uncertain effects with the provider separately.

## Verification

`tests/test_json_filter.py` builds the candidate wheel into temporary task-owned
directories, installs it into an isolated target, probes it through `PYTHONPATH`,
and independently compares installed module bytes with the candidate sources.
The behavioral suite must itself run with an isolated installed candidate on
`PYTHONPATH`; a source-tree run is refused. The tests use actual FileStore commands,
SQLite preimages, retained code/state revisions, close/reopen and a filesystem sink.
Run that suite together with `tests/test_workflow_status_set.py`, `tests/test_node_library.py`,
`tests/test_serialization.py` and `tests/test_definitions.py` using `python -B -m
pytest ... -q -p no:cacheprovider`.
