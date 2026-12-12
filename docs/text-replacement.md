# Literal text replacement

Use `plaina.text_replace.replace_text(value, old, new)` to revise supplied text
without interpreting its contents. `old` must be nonempty. Every exact,
nonoverlapping occurrence in the original input is replaced from left to right.
Inserted text is never searched again:

```python
from plaina.text_replace import replace_text

assert replace_text("aaaaa", "aa", "b") == "bba"
assert replace_text("a.b.a", ".", "$$") == "a$$b$$a"
assert replace_text("aba", "a", "aa") == "aabaa"
assert replace_text("banana", "an", "") == "ba"
assert replace_text("name={{person}}\r\n{{person}}", "{{person}}", "Ada") == "name=Ada\r\nAda"
```

Only built-in strings containing Unicode scalar values are accepted. There is no
coercion, regex, case folding, trimming, newline normalization, Unicode
normalization or placeholder expansion. Dollars, braces, NUL, combining marks and
astral characters are literal. Empty input and absent matches preserve exact text;
all three arguments are still validated. An empty `new` removes matches.

## Replace the first N matches

Use `replace_counted(value, old, new, count)` when later markers must stay literal:

```python
from plaina.text_replace import replace_counted

assert replace_counted("aaaaa", "aa", "b", 1) == "baaa"
assert replace_counted("aaaaa", "aa", "b", 2) == "bba"
assert replace_counted("aba", "a", "aa", 1) == "aaba"
assert replace_counted("id={{x}}; next={{x}}", "{{x}}", "Ada", 1) == "id=Ada; next={{x}}"
```

`count` must be a built-in integer from 0 through 1,024; booleans and subclasses
are refused. Only the first `count` original nonoverlapping matches are replaced.
Inserted text is never searched. Zero preserves the input, but all four arguments
and the complete compact request `{"input":value,"old":old,"new":new,"count":count}`
are still validated. More than 1,024 total input matches is allowed when the
requested count and byte budgets fit. The same strict Unicode, individual text,
serialization and tagged-result bounds below apply. Negative or wrong-type counts
are `invalid_command`; counts above 1,024 are `size_limit`. The existing
`replace_text`, `replacement_definition` and `execute_replace` keep their
replace-all contracts.

`counted_replacement_definition(code)` selects `execute_replace_counted` in a
detached Code record. It retains the exact Text input/old/new/value schemas,
pure behavior, empty state/defaults and null `run` action of the all-match node.
Its fourth required value input, `count`, is tagged JSON, for example
`{"kind":"json","value":1}`. The declared schema exactly matches the existing
Text-range count port (integer, minimum 0, maximum 65,536); the tighter operation
limit of 1,024 is checked during transformation. Thus a schema-valid count of
1,025 produces a visible preview refusal or an accepted failed Run, rather than
a partial result. The leaf validates complete public Observations, including
source records. Missing inputs or wrong tags are refused before activation.

Retain and publish the actual source as described below. Place a Text with
`{"text":"id={{x}}; next={{x}}"}`, connect its `value` to counted replacement
`input`, and supply tagged Text `old="{{x}}"`, `new="Ada"` plus tagged JSON
`count=1` through ordinary producers or instance settings. Connect replacement
`value` to `node_definition(code, "encode_text")`. Preview and an explicit Run
return `id=Ada; next={{x}}`; the encoder's exact UTF-8 bytes are
`[105,100,61,65,100,97,59,32,110,101,120,116,61,123,123,120,125,125]`.

Change `count` to tagged JSON 2 using an ordinary `graph.edit` settings edit
(or edit a connected state-backed producer). A fresh preview and new explicit
Run produce `id=Ada; next=Ada`. The original result, consumed inputs, state
revisions, topology and source/artifact pins remain retained. Publication,
placement, wiring, settings/state edits and preview create no occurrences and
do not activate a connected explicit sink.

For correction, a producing Text with empty `old` is schema-valid but fails the
operation. Its explicit Run is accepted and retains `status="failed"` with
`outputs=null`. Correct that Text through `state.compare_set` and submit a fresh
command ID. After closing and reopening the workspace, both the original failure
and the corrected result remain readable. Exact replay returns the original
receipt without evaluating producers or the replacement again; changing any
arguments under that ID returns `command_conflict`.

## Bounds and refusals

Each supplied string and the returned text has an inclusive limit of 65,536
strict UTF-8 bytes. The complete request is the compact strict-JSON object
`{"input": value, "old": old, "new": new}`; its encoded representation must also
fit 65,536 bytes. The complete emitted tagged value
`{"kind":"text","value":result}` has the same limit, including JSON escaping.
Thus the maximum useful string can be smaller than the individual text limit.
Public serialization uses `Limits(max_bytes=65536, max_depth=16,
max_values=16384)`. Runtime observation and cumulative execution budgets still
apply independently and are unchanged.

