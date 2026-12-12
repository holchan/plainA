# Inspect a contiguous Text revision span

Use `plaina.text_change_span.change_span(before, after)` to compare two supplied
Text revisions. It returns one exact replacement, removing the longest common
Unicode code-point prefix first, then the longest common suffix that does not
overlap that prefix in either input. Several disjoint edits become one enclosing
span, including any unchanged text between them. This is a change summary, not a
multi-hunk diff, patch executor or filesystem watcher.

```python
from plaina.text_change_span import change_span

assert change_span("AoldZ", "AnewZ") == {
    "start": 1, "delete_count": 3, "removed": "old", "inserted": "new"}
assert change_span("abc", "abXc") == {
    "start": 2, "delete_count": 0, "removed": "", "inserted": "X"}
assert change_span("abXc", "abc") == {
    "start": 2, "delete_count": 1, "removed": "X", "inserted": ""}
assert change_span("abc", "abc") == {
    "start": 3, "delete_count": 0, "removed": "", "inserted": ""}
assert change_span("", "") == {
    "start": 0, "delete_count": 0, "removed": "", "inserted": ""}
assert change_span("aaaa", "aaa") == {
    "start": 3, "delete_count": 1, "removed": "a", "inserted": ""}
assert change_span("\U0001f9edold\r\n", "\U0001f9ednew\r\n") == {
    "start": 1, "delete_count": 3, "removed": "old", "inserted": "new"}
```

`start` is zero-based and `delete_count` counts original code points. An astral
scalar occupies one position; a combining mark occupies its own position. There
is no normalization, grapheme adjustment or byte-offset conversion. CRLF, lone
CR/LF and NUL remain literal characters. The result always satisfies:

```python
span = change_span(before, after)
start, count = span["start"], span["delete_count"]
assert span["removed"] == before[start:start + count]
assert before[:start] + span["inserted"] + before[start + count:] == after
```

The scan takes linear time and does not allocate an edit matrix.

## Compose and retain an ordinary node

Publish the actual installed `plaina.text_change_span` module bytes through
`file.reference` and `source.capture`. Pass the resulting Code record to
`change_span_definition(code)`. Code includes the retained `source`, source
`sha256` and installed `artifact_sha256` from `runtime.describe()`. The factory
detaches Code and sets `entrypoint` to `execute_change_span`; construction performs
no registration, source read or external invocation. Explicit `definition.put`
verifies the source and artifact, and `graph.edit` places and wires the leaf.
See [Runtime](runtime.md) and [node library](node-library.md) for commands.

The declaration has empty state/defaults, pure behavior and `effects: []`:

| Port | Direction | Required value |
| --- | --- | --- |
| `before` | in | `{"kind":"text","value":"AoldZ"}` |
| `after` | in | `{"kind":"text","value":"AnewZ"}` |
| `value` | out | Generic tagged JSON containing the four span fields |
| `run` | in, action | One null-schema action occurrence |

Each port has cardinality one. Wire two independently editable ordinary Text
nodes into `before` and `after`. Connect `value` to Select's `input` with
`path: {"kind":"json","value":["inserted"]}` to inspect `"new"`, or connect it
to Encode JSON's `input` to compose a literal report. The generic JSON schema
matches both existing consumers without a special adapter.

Editing, connecting and `runtime.evaluate({"node": span_ref, "port": "value"})`
only preview current values. They create no occurrences or captures and do not
activate consumers. To retain the comparison, explicitly submit `execution.submit`
to the leaf's `run` port with a fresh command ID, current `expected_definition`,
`inputs: {}` for wired inputs, and `parent: null`.

Runtime retains both original Text values, their consumed state and definition
revisions, captured leaf code and exact output. Only the requested leaf receives
an occurrence. Edit either Text using revision-checked `state.compare_set` and
submit a fresh command ID to retain another comparison. Earlier evidence remains
unchanged. Read it with `runtime.read({"kind":"execution_output",
"execution": execution_ref, "port":"value"})`, including after closing and
reopening with `open_workspace(workspace_path)`. Reads and exact accepted-command
replay do not call the leaf again. Reusing an ID with changed arguments returns
`command_conflict`.

## Validation and recovery

Only built-in strict-Unicode strings are accepted; subclasses and coercion are
excluded. Both complete tagged inputs are validated together before any scan,
even when they are identical. The combined request is
`{"before":Text,"after":Text}`. That request and the complete tagged JSON output
each use public `Limits(max_bytes=65536, max_depth=16, max_values=16384)`.
Compact strict-UTF-8 JSON envelope bytes and escaping count toward the budget;
for example, two individually admissible strings of 5500 NULs exceed the combined
request budget. The complete output has its own envelope overhead and must also
fit. Runtime's existing Observation, source and execution budgets are unchanged.

Invalid types return payload-free `invalid_command`; invalid Unicode returns
`invalid_utf8`; exceeded serialization bounds return `size_limit`. There is no
truncation, partial result or mutation. Ordinary Observation validation still
checks source records; the leaf neither resolves nor invents provenance.

Missing or schema-invalid inputs are refused before admission without an
occurrence. A schema-admissible request exceeding the leaf budget retains a
**failed** occurrence with original inputs, `size_limit` and no outputs. Reading
that output returns `execution_unsuccessful`. Correct a Text value and submit a
fresh ID. The earlier failed evidence survives correction, replay and reopen.

## Candidate verification

Build a wheel in task-owned scratch directories, install it with `pip install
--no-index --no-deps --target <isolated-target> <candidate.whl>`, and set
`PYTHONPATH` to that target. Do not install the candidate into a shared dependency
cache. From the checkout, with the assigned Python interpreter, run:

```powershell
python -m pytest tests/test_text_change_span.py tests/test_text_range.py -q -p no:cacheprovider
```

The tests require a non-null installed artifact identity and byte equality
between installed source and the candidate checkout. They use real FileStore,
public Runtime commands, canonical SQLite snapshots and close/reopen, with an
independent literal span and compact-JSON budget oracle. Full installed-product
qualification belongs to the exact merged candidate.
