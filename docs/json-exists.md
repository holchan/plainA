# Check whether a literal JSON path exists

`plaina.json_exists.path_exists(value, path)` answers whether the complete path
is present in one JSON value. It returns a built-in boolean. A present null,
false, zero, empty string, empty array or empty object all count as present;
absence is false and never becomes null.

Path strings address exact object keys. Nonnegative integers address array
indices. For example, `['records', 0, 'a.b/c']` traverses those three literal
segments; dots and slashes have no special meaning. Empty keys, `__proto__`,
and Unicode keys are ordinary names. An empty path returns true because the
root value is present. A missing key, out-of-range index or wrong container at
any step returns false.

```python
from plaina.json_exists import path_exists

document = {"records": [{"a.b/c": None}], "enabled": False}
assert path_exists(document, ["records", 0, "a.b/c"]) is True
assert path_exists(document, ["enabled"]) is True
assert path_exists(document, ["records", 1]) is False
```

`value` must be a complete built-in JSON value and `path` a built-in list of at
most 32 built-in strings or nonnegative built-in integers. Booleans are not
indices. The complete combined request is validated before traversal, even when
an earlier path segment is absent. Subclasses, cycles, nonfinite numbers,
unsupported values, invalid Unicode and resource excess are refused with a
payload-free `ApiError`. Validation uses limits of 65536 UTF-8 bytes, 16
container levels and 16384 value occurrences including the request wrapper and
path. Unsupported path segments use `invalid_command`, Unicode uses
`invalid_utf8`, and resource excess uses `size_limit`.

## Use the pure node

Capture the actual `plaina.json_exists` source with the workspace's source
store and pass its source reference, SHA256 and installed artifact identity to
`existence_definition(code)`. The declaration is detached and names
`execute_exists`; Runtime continues to validate retained source and revisions.
It declares required generic tagged JSON `input` and `path` values, an empty
pure state, no effects and a tagged JSON boolean `value` output. Its action
input is `run`. Constructing a declaration does not publish or execute it.

Connect editable Text to `decode_json`, the decoded value to Exists, and the
Exists result to `encode_json`. Path is an ordinary tagged JSON value, for
example `{"kind":"json","value":["records",0,"a.b/c"]}`. The result of
encoding is JSON text, `true` or `false`; that text can feed the Runtime's
existing string equality gate. The gate observes the boolean through this
encoding while the Exists output remains a tagged JSON boolean.

Evaluating the composition is a pure preview and creates no execution. Submit
explicitly to the Exists node's `run` action to retain the exact consumed input
observations and output. Accepted command replay and output reads return the
persisted occurrence without reevaluating the node; later Text state or
definition revisions affect fresh commands only.

## Report missing required paths

`plaina.json_exists.missing_paths(value, paths)` returns the absent paths from
an explicit checklist, in caller order, including duplicates. It checks presence
only; it does not interpret a schema or validate field contents. An empty path
addresses the present root, and an empty checklist returns `[]`.

```python
from plaina.json_exists import missing_paths

document = {"items": [{"ready": False, "note": None}]}
paths = [[], ["items", 0, "ready"], ["items", 0, "note"],
         ["items", 1], ["items", 0, "absent"], ["items", 1]]
assert missing_paths(document, paths) == [
    ["items", 1], ["items", 0, "absent"], ["items", 1]]
```

`paths` must be an exact built-in list of at most 128 exact built-in path
lists, each with at most 32 segments. Segments must be built-in Unicode strings
or nonnegative built-in integers of at most 256 bits. Booleans and subclasses
are rejected. The same literal key, container and presence semantics described
above apply. Each returned path is detached from the caller and from every
other returned path, even when checklist entries share a list.

Every path and the entire combined `{"value": value, "paths": paths}` request
are validated before checking presence, including unused input fields and later
paths after an earlier absence. Both that request and the complete tagged
`{"kind": "json", "value": [...]}` output must fit the public codec limits:
65536 UTF-8 bytes, 16 container levels and 16384 value occurrences. Wrapper
objects, keys and checklist containers count toward those limits. Malformed
values or paths raise payload-free `invalid_command`; invalid Unicode raises
`invalid_utf8`; count, depth, byte and integer-segment excess raises `size_limit`.
Correct the input or reduce the request before submitting a fresh command.

Publish a retained capture of the actual module bytes through `file.create`,
`source.capture` and `definition.put` using `required_paths_definition(code)`.
It names `execute_required_paths` and declares generic tagged JSON `input` and
`paths` value inputs, a one/null `run` action, a tagged JSON array `value`
output, empty state, pure execution and no effects. Runtime budgets are
unchanged. The output uses the generic tagged JSON port schema to connect to
existing collection nodes; this operation always produces an array. No producer
is played implicitly.

Connect editable Text through existing `decode_json` to `input`; another Text
and decoder can supply the checklist to `paths`. Connect the report to existing
`length` for decisions or `encode_json` for JSON text. Preview creates no
occurrence or persisted report. Submit `run` deliberately to retain exact input
and checklist observations, their consumed state and definition revisions, and
the report. Correcting a field in Text changes the next report while the old
report remains readable after reopen. An admissible malformed checklist retains
a failed execution with null outputs; correct that same Text with
`state.compare_set` and submit a fresh command identity. Accepted replay returns
the original success or failure without executing the leaf again.
