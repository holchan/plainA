# Trim explicitly selected Text edges

Use `plaina.text_trim.trim_text(value, characters, side)` to remove known
surrounding characters before composing a request. Supply every operand
explicitly. `side` is exactly `"left"`, `"right"` or `"both"`.

```python
from plaina.text_trim import trim_text

assert trim_text(" \tAda \r\n", " \t\r\n", "both") == "Ada"
assert trim_text(" \tAda \r\n", " \t\r\n", "left") == "Ada \r\n"
assert trim_text(" \tAda \r\n", " \t\r\n", "right") == " \tAda"
assert trim_text("abXYba", "ab", "both") == "XY"
assert trim_text("aXabYb", "ab", "both") == "XabY"
assert trim_text("abba", "ab", "both") == ""
```

The escapes in these Python literals represent actual tab, CR and LF characters.
`characters` specifies code-point membership, with duplicates permitted. The
standard-library `strip`, `lstrip` or `rstrip` receives that explicit set and
removes only its maximal contiguous edge runs. Selected interior characters stay
unchanged. This does not repeatedly remove a whole prefix/suffix, infer whitespace,
interpret regex, coerce values, fold case or normalize Unicode/newlines. NUL,
punctuation, astral characters and combining marks are literal code points;
precomposed `é` and `e` plus a combining accent remain different.

## Envelopes and limits

`trim_definition(code)` declares a pure leaf with `effects: []`, empty object
state and no defaults. It detaches the caller's Code record and selects
`execute_trim`. Construction performs no reads, registration or evaluation.

| Port | Direction | Envelope |
| --- | --- | --- |
| `input` | Required single value input | `{"kind":"text","value":"abXYba"}` |
| `characters` | Required single value input | `{"kind":"text","value":"ab"}` |
| `side` | Required single value input | `{"kind":"text","value":"both"}` |
| `value` | Single value output | `{"kind":"text","value":"XY"}` |
| `run` | Single action input | Null occurrence |

Tagged Text contains exactly `kind` and `value`, with a built-in string payload.
The schema matches existing Text, Join, Template and `encode_text` consumers.
`execute_trim(context, inputs)` consumes resolved Observations containing `value`
and `sources`; Runtime owns provenance and persistence. Shape is checked again at
consumption without relaxing port compatibility.

All three operands must be built-in strict-Unicode strings, excluding subclasses.
`characters` must contain 1–256 code points; duplicates count toward 256. Every
operand is validated even for empty input or an all-trimmed result. Raw strings
and results have an inclusive 65,536 strict UTF-8 byte bound. Public serialization
with `Limits(max_bytes=65536, max_depth=16, max_values=16384)` checks both the whole
request `{"input":value,"characters":characters,"side":side}` and the complete
tagged result `{"kind":"text","value":result}`, including JSON escaping.
Runtime's separate observation and retained-execution bounds remain unchanged.

For `characters="x", side="both"`, the compact request has 43 bytes of overhead:
65,493 ASCII input bytes fit exactly; 65,494 fail. With `side="right"`, overhead
is 44 bytes. NUL occupies one raw UTF-8 byte but six escaped JSON bytes. The
result is always validated, although a result-only overflow cannot arise from a
valid request: deletion cannot increase escaped text size and the request has
more overhead than the tagged output. Oversized potential outputs are therefore
already refused by whole-request validation.

Fixed payload-free `ApiError` messages use `invalid_command` for wrong types,
subclasses, an empty character set or an invalid side; `invalid_utf8` for malformed
Unicode; and `size_limit` for character-count, UTF-8 or codec budget excess.
There is no truncated or partial result.

## Compose, capture and publish

Use an installed candidate wheel. Retain the actual installed
`plaina.text_trim` source through public `file.reference` and `source.capture`
commands. Read the capture and verify its exact bytes. Supply Code with `source`
pointing to that capture, `sha256` naming the source bytes, and `artifact_sha256`
from `runtime.describe()` (non-null for a wheel). Publish
`trim_definition(code)` through `definition.put`. Wrong source digests and artifact
identities are refused. Retain unchanged `plaina.text` and `plaina.node_library`
source the same way for existing producers and consumers.

Place separate ordinary editable Text producers with these states:

```python
source_state = {"text": " \t北🧭\r\nA \r\n"}
characters_state = {"text": " \t\r\n"}
side_state = {"text": "both"}
suffix_state = {"text": "|done\r\n"}
```

Bind their `value` ports to Trim's `input`, `characters` and `side`. Bind Trim's
`value` and the suffix Text's `value`, in that order, to the existing Join's
`parts`, with an empty separator. Bind Join's `value` to the existing
`node_definition(code, "encode_text")` input. Trim previews `"北🧭\r\nA"`;
Join previews `"北🧭\r\nA|done\r\n"`; encoding previews the literal JSON octets:

```text
[229,140,151,240,159,167,173,13,10,65,124,100,111,110,101,13,10]
```

Construction, publication, placement, wiring, state edits and previews create no
occurrences. A value-connected explicit sink remains inactive. To retain one
deliberate trim, submit `execution.submit` with a fresh command ID,
`target: {"node": trim_instance, "port": "run"}`, the current
`expected_definition` revision, `inputs: {}` for bound values, and `parent: null`.
Only Trim gets an occurrence. A sink write requires its own explicit submission.

## Read, reopen and correct

Read saved `value` using
`runtime.read({"kind":"execution_output", "execution":receipt["refs"]["execution"],
"port":"value"})`. Inspect the execution for `status`, exact output, captured
code closure and ordered consumed Observations. Consumed evidence preserves the
original **untrimmed** text, state/definition revisions and immutable text capture;
executable source captures remain separately pinned in the closure.

Change any ordinary Text producer with public `state.compare_set`, supplying its
current `expected_revision` and full `{"text": ...}` state. A fresh preview sees
the correction. A fresh command ID deliberately retains a new result. Earlier
outputs and consumed evidence survive workspace close/reopen. Reading those saved
outputs or replaying an identical accepted command does not reevaluate Trim or
its upstream producers, create an occurrence or write a sink. Reusing an accepted
ID with changed arguments returns `command_conflict`.

Missing inputs or wrong tags are refused before admission. Admissible strings
such as `side="Both"`, empty `characters`, 257 selected code points, or a request
exceeding the combined escaped budget reach Trim and fail there. Preview reports
a refusal without persistence changes. Deliberate submission can have an accepted
receipt followed by `status: "failed"` and `outputs: null`; acceptance does not
prove transformation success. Saved-output reads then report
`execution_unsuccessful`. Correct that same producer through revision-checked
state editing and submit a fresh ID. Both the failed original and corrected
success remain inspectable after reopening; replaying the failed command returns
its original receipt without another attempt.

See [runtime](runtime.md), [files](files.md) and
[literal replacement](text-replacement.md) for the shared workspace interfaces.
`tests/test_text_trim.py` runs with an isolated candidate wheel on `PYTHONPATH` and
also builds/installs the exact candidate in its own temporary target, checking
source bytes and non-null artifact identity independently.
