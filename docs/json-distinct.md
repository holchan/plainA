# Stable distinct JSON values

`plaina.json_distinct.distinct_values(values)` accepts a built-in JSON list of
at most 1024 members and returns a detached list containing the first authored
occurrence of each structurally distinct value. Source order is retained.
Objects compare independently of key insertion order; arrays compare in order;
and values compare with strict built-in types (`false`, `0`, and `0.0` are
different). Positive and negative floating zero remain different. A JSON-shaped
reference is ordinary data and is never dereferenced.

The complete input is validated before traversal and the complete result is
validated before return. The operation uses 65536 UTF-8 bytes, 16 container
levels and 16384 value occurrences, in addition to the 1024-member count. It
rejects cycles, subclasses and unsupported values, non-finite numbers, invalid
Unicode, invalid object keys and all aggregate budget overflows. Errors are
`ApiError` records with payload-free messages; a later invalid member still
rejects the request even when an earlier equal member would have been dropped.
Inputs and outputs are detached and caller-owned objects are never mutated.

`distinct_definition(code)` declares the ordinary pure leaf ABI:

* `input`: one generic tagged JSON value;
* `run`: one null action; and
* `value`: one generic tagged JSON value.

The leaf has empty state and no effects. Construction does not publish code,
create an occurrence or execute work. Publish the module source with the normal
FileStore and source-capture commands, pass its retained Code record to
`distinct_definition`, and place it in a composition alongside the existing
Text, Decode JSON and Encode JSON leaves. A typical graph is:

```text
Text -> Decode JSON -> Distinct -> Encode JSON
```

Previewing the value graph is pure. To retain a result, explicitly submit the
Distinct node's `run` action. The execution retains its consumed observation,
upstream definition revisions and output. Editing the Text state changes only
later previews/submissions; the original output remains readable after closing
and reopening the workspace. Replaying the original command ID returns its
saved receipt without reevaluating or activating a connected consumer. Malformed
upstream JSON is rejected by Decode JSON before Distinct admission. An admitted
Distinct failure, such as an invalid later member, is retained as a failed
execution with a payload-free error; correct the input and submit a fresh command
ID while preserving the earlier failed occurrence. The Distinct result is a
subsequence of its already validated input, so its own byte/value budget cannot
grow beyond the input budget. An output budget failure can therefore only arise at
a larger enclosing execution retention budget; correct that budget or the input
and submit a fresh command.
