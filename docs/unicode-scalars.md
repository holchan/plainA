# Inspect and construct Unicode scalars

Use scalar arrays to inspect an exact message or construct literal Text by code
point. These nodes operate on Unicode scalar values, rather than encoded bytes
or grapheme clusters:

```text
Text -> Scalar encode -> Select(path=[1]) -> Encode JSON
Text("[65,129517,101,769,13,10]") -> Decode JSON -> Scalar decode -> Join
```

With Text `"A\U0001f9ede\u0301\r\n"`, Scalar encode produces
`[65,129517,101,769,13,10]`. The first composition produces Text `"129517"`;
the second restores the exact original message, including its actual CRLF.
Empty Text and `[]` convert to one another. `[0,65279,1114111]` produces
`"\0\ufeff\U0010ffff"` and encodes back unchanged. Combining marks, NUL, BOM,
and individual CR and LF are preserved. Neither direction normalizes text,
strips a BOM, segments graphemes, or interprets escape sequences in Text.

```python
from plaina.unicode_scalars import text_to_scalars, scalars_to_text

assert text_to_scalars("A\U0001f9ede\u0301\r\n") == [65, 129517, 101, 769, 13, 10]
assert scalars_to_text([65, 129517, 101, 769, 13, 10]) == "A\U0001f9ede\u0301\r\n"
```

`text_to_scalars(text)` accepts a built-in string. `scalars_to_text(values)`
accepts a built-in list of built-in integers in `0..0x10FFFF`, excluding
`0xD800..0xDFFF`. Booleans, floats, subclasses and coercible objects are refused.
Every member is validated before constructing any output: `[65,55296]`,
`[65,1114112]` and `[65,true]` (JSON) refuse the complete result.

Both directions permit at most 4096 scalars, inclusively. Complete tagged input
maps (`{"input":{"kind":...,"value":...}}`) and output maps
(`{"value":{"kind":...,"value":...}}`) pass strict serialization with
`Limits(max_bytes=65536,max_depth=16,max_values=16384)`. JSON syntax, escaped
characters and object keys count, including data that cannot become the result.
Valid scalar sequences fit these serialization budgets at the scalar-count
limit. Invalid families are still checked for complete-envelope excess and
invalid Unicode before refusal. Complete input Observations and source records
also pass the unchanged Runtime bounds (1 MiB, depth 64); provenance is validated
as data and never dereferenced. Results and declarations are detached.

Failures raise payload-free `ApiError`: invalid Unicode uses `invalid_utf8`,
wrong families or invalid scalar integers use `invalid_command`, and resource
excess uses `size_limit`. No partial result is returned. Correct the input and
try a fresh explicit Run; the previous result or failure remains original evidence.

## Retained nodes

Capture installed `plaina/unicode_scalars.py` with public `file.reference` and
`source.capture` commands. Pass its Code record (capture reference, SHA256,
installed artifact SHA256 and entrypoint) to `scalar_definition(code, "encode")`
or `scalar_definition(code, "decode")`. The factory selects `execute_encode`
or `execute_decode` and performs no I/O or publication. Publish with
`definition.put` and place/connect with `graph.edit`; Runtime verifies the
retained source and artifact.

Each declaration has empty state/defaults, pure behavior and `effects=[]`, one
required single value `input`, one single `value` output, and one null-schema
`run` action. Encode consumes the existing exact Text schema and produces generic
tagged JSON; decode consumes generic tagged JSON and produces exact Text. This
supports existing Select, Encode JSON and Text consumers without schema adapters.
The ordinary Python ABI receives input Observations with `value` and `sources`.
Opaque references remain data; the codec never reads their targets.

Construction, wiring, state edits and previews create no occurrences. An explicit
`execution.submit` to `run` creates one occurrence for the target, retaining complete
consumed inputs and their state/definition/code revisions. Pure dependencies are
evaluated without creating their own occurrences. Missing or wrong tagged inputs
are refused before admission. A schema-valid JSON input with invalid scalar
members, or leaf-budget excess, instead retains an admitted failed occurrence
with null outputs. Read saved output through `execution_output`. Correct producers
with `state.compare_set` and submit a fresh command ID to retain a correction.
Older outputs and failures survive correction and workspace close/reopen.
Replaying the original command returns its original receipt without reevaluation.

## Verification

Build the candidate wheel from a scratch copy and install it with
`pip install --no-deps --target <isolated-target> <wheel>`, using the pinned
development interpreter and backend. Set `PYTHONPATH` to only that target and run
from the assigned checkout:

```text
python -m pytest tests/test_unicode_scalars.py -q -p no:cacheprovider
```

The suite requires a non-null installed artifact identity, compares installed
module bytes to candidate bytes, captures those bytes through real FileStore
commands, composes editable Text producers with existing consumers, and checks
SQLite evidence across correction, reopen and replay. It also checks literal
scalar oracles, strict types, complete budgets, mutation isolation, admission,
retained failures and source/artifact refusals. It makes no native/provider claims.
