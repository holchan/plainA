# Select an exact range from Text

Use `plaina.text_range.slice_text(value, *, start, count)` to select supplied
text without publishing a capture, searching for a phrase or authoring Python.
The ordinary Range node exposes the same operation to Text, Join, Template and
the node library's `encode_text` consumer.

```python
from plaina.text_range import slice_text

assert slice_text("A🧭é\r\nZ", start=1, count=5) == "🧭é\r\n"
assert slice_text("A🧭é\r\nZ", start=3, count=1) == "́"
assert slice_text("abc", start=2, count=5) == "c"
assert slice_text("abc", start=3, count=1) == ""
```

Offsets and counts use Unicode code points, starting at zero. A supplementary
character such as 🧭 occupies one position. The combining accent in `é` occupies
its own position; Range can select just that accent. These are neither UTF-8 byte
offsets nor grapheme boundaries. Composed `é` and decomposed `é` remain different.
NUL, CR and LF are preserved individually. There is no trimming, normalization,
negative indexing, stride, regex or inference of user-perceived characters.

Selection returns at most `count` consecutive code points, clamping at the actual
text end. Empty text, zero count and a start at or beyond the end return genuine
empty Text **after the complete request passes validation**. A valid enormous
start succeeds empty without conversion to a native index or floating point.

## Wire ordinary resolved inputs

Publish the actual installed `plaina.text_range` module bytes using
`file.reference` and `source.capture`, then pass that capture's Code record to
`range_definition(code)`. Code contains `source`, the exact source `sha256`,
the installed wheel's `artifact_sha256` from `runtime.describe()`, and an
`entrypoint` which the factory replaces with `execute_slice`. The factory detaches
the record and performs no registration, source read or evaluation. Explicit
`definition.put` verifies the retained source and artifact identity; use
`graph.edit` to place and connect it. See [Runtime](runtime.md) and
[node library](node-library.md) for the public command model.

The declaration has empty state, no defaults, pure behavior and no effects:

| Port | Direction | Required tagged Value |
| --- | --- | --- |
| `input` | in | `{"kind":"text","value":"supplied text"}` |
| `start` | in | `{"kind":"json","value":1}`; integer, minimum zero |
| `count` | in | `{"kind":"json","value":5}`; integer, zero through 65536 |
| `value` | out | `{"kind":"text","value":"selected text"}` |
| `run` | in, action | One null-schema action occurrence |

All value ports have cardinality one. Supply selectors through settings, submitted
inputs or ordinary bindings. A state-bearing selector producer declares tagged
JSON integer output schemas **identical** to the corresponding input schemas;
`count` includes `maximum: 65536`, whereas `start` has only `minimum: 0`.
The runtime requires conservative structural schema compatibility. Revise that
producer with `state.compare_set`, supplying its current `expected_revision`.
Range resolves its outputs like any other upstream values; selectors are not
privileged host controls.

For example, wire editable Text `A🧭é\r\nZ` into Range (`start=1`, `count=5`),
then wire `value` to Join's `parts` at order zero. Wire another Text `é\0!` at
order one and set Join's separator to `|`. The joined text is
`🧭é\r\n|é\0!`. Connect it to `encode_text.input`; its exact UTF-8 octets are
`f0 9f a7 ad 65 cc 81 0d 0a 7c c3 a9 00 21`.
Range's output schema also directly matches Template's `pattern` input.

## Preview, retain, read and correct

Publication, placement, wiring, Text/selector edits and repeated
`runtime.evaluate({"node": range_ref, "port": "value"})` do not create
occurrences or activate consumers. Preview creates no source captures. A sink
connected to the original Text or derived value remains untouched.

To retain the current excerpt, explicitly invoke `execution.submit` targeting
Range's `run` port, with a fresh command ID, its current `expected_definition`,
`inputs: {}` for wired/settings inputs, and `parent: null`. Only Range gets an
occurrence. Runtime retains the consumed input Text and selector Observations,
including ordered state, definition and source revisions, and the exact derived
Text. Range itself performs no file access, capture publication or hashing. Its
output inherits original evidence through Runtime; a source capture digest names
the consumed text, not the excerpt. It does not activate Text, Join, a selector
producer or a connected sink.

Read the retained output using
`runtime.read({"kind":"execution_output", "execution": execution_ref,
"port":"value"})`. After Text or selector edits, preview and a fresh explicit
submission reflect current inputs; earlier results and consumed evidence retain
their original meaning. Close and reopen with `open_workspace(workspace_path)`
to read those saved results. Saved-output reads and exact accepted-command replay
do not evaluate Range, create occurrences/captures or write sinks. Reusing that
command ID with different contents returns `command_conflict`; correction requires
a fresh ID.

## Validation and failures

Only built-in strict-Unicode strings and built-in integers are accepted. Booleans,
subclasses and coercion are excluded. `start` must be nonnegative with at most
256 bits; `count` is from zero through 65536. The schema handles ordinary integer
constraints at admission; the leaf additionally bounds the start's bit length.
JSON Schema admits numerically integral JSON floats such as `1.0`; the leaf
still refuses their built-in float type, retaining a failed occurrence when an
explicit request was admitted. Supply actual integer values without coercion.

Supplied and returned Text each fit 65536 strict UTF-8 bytes. The **complete tagged
request** `{"input":Text,"start":JSON_integer,"count":JSON_integer}` and the
emitted tagged Text Value each fit 65536 compact strict-JSON UTF-8 bytes, using
public `Limits(max_bytes=65536, max_depth=16, max_values=16384)`. Envelope bytes,
selectors and JSON escaping count toward that budget. Consequently a 65536-byte
plain string cannot fit the complete request. NUL and quote-heavy text can exceed
the JSON budget even when the raw text fits. Runtime's larger Observation and
execution budgets remain unchanged; provenance metadata is governed by Runtime.

Malformed types/selectors return payload-free `ApiError` code `invalid_command`;
invalid Unicode returns `invalid_utf8`; selector, count, byte or codec resource
excess returns `size_limit`. There is no replacement Unicode, truncated success
or fallback empty value. Invalid unused fields are still rejected when count is
zero or start is beyond the text end.

Missing/wrong tagged inputs and schema-invalid selectors are refused before
admission, without an occurrence. A well-typed request can fit Runtime's budgets
but exceed Range's combined JSON budget: for example, 11000 NULs from Text with
valid integer selectors. An explicit run then retains an accepted **failed**
occurrence, its original input evidence, `size_limit` and null outputs. Reading
that output reports `execution_unsuccessful`. Correct the Text/selector producer
through public commands and submit a fresh ID. Correction and reopen preserve
the earlier failure evidence.

## Candidate verification

Build a wheel into task-owned temporary directories, install it with `pip install
--no-index --no-deps --target <isolated-target> <candidate.whl>`, and put that target
on `PYTHONPATH`. Do not install into a shared dependency environment. The tests
require a non-null installed artifact identity and independently compare the
installed Range, Text and node-library source bytes with the candidate checkout.
From the checkout, using the designated Python interpreter:

```powershell
python -B -m pytest tests/test_text_range.py tests/test_text.py tests/test_text_capture.py tests/test_template_node.py tests/test_node_library.py tests/test_serialization.py tests/test_definitions.py -q -p no:cacheprovider
```

The range suite uses real FileStore/public Runtime publication, SQLite snapshots,
connected filesystem sinks, typed selector edits, accepted failure/correction and
actual close/reopen. Existing consumer suites remain part of the regression check.
