# Partition Text at one literal boundary

`plaina.text_partition.partition_text(value, separator, *, side="first")` returns
a detached mapping with `before`, `match`, `after` strings and a built-in `found`
boolean. Choose `side="first"` or `side="last"` to select one literal delimiter
start. Earlier or later delimiters remain intact; this is separate from Split.

```python
from plaina.text_partition import partition_text

assert partition_text("name=value=tail", "=") == {
    "before": "name", "match": "=", "after": "value=tail", "found": True}
assert partition_text("name=value=tail", "=", side="last") == {
    "before": "name=value", "match": "=", "after": "tail", "found": True}
```

| Input and separator | Side | before | match | after | found |
| --- | --- | --- | --- | --- | --- |
| `body`, `=` | first | `body` | empty | empty | false |
| `body`, `=` | last | empty | empty | `body` | false |
| empty, `=` | either | empty | empty | empty | false |
| `ababa`, `aba` | first | empty | `aba` | `ba` | true |
| `ababa`, `aba` | last | `ab` | `aba` | empty | true |

Matching is case-sensitive and preserves CRLF, BOM, NUL, combining characters
and supplementary code points exactly. There is no normalization, trimming,
regular expression syntax, file access or implicit conversion. `.*` is a literal
delimiter. Both operands must be built-in strict-Unicode strings; subclasses,
bytes and other types raise `invalid_command`. An empty separator or unsupported
side also raises `invalid_command`. Invalid Unicode raises `invalid_utf8`.
Errors use fixed messages without operand contents or partial results.

## Bounded inputs and outputs

Each Text is bounded to 65536 strict UTF-8 bytes. Before matching, the complete
tagged request below is validated and detached through public serialization
codecs with `Limits(max_bytes=65536, max_depth=16, max_values=16384)`:

```json
{"input":{"kind":"text","value":"name=value=tail"},"separator":{"kind":"text","value":"="}}
```

The same limits apply to the complete output map, including its keys and tags:

```json
{"before":{"kind":"text","value":"name"},"match":{"kind":"text","value":"="},"after":{"kind":"text","value":"value=tail"},"found":{"kind":"json","value":true}}
```

Budgets include JSON punctuation and escaping: NUL costs six JSON bytes and
supplementary characters cost four UTF-8 bytes. A separator that cannot match
is still fully validated. Output framing can exceed the budget even when the
request fits. Budget excess raises `size_limit`; no partial map is returned.
There is no delimiter-count limit: more than 1024 occurrences still select just
one boundary if the byte budgets permit it. Runtime Observation, admission and
retention budgets remain independently enforced.

## Compose typed ports and retain a Run

Capture the installed `plaina.text_partition` module through ordinary FileStore
commands (`file.create`, `source.capture`) and supply its public Code record with
source capture, SHA256, installed artifact SHA256 and entrypoint.
`partition_definition(code, "first")` or `partition_definition(code, "last")`
validates and detaches that Code record, selects `execute_first` or `execute_last`,
and returns an ordinary pure Python leaf declaration. Runtime verifies the source
and artifact pins on explicit `definition.put`. The declaration has empty object
state, empty defaults and `effects=[]`.

| Port | Type and role |
| --- | --- |
| `input`, `separator` | Required single Text inputs, `{"kind":"text","value":string}`. |
| `before`, `match`, `after` | Separate single Text outputs with the existing Text schema. |
| `found` | Single tagged JSON boolean, exactly the numeric comparison output schema. |
| `run` | Single action input with a null schema. |

Wire an editable Text.value to Partition.input and another Text.value to
Partition.separator. Wire Partition.before and Partition.after to the existing
Join.parts input with orders 0 and 1; set Join's separator to `"|"`. For
`name=value=tail`, first previews `name|value=tail`; last previews
`name=value|tail`. For `body`, first previews `body|` and last previews `|body`.
The Text outputs can also feed existing Template Text ports directly.

Use `{"source":{"child":"partition","port":"found"},"equals":true}` as an
ordinary composition action gate to a sink's `run` port. A separate deliberate
parent Run selects the sink only when the current `found` is true. Construction,
publication, wiring, editing and previews create no occurrence or effect.
A value connection alone never runs the sink.

Submit Partition.run deliberately with `execution.submit` to retain all four
output Observations together with consumed Text/state, definition and captured
code revisions. Read each port with `runtime.read({"kind":"execution_output",
"execution": execution_ref, "port": "before"})` (and the other output names).
Changing the Text or separator producer affects new previews and fresh Runs;
the original saved outputs and consumed revisions remain unchanged across close
and reopen. Replaying the original command ID returns its original receipt
without evaluating producers, creating another occurrence or repeating effects.
Use a fresh command ID for a deliberate new Run.

A well-typed empty separator refuses preview. Direct submission can be admitted
and recorded as a failed occurrence with `outputs=null` and `invalid_command`;
an acceptance receipt alone is not success. Inspect execution status. Correct
the separator Text with `state.compare_set` and submit a fresh command to succeed.
The original failed occurrence remains readable after correction and reopen.
See [Runtime](runtime.md), [saved outputs](saved-outputs.md) and [Files](files.md)
for the existing execution and durability boundaries.
