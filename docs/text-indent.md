# Prefix report lines

Use Indent to embed supplied multiline reports in messages or quoted sections
while retaining their exact terminators. Connect an editable Text node's `value`
to `input`, another Text node's `value` to `prefix`, and Indent's `value` to the
existing `encode_text` node's `input`. For example:

```python
from plaina.text_indent import indent_text

assert indent_text("A\r\n\rB\n", ">") == ">A\r\n>\r>B\n"
assert indent_text("\n", ">") == ">\n"
assert indent_text("A\nB", ">") == ">A\n>B"
assert indent_text("", ">") == ""
```

The escapes represent literal control characters. CRLF is one terminator;
lone CR and LF are individual terminators. Every existing logical line receives
the prefix, including an empty line. Empty input has no lines. A final terminator
does not create an extra line, so `"A\n"` becomes `">A\n"`. No terminator is
added, removed or converted. An empty prefix is a validated no-op.

NUL, supplementary characters, combining sequences and Unicode separators such
as U+0085, U+2028 and U+2029 remain exact content. There is no normalization,
trimming, platform newline choice or interpretation of escapes within Text.
The prefix may contain any Unicode scalar except CR and LF.

## Compose and retain results

`indent_definition(code)` declares an ordinary pure leaf with `effects=[]`,
empty object state, no defaults, required tagged Text `input` and `prefix`, a
tagged Text `value` output and a single null-schema `run` action. Publish the
actual installed `plaina.text_indent` module bytes using a FileStore reference
and `source.capture`, then supply that capture, its SHA-256 and the installed
wheel artifact hash in the Code record passed to `definition.put`. Runtime
enforces both source and artifact pins. Publish Text and `encode_text` from
their respective module captures and place/wire instances with `graph.edit`.
See [Runtime](runtime.md) and [Files](files.md) for the public commands.

Construction, wiring, editing and preview create no execution occurrences or
downstream effects. The example above previews UTF-8 bytes
`[62,65,13,10,62,13,62,66,10]`. A connected explicit sink remains inactive until
deliberately activated; a value wire does not send a report.

Submit `execution.submit` to Indent's `run` to retain an output with the exact
consumed input/prefix, ordered source/state/definition revisions, and captured
code/topology. Change the upstream Text through `state.compare_set` using its
current revision, then submit a fresh command ID for a new occurrence. Saved
`execution_output` reads and exact command replay return original evidence
without evaluating producers, including after closing and reopening SQLite.
Later state or graph edits do not change retained results.

## Limits and correction

`indent_text(text, prefix)` accepts built-in strict-Unicode strings and returns a
string. It validates the complete tagged request
`{"input":{"kind":"text","value":text},"prefix":{"kind":"text","value":prefix}}`.
`execute_indent(context, inputs)` also validates the complete Runtime observation
map, including provenance. The complete output map is
`{"value":{"kind":"text","value":result}}`. These boundaries use public
`Limits(max_bytes=65536,max_depth=16,max_values=16384)`. Raw Text is limited to
65,536 UTF-8 bytes. Runtime's cumulative execution budgets also apply.

Before allocating expanded text, Indent checks both UTF-8 length and escaped
JSON output size. JSON punctuation and escapes count: indenting 13,100 `"a\n"`
lines with a single backslash produces an output map of exactly 65,536 bytes;
appending one ASCII character exceeds the limit. A large prefix cannot cause
an unbounded intermediate result. Failure returns no partial output.

Wrong types and subclasses produce `invalid_command`, malformed Unicode produces
`invalid_utf8`, CR/LF in the prefix produces `invalid_selection`, and budget
excess produces `size_limit`. Errors contain no operand payload. Empty input
still validates its prefix.

A well-tagged prefix containing LF previews `invalid_selection`. A deliberate
run retains an admitted failed occurrence with no output. Edit that prefix to
`"> "` or another valid value and submit a new command ID. The corrected run
retains its new result while the original failure remains inspectable after
reopen. Replaying the original command returns its original receipt. Missing
ports or wrong tags are refused before admission and create no occurrence.

## Verification

Build the candidate wheel from an owned scratch source copy with the declared
setuptools backend. Using the configured dependency interpreter, install with
`pip install --no-index --no-deps --no-compile --target <isolated-target> <wheel>`.
Set `PYTHONPATH` to that target and run from the checkout:

```text
python -B -m pytest tests/test_text_indent.py -q -p no:cacheprovider
```

The tests require an isolated installed wheel, compare its bytes with candidate
source, verify artifact/source pins, and use real FileStore captures, public
definition/graph/state commands and reopened SQLite records. The integration
scenario includes editable Text → Indent → Encode, an inactive explicit sink,
a retained failure corrected by editing the prefix, and immutable saved results.
The shared dependency environment is never an installation target. A qualifier's
private virtual environment is also supported; the fixture rejects the checkout
source, resolved shared `.venv` and base interpreter as installation locations.
