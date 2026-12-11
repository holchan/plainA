# Convert line endings

Use Convert Line Endings to prepare captured or authored Text for an explicit
interchange convention. Wire editable Text `value` to `input`, another editable
Text containing exactly `LF`, `CRLF` or `CR` to `target`, and the converter's
`value` to the existing UTF-8 encoder's `input`:

```text
Text (editable content) ──input──> Convert ──value──> Encode UTF-8
Text (LF / CRLF / CR) ──target───> Convert
```

These are ordinary pure nodes. The converter has no effects, settings defaults
or mutable state. Its required single-value inputs and output use the existing
tagged Text schema; `run` is a single null action. Decode JSON is unnecessary
because both operands are literal Text, rather than serialized collections.

For input `"a\r\nb\rc\n\r\n"`, `LF` produces `"a\nb\nc\n\n"`;
the encoder preview is `[97,10,98,10,99,10,10]`. `CRLF` produces
`"a\r\nb\r\nc\r\n\r\n"`, and `CR` produces `"a\rb\rc\r\r"`.
The quoted forms here show actual CR/LF characters using escapes. CRLF counts
as one terminator; every remaining CR or LF counts as one. Empty lines and
trailing terminators remain. Empty input stays empty, and text without a final
terminator gets none. NUL, U+0085, U+2028, U+2029, combining characters and all
other code points are literal content. There is no platform default, trimming,
Unicode normalization or case folding. Repeating the same conversion is
idempotent.

## Retain originals and revisions

Publish `line_endings_definition(code)` with `definition.put`, using a Code record
whose FileStore capture contains the actual `plaina.text_line_endings` module
bytes, SHA-256, and installed wheel artifact hash. Publish the existing Text and
`node_definition(code, "encode_text")` definitions from their own module captures.
Place and wire instances through `graph.edit`. See [Runtime](runtime.md) and
[Files](files.md) for these public commands and capture ownership.

Construction, wiring, state editing and preview create no execution. Deliberately
submit `execution.submit` to the converter's `run` port to retain the current
input and target, their original Text captures, state and definition revisions,
and the converted result. Read `execution_output` for that occurrence. Change
the upstream Text via `state.compare_set` with its current revision, then submit
a fresh command ID to capture the revised result.

The installed-candidate test first retains the mixed-input LF result above. It
then edits the source to `"revised\r\n\u0000\u2028\rfinal"` and target to
`CRLF`, and retains `"revised\r\n\u0000\u2028\r\nfinal"`. After closing and
reopening the workspace, both results, inputs and revisions are unchanged.
Replaying either exact accepted command returns its original receipt without
evaluating leaves again.

## Limits and recovery

`convert_line_endings(value, target)` accepts built-in strict-Unicode strings and
returns a string. Its complete request is `{"input": value, "target": target}`.
`execute_convert(context, inputs)` accepts Runtime observations and validates the
entire observation map, including provenance data. Both boundaries use public
serialization limits of 65,536 bytes, depth 16 and 16,384 value occurrences. The
complete output map `{"value":{"kind":"text","value": result}}` uses the same
limits. Existing Runtime cumulative retention and execution budgets still apply.

UTF-8 length and escaped JSON output length are checked before allocating CRLF
expansion. For example, 16,375 lone LF characters converted to CRLF produce
32,750 UTF-8 bytes and an output map of exactly 65,536 JSON bytes. Appending one
ASCII character exceeds that output limit. JSON escaping of NUL, quotes and
backslashes also counts; a UTF-8 string that fits alone can still be refused.

Unsupported types, subclasses, cycles and nonfinite numbers are rejected with
`invalid_command`, invalid Unicode with `invalid_utf8`, resource excess with
`size_limit`, and an unknown convention with `invalid_selection`. Messages are
fixed and contain no operand payload. Even an empty input validates the target.

A well-tagged target such as `lf` previews an `invalid_selection` error. An
explicit run is accepted and retains a failed occurrence with no output. Correct
the target to `LF`, `CRLF` or `CR` and submit a new command ID; the failure remains
inspectable after reopening. Missing ports or wrong tags are refused before
admission and create no occurrence (`missing_port` or `invalid_command` from
Runtime). Reusing an accepted command ID replays its receipt; it does not retry
with edited data.

## Verification

Build the candidate wheel from an owned source copy with the declared setuptools
backend. Install it with `pip install --no-index --no-deps --no-compile --target
<isolated-target> <wheel>` using the configured dependency interpreter, then set
`PYTHONPATH` to that target and run from the checkout:

```text
python -m pytest tests/test_text_line_endings.py -q
```

The tests require an actual installed wheel, check its SHA-256 against the
installation receipt and Runtime artifact identity, and compare installed module
bytes with both the wheel and candidate source. They use real FileStore captures,
SQLite, publication, graph editing, previews and reopened execution evidence.
They do not install into the shared dependency environment.

Configured product verification may instead install the wheel into a fresh
virtual environment and run that environment's Python. Both isolated layouts
are supported. The fixture excludes source imports, the checkout's `.venv`
(including its resolved shared-cache destination), and the base interpreter.
It permits a private virtual environment's site-packages beneath `sys.prefix`;
that prefix alone does not identify the shared dependency cache. Wheel hash,
installed module bytes and Runtime artifact identity checks apply in both layouts.
