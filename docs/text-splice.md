# Revise a literal Text range

Use `plaina.text_splice.splice_text(value, start, delete_count, replacement)` to
replace a positional range while retaining the exact surrounding text:

```python
from plaina.text_splice import splice_text

assert splice_text("abcdef", 2, 2, "XY") == "abXYef"
assert splice_text("abcdef", 2, 65536, "XY") == "abXY"
assert splice_text("abc", 999, 3, "XY") == "abcXY"
assert splice_text("abc", 1, 0, "XY") == "aXYbc"
assert splice_text("abc", 1, 1, "") == "ac"
assert splice_text("A\U0001f9ede\u0301Z", 1, 1, "X") == "AXe\u0301Z"
```

Positions count Unicode code points from zero. A supplementary character occupies
one position; a combining accent occupies its own position. Deletion clamps to
the end. A start at or beyond the end appends the replacement exactly once, even
for an enormous valid start. Zero deletion inserts; empty replacement deletes.
CR, LF and NUL remain exact. Splice performs no normalization, trimming, substring
search, regex, template expansion or recursive interpretation. It operates on
literal Text, separately from global replacement and JSON array splicing.

## Apply a reviewed change to a request

Use `apply_change_span` instead of the clamping operation when the old passage
must still match. The guard compares only the selected code points. It neither
searches for another match nor checks the identity of the whole document.

```python
from plaina.text_splice import apply_change_span

span = {"start": 6, "delete_count": 1, "removed": "1", "inserted": "2"}
assert apply_change_span("Send v1 now", span) == "Send v2 now"
assert apply_change_span("Send v1 later", span) == "Send v2 later"
```

Publish `guarded_splice_definition(code)` with the same module pins as Splice.
Its `execute_guarded_splice` entrypoint is pure, with no effects, defaults or
state fields. It takes one Text `input` and one generic JSON `span`, produces
Text `value`, and has the same null `run` action as Splice.

1. Run [Change Span](text-change-span.md) on `Send v1 now` and `Send v2 now`.
   Point a [saved JSON reader](saved-outputs.md) at that execution: set `request`
   to `{"kind":"json","value":{"execution":<execution_ref>,"port":"value"}}`.
   Wire its `value` to `span`. Editing the original drafts cannot change this record.
2. Wire [retained Text](capture-nodes.md) `value` to `input` and the guard's
   `value` to `in.text` on an [external operation](external-nodes.md). With a
   `Send v9 now` capture, preview returns `conflict` (HTTP 409). A deliberate
   guard run retains the failed edit and its inputs with no output. Submitting
   the connected operation while stale fails before provider invocation.
3. Select a capture of `Send v1 now` on the Text reader. Preview shows `Send v2 now`.
   Run the guard with a fresh ID to retain this proposal separately. Neither
   preview nor retention sends it. Explicitly submit the connected operation in
   a host with its capability bound. This current wire checks the inputs again
   at submission; it does not freeze the preview. Inspect the consumed request
   and earlier executions after reopening. Replaying the identical accepted
   command returns its receipt without another call. No capture is rewritten.

The record requires exactly the four fields shown. The same strict selector
and Unicode limits apply; `len(removed)` must equal `delete_count` or the record
is `invalid_command`. A range extending beyond the input or differing from
`removed` returns `conflict`. An empty removal permits insertion at any existing
boundary, including the end, but cannot check surrounding context. The complete
tagged `input` and `span` together (including `removed` and `inserted`) must fit
the 64 KiB request budget before comparison. The result uses Splice's raw and
tagged output checks. The two operations have separate request envelopes.

## Publish and wire an ordinary leaf

Capture the actual installed `plaina.text_splice` module using public
`file.reference` and `source.capture` commands. Pass its Code record to
`splice_definition(code)`: `source` is the retained capture, `sha256` hashes the
exact module bytes, and `artifact_sha256` comes from `runtime.describe()`.
The factory detaches Code and the declaration, replaces `entrypoint` with
`execute_splice`, and performs no registration or evaluation. This single-operation
factory takes only Code; it has no operation selector. Explicit `definition.put`
verifies the source and artifact pins. Place and connect it using `graph.edit`.
See [Runtime](runtime.md) and [node library](node-library.md).

Splice has pure behavior, `effects: []`, empty object state and no defaults.
All value ports are required and have cardinality one:

| Port | Direction | Tagged Value schema |
| --- | --- | --- |
| `input` | in | Text: `{"kind":"text","value":"abcdef"}` |
| `start` | in | JSON integer, minimum zero |
| `delete_count` | in | JSON integer, zero through 65536 |
| `replacement` | in | Text: `{"kind":"text","value":"XY"}` |
| `value` | out | Text: `{"kind":"text","value":"abXYef"}` |
| `run` | in, action | One null-schema action occurrence |