For replace-all, at most 1,024 actual replacements are allowed. Replacement count, resulting UTF-8
size and escaped tagged-result size are checked before constructing the result.
Excess is refused; no truncated or partial result is returned. Inputs are bounded
before serialization and output allocation.

`ApiError` categories are `invalid_command` for wrong types or an empty needle,
`invalid_utf8` for malformed Unicode, and `size_limit` for resource excess.
Messages are fixed and contain no supplied text. Preview refusals do not create
occurrences. A well-typed input that fails during explicit transformation produces
an accepted receipt followed by a retained `failed` execution with `outputs: null`.
Read the execution status as well as its command receipt.

## Compose Text, replacement and UTF-8

`replacement_definition(code)` declares an ordinary pure Python node with no
effects, empty state and no defaults. It detaches the supplied Code record and
sets its retained entrypoint to `execute_replace`. No runner, registry, dependency
or file publication path is added.

| Port | Direction | Envelope |
| --- | --- | --- |
| `input` | Input | `{"kind":"text","value":"name={{person}}\r\n{{person}}"}` |
| `old` | Input | `{"kind":"text","value":"{{person}}"}` |
| `new` | Input | `{"kind":"text","value":"Ada"}` |
| `value` | Output | `{"kind":"text","value":"name=Ada\r\nAda"}` |
| `run` | Input action | One null occurrence |

All three value inputs are required and have cardinality one. Tagged envelopes
contain exactly `kind` and `value`. Their schema is the existing Text/Join/Template
text schema. Supply them through ordinary bindings, tagged instance settings, or
explicit submitted inputs. Existing Runtime precedence and schema checks apply.
`execute_replace(context, inputs)` consumes resolved Observations, whose `value`
contains the tagged envelope; Runtime owns provenance and retention.

Using an installed wheel, retain the actual `plaina.text_replace` source with
`file.reference` followed by `source.capture`. Read the capture, verify its exact
UTF-8 bytes, and construct Code with `source` naming the capture, `sha256` naming
those bytes, `artifact_sha256` from `runtime.describe()` (non-null for a wheel),
and an entrypoint (overridden by the factory). Publish the returned body using
`definition.put`. A wrong digest or artifact is refused. Retain the unedited
`plaina.text` and `plaina.node_library` sources in the same way for their nodes.

Place a state-bearing Text with
`{"text":"name={{person}}\r\n{{person}}"}`. Here `\r\n` represents actual CRLF
characters in state. Bind Text `value` to replacement `input`; use Text producers
or tagged settings for `old` and `new` as above. Bind replacement `value` to the
existing `node_definition(code, "encode_text")` input. Encoding previews these
literal UTF-8 octets:

```text
[110,97,109,101,61,65,100,97,13,10,65,100,97]
```

Construction, publication, placement and wiring perform no replacement execution.
Repeated previews evaluate current pure values but create no occurrence or sink
effect. Connecting an explicit sink only by value does not activate it. To retain
one deliberate replacement, submit `execution.submit` targeting replacement `run`
with a fresh command ID, its current `expected_definition` revision, `inputs: {}`
for bound inputs and `parent: null`. This creates only the replacement occurrence.
Writing encoded bytes requires a separately authorized command on an existing
explicit sink's action port.

## Retain, read, reopen and correct

Read the saved result with
`runtime.read({"kind":"execution_output", "execution": receipt["refs"]["execution"],
"port":"value"})`. Inspect that execution to see the exact consumed inputs,
ordered state/definition/capture sources, status and output. Its captured closure
pins the original definitions and their retained source bytes. Code-source captures
remain distinct from consumed text captures.

Change upstream Text through `state.compare_set` with its current state revision.
A fresh preview sees the edit; a new command ID retains a new occurrence. Earlier
output and original input/code evidence survive actual workspace close/reopen.
Saved-output reads and exact accepted-command replay perform no replacement
evaluation, create no new occurrence and send nothing to the sink. Reusing that
command ID with different arguments returns `command_conflict`.

Missing inputs and wrong tagged types are refused before admission. To observe a
transformation failure, supply a well-typed empty `old`, or inputs whose output
expansion exceeds the bounds. Preview reports a visible refusal. Submitting
replacement `run` accepts and records that failure with null outputs; it does not
silently retry or activate a downstream sink. Correct the producing Text using
`state.compare_set` and submit a fresh command ID. The corrected result and the
earlier failure evidence both remain available after reopening. Replaying the
failed command returns its original receipt and preserves its failure.

See [runtime](runtime.md), [files](files.md), and
[Text capture](development.md#text-operations) for the existing workspace and
source interfaces. The focused checks in `tests/test_text_replace_counted.py` and
`tests/test_text_replace.py` require an
isolated wheel target on `PYTHONPATH`; they additionally build/install a candidate
into their own temporary target and independently compare installed source bytes.
Run them with the assigned Python interpreter:

```powershell
python -m pytest tests/test_text_replace_counted.py tests/test_text_replace.py -q -p no:cacheprovider
```
