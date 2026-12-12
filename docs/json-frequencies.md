# Count complete JSON values

`plaina.json_frequencies.frequencies(values)` accepts a built-in JSON list of at
most 1024 members. It returns ordinary JSON rows, each exactly
`{"value": first_representative, "count": positive_integer}`, in the order each
distinct value first appeared. Empty input returns `[]`.

```python
from plaina.json_frequencies import frequencies

assert frequencies(["queued", "done", "queued"]) == [
    {"value": "queued", "count": 2},
    {"value": "done", "count": 1},
]
```

This counts complete values, including objects and arrays. It does not group
records by a field. Objects compare without key insertion order, while their
first representative keeps its authored order. Arrays compare in order. Scalar
types stay distinct: `1`, `1.0` and `true` occupy separate rows; `-0.0` and `0.0`
also differ. These are the same structural semantics as
[Distinct](json-distinct.md). A JSON-shaped reference remains ordinary data.

The entire input is validated before counting, including later nested members
after repetitions. Nested aliases are detached; neither counting nor editing the
returned rows mutates the caller's values. Each complete **tagged** input and
output (`{"kind":"json","value":...}`) uses public serialization limits of
65536 UTF-8 bytes, 16 container levels and 16384 value occurrences. The envelope,
object keys and row fields all consume these budgets. Row expansion can exceed
any output budget even when the input fits; no partial rows are returned.

Errors are payload-free `ApiError` records: `invalid_command` for non-list input,
cycles, subclasses, non-finite numbers or other unsupported JSON data;
`invalid_utf8` for invalid Unicode; and `size_limit` for resource excess. Reduce
the supplied list or nested contents when a budget is exceeded.

## Compose and retain a report

`frequencies_definition(code)` declares a pure leaf with no effects, empty object
state and defaults, one generic tagged JSON `input`, one generic tagged JSON
`value` output, and a one/null-schema `run` action. Its retained entrypoint is
`execute_frequencies`. Construction performs no publication or execution.

From an installed candidate, publish its actual source through ordinary Runtime
FileStore commands. Here `runtime` is an open workspace, `owner` is an existing
composition Ref, and the caller's `command` helper invokes the supplied operation
with a fresh command ID and checks an accepted receipt:

```python
import hashlib
from pathlib import Path
from plaina import json_frequencies

source = Path(json_frequencies.__file__).read_bytes()
file = command("file.create", {
    "owner": owner, "relative_path": "json_frequencies.py",
    "content": source.decode("utf-8"), "encoding": "utf-8", "immutable": True,
})["refs"]["file"]
capture = command("source.capture", {"file": file})["refs"]["capture"]
code = {
    "source": capture, "sha256": hashlib.sha256(source).hexdigest(),
    "artifact_sha256": runtime.describe()["artifact_sha256"],
    "entrypoint": "execute_frequencies",
}
definition = command("definition.put", {
    "body": json_frequencies.frequencies_definition(code),
})["refs"]["definition"]
```

Use `graph.edit` to place and connect the ordinary definitions:

```text
Text -> Decode JSON -> Frequencies -> Sort -> Encode JSON
                                      |
                                      +--> Select
```

Text starts with `["queued","done","queued"]`. Configure the existing
[Sort](json-sorting.md) node with settings
`{"path":{"kind":"json","value":["count"]},
"descending":{"kind":"json","value":true}}`. Its descending order retains
ties. Encode produces
`[{"count":2,"value":"queued"},{"count":1,"value":"done"}]` (Runtime canonicalizes
object keys; the first-occurrence row order is unchanged).
An optional Select with tagged path `[0,"value"]` reads the most frequent value,
`"queued"`. These nodes use ordinary value bindings, not a separate reporting
workflow. Previewing, editing and connecting create no execution.

To retain the Frequencies result, submit its `run` explicitly. With the placed
instance Ref in `node` and the published definition Ref above:

```python
request = {
    "id": "retain-frequencies", "op": "execution.submit",
    "args": {"target": {"node": node, "port": "run"},
             "expected_definition": runtime.inspect(definition)["revision"],
             "inputs": {}, "parent": None},
}
receipt = runtime.invoke(request)
output_request = {"kind": "execution_output",
                  "execution": receipt["refs"]["execution"], "port": "value"}
saved = runtime.read(output_request)
```

Check both receipt acceptance and the execution's inspected `status`: acceptance
can retain a failed occurrence. Success preserves the consumed input, code and
definition revisions, producer Text state revision and result. Editing Text via
`state.compare_set` changes new evaluations; the saved result remains unchanged.
After closing and reopening the workspace, `runtime.read(output_request)` returns
the saved observation and `runtime.invoke(request)` returns the original receipt
without evaluating the current Text or activating connected consumers.

## Recover from a refused input

For example, Text containing `"queued"` is valid JSON but not a list. Decode
succeeds, and an explicit Frequencies submission retains a failed execution with
`invalid_command` and no output. Reading that output returns
`execution_unsuccessful`. Correct Text to `["queued","done","queued"]` with the
ordinary state compare-and-set command, then submit the same target with a **new**
command ID. The new occurrence succeeds. Replaying the original command continues
to return the original failure receipt across reopen; it never converts the old
failure into success. Output-growth refusals follow the same correction and fresh
submission path. Malformed JSON text instead fails in Decode before Frequencies
admission. See [Runtime](runtime.md) for command replay and retention boundaries.
