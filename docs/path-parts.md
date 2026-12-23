# Inspect native path components

Use `plaina.path_parts.path_parts(path)` to inspect supplied native path Text.
The result is an ordinary JSON object with exactly `drive`, `directory`, `name`,
`stem`, `suffix` and `is_absolute`. The first five are strings; the last is a
boolean. Empty Text returns five empty strings and false. Relative paths are valid.

The operation uses the host's `os.path.splitdrive(path)`, `os.path.split(path)`,
`os.path.splitext(name)` and `os.path.isabs(path)`. Directory includes any drive;
suffix is only the final extension, including its dot. For example, on Windows:

```python
from plaina.path_parts import path_parts

assert path_parts(r"C:\inputs\report.tar.gz") == {
    "drive": "C:", "directory": r"C:\inputs", "name": "report.tar.gz",
    "stem": "report.tar", "suffix": ".gz", "is_absolute": True,
}
```

On POSIX, `/inputs/report.tar.gz` has the same filename components, empty drive
and directory `/inputs`. On both platforms, `notes/.env` has directory `notes`,
name and stem `.env`, empty suffix and drive, and false `is_absolute`. A trailing
separator leaves an empty name, stem and suffix. Native roots, drive-relative
paths and UNC paths follow the running Python platform's lexical rules; this
does not reinterpret Windows syntax on POSIX or promise filesystem validity.

No filesystem access occurs. A missing path works the same as an existing one.
No normalization, working-directory resolution, variable or tilde expansion,
link following, metadata reads, file opening or File registration occurs.
Literal `..`, `$HOME`, `%TEMP%`, spaces, case and Unicode spelling survive in
their components. Use separate File operations deliberately when access is wanted.

## Compose and retain

Publish the actual installed `path_parts.py` bytes through `file.create` and
`source.capture`. Pass the capture Ref, the bytes' SHA-256, a non-null installed
`runtime.describe()["artifact_sha256"]` and an entrypoint string as the Code
record to `path_parts_definition(code)`. The constructor validates and detaches
Code and selects `execute_parts`; `definition.put` checks source and artifact pins.
Construction and import perform no product I/O or registration.

Place and wire ordinary nodes using revision-checked `graph.edit`:

```text
Editable Text -> Parts(path) -> Select(input) -> Encode JSON(input)
                               path = {"kind":"json","value":["suffix"]}
```

Set Text state to `{"text":"C:\\inputs\\report.tar.gz"}` on Windows or
`{"text":"/inputs/report.tar.gz"}` on POSIX. Parts consumes one required tagged
Text `path` and emits one generic tagged JSON `value`. Its declaration has pure
behavior, `effects=[]`, empty defaults and empty object state, plus a single
null-schema `run` action. It uses the existing Text and generic JSON schemas
without changing Runtime wire compatibility. Trusted Python is not a sandbox.

Preview with `runtime.evaluate({"node": parts_node, "port": "value"})` to see all
six fields. Preview Encode JSON to see the literal JSON string `".gz"`, including
the quotes. Placement, wiring, edits and previews create no execution occurrences
and do not activate explicit downstream effects.

Retain the full decomposition before editing Text:

```python
args = {
    "target": {"node": parts_node, "port": "run"},
    "expected_definition": parts_definition_revision,
    "inputs": {}, "parent": None,
}
receipt = runtime.invoke({"id": "path-report-1", "op": "execution.submit", "args": args})
# Check receipt.error, then inspect the execution's separate status.
execution_ref = receipt["refs"]["execution"]
execution = runtime.inspect(execution_ref)["body"]
saved = runtime.read({"kind": "execution_output", "execution": execution_ref, "port": "value"})
```

One deliberate Run captures exact consumed Text, source/state/definition
revisions, code/topology and complete output. Select does not remove fields
from Parts' retained result. Edit Text with `state.compare_set` and its current
`expected_revision`, preview the new parts, then submit a fresh command ID to
retain the new result. Closing and reopening the workspace preserves both
outcomes and original revisions. Reading retained output or replaying the exact
command returns original evidence without reevaluating any leaf. Changed
arguments under an old ID return `command_conflict`.

## Limits and recovery

Text must be a built-in string of at most 4096 code points and 16384 strict UTF-8
bytes. NUL is refused. Subclasses, unsupported types, malformed tags or Source
records and NUL return payload-free `ApiError` `invalid_command`. Invalid Unicode
returns `invalid_utf8`; codec byte, depth, value-count or numeric conversion
excess returns `size_limit`. No partial result is returned.

The combined direct tagged request, complete input Observations (including
every Source record), and complete output port map are validated and detached
with public serialization `Limits(max_bytes=65536, max_depth=16, max_values=16384)`.
JSON escaping and envelope bytes count. Boolean values cannot substitute for
integer Source selection bounds. Runtime's own budgets remain unchanged.

A Text containing NUL is schema-valid, so a deliberate Run is admitted and
retains a failed occurrence with null outputs and an `invalid_command` error.
Correct Text using `state.compare_set` and Run with a fresh command ID. The
successful correction and the original failed inputs/error survive reopen;
reading a failed output returns `execution_unsuccessful`. Editing or previewing
alone neither admits a failure nor erases earlier evidence. See [Runtime](runtime.md)
and [Files](files.md) for persistence and source-capture boundaries.

For focused verification, build a wheel and install it into an owned temporary
target as described in [Development](development.md). Set `PYTHONPATH` to that
target and run `python -B -m pytest tests/test_path_parts.py -q -p no:cacheprovider`.
The tests require matching installed bytes and artifact identity, exercise real
SQLite/FileStore commands and verify retained reads and replay without evaluation.