Every value envelope requires exactly `kind` and `value`. Text payloads use
`{"type":"string"}`. Selector envelopes use `kind: "json"` and payload
`{"type":"integer","minimum":0}`; `delete_count` additionally declares
`"maximum":65536`. Ordinary scalar producers must declare those same schemas
for structural wire compatibility. Text producers supply both Text inputs.
Splice's output directly matches Template's `pattern` and Encode Text's `input`.

For example, wire Text `abcdef`, scalar selectors 2 and 2, and replacement Text
`XY` into Splice; connect its `value` to Encode Text. Preview yields `abXYef` and
UTF-8 octets `[97,98,88,89,101,102]`. Revise producer state with
`state.compare_set`, supplying its current `expected_revision`; new previews
use the current values.

Publication, wiring, editing and preview through `runtime.evaluate` create no
occurrences or source captures and activate no attached consumers. To retain a
revision, explicitly invoke `execution.submit` with a fresh command ID, Splice's
`run` target, its current `expected_definition`, `inputs: {}` for wired inputs,
and `parent: null`. Only Splice receives an occurrence. Runtime retains the exact
consumed Observations, state/definition revisions, source captures and output;
the leaf itself performs no I/O or publication.

Read retained output through `runtime.read({"kind":"execution_output",
"execution":execution_ref,"port":"value"})`. Change the replacement or position
and submit a fresh ID to retain a second revision. Earlier output and evidence
survive producer edits and actual workspace close/reopen. Reading saved output
and replaying an identical command do not reevaluate Splice or activate consumers.
Changed arguments under the old ID return `command_conflict`.

## Bounds and failures

Text and replacement must be built-in strict-Unicode strings. Selectors must be
nonnegative built-in integers: `start` has at most 256 bits and `delete_count`
is at most 65536. Booleans, subclasses, coercion, cycles, unsupported payload
families and nonfinite numbers are refused. Even unused or fully deleted text
and later replacement data are validated before transformation.

The complete combined tagged request
`{"input":Text,"start":JSON_integer,"delete_count":JSON_integer,"replacement":Text}`
is validated and detached with public serialization
`Limits(max_bytes=65536,max_depth=16,max_values=16384)`. Raw Text UTF-8 and the
complete tagged output use the same byte budget. Compact JSON escaping, envelope
bytes and selector digits count. Both raw and escaped output sizes are checked
before joining the result. There is no partial prefix/suffix output or truncation.
Since Splice inserts once, its output text cannot exceed the combined source and
replacement text; the larger combined request envelope makes its byte bound
stricter than the output bound. Runtime's own budgets and persistence validation
remain unchanged; Runtime owns provenance metadata validation.

Direct failures use payload-free `ApiError` codes: `invalid_command` for malformed
payloads/selectors, `invalid_utf8` for invalid Unicode, and `size_limit` for selector
or serialization resource excess. Missing inputs, wrong tags and schema-invalid
selectors are refused before Runtime admission. JSON Schema permits integral
floats such as `1.0`; strict leaf validation still refuses them after admission.

A well-typed insertion can fit Runtime's budgets yet exceed Splice's combined
64 KiB bound: source Text of 32000 ASCII characters and replacement Text of 34000
characters is one example. Preview returns `size_limit`. An explicit run retains
an accepted failed occurrence, original consumed evidence, the error and null
outputs. Reading it returns `execution_unsuccessful`. Correct the producer and
submit a fresh command ID. The earlier failure survives correction and reopen.

## Candidate verification

Build a candidate wheel and install it with `pip install --no-index --no-deps
--target <isolated-target> <candidate.whl>`. Set `PYTHONPATH` to that target; do not
install into a shared dependency environment. From the checkout, using the
designated Python interpreter:

```powershell
python -B -m pytest tests/test_text_splice.py tests/test_guarded_request_span.py -q -p no:cacheprovider
```

The tests require installed artifact identity and compare installed module bytes
against the candidate. Reopened source captures must retain those exact bytes and
their SHA-256, including LF or CRLF line endings without newline translation.
They exercise real FileStore captures, public Runtime
publication, independent SQLite readback, wired producers and Encode Text, an idle
filesystem sink, exact retained evidence, replay, failure/correction, close/reopen,
and real source/artifact mismatch refusals.
The guarded workflow uses an installed loopback host for preview and a separately
opened workspace with an injected protocol fixture for submission, not a live provider.
