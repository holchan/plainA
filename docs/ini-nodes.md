# Supplied INI text

`plaina.ini_nodes.decode_ini(text)` decodes supplied Unicode Text into generic
JSON. It reads no files, local configuration or environment variables. All
values remain strings; percent and dollar expressions are literal.

```python
from plaina.ini_nodes import decode_ini

supplied = "[DEFAULT]\nMode=base\n[build]\nMode=fast\nPath=%(HOME)s\n[other]\nx=01\n"
assert decode_ini(supplied) == {
    "defaults": {"Mode": "base"},
    "sections": [
        {"name": "build", "values": {"Mode": "fast", "Path": "%(HOME)s"}},
        {"name": "other", "values": {"Mode": "base", "x": "01"}},
    ],
}
assert decode_ini("") == {"defaults": {}, "sections": []}
```

## Grammar and inheritance

The boundary is standard-library
`ConfigParser(interpolation=None, strict=True, allow_no_value=False,
inline_comment_prefixes=None)` with `optionxform=str` and the standard
case-sensitive `DEFAULT` section. Section order follows declaration order.
Defaults appear separately in `defaults` and are copied into every section's
effective `values`. Local options override matching default names. Options
remain case-sensitive: `Key` and `key` are distinct. Effective maps list defaults
in their declaration order, followed by local additions in declaration order;
overriding a default preserves its map position. JSON object consumers should
select by key rather than relying on map order.

Configparser accepts `=` or `:` as the first option delimiter, strips surrounding
whitespace from option names and values, and joins indented continuation lines
with `\n`. Blank lines can occur within multiline values; trailing blank lines
are stripped. CRLF input becomes LF within multiline values. Whole-line `#` and
`;` comments, including indented comments, are ignored. Inline `#` and `;` stay
in values. Quotes are literal characters, not a quoting mechanism. Empty values
are strings; valueless options are rejected. The standard parser's grammar
applies, including its permissive section-header recognition.

There is no numeric inference, interpolation, environment expansion or Unicode
normalization. Duplicate sections/options, including later duplicate defaults,
and malformed later lines reject the complete document. A syntax-only parser
pass treats `DEFAULT` as an ordinary section to reject repeated headers, which
configparser's strict mode otherwise permits. This pass uses an empty default
section name because section headers require a nonempty name. Every valid
section name remains available without searching the input for a spare name.
The standard `DEFAULT` parser supplies effective values. The retained Text
preserves original spelling, comments and whitespace.

## Compose and retain

`ini_definition(code)` returns a detached ordinary Python definition using the
retained source/code/artifact pin supplied by its caller. It selects
`execute_decode` without reading source or executing work. Publish the installed
`plaina.ini_nodes` module's actual bytes through FileStore's `file.reference`,
`source.capture` and Runtime's `definition.put`, as described in
[the runtime guide](runtime.md). The definition has empty object state and
defaults, pure behavior and `effects=[]`:

| Port | Direction | Mode | Schema |
| --- | --- | --- | --- |
| `input` | In | Value, required one | Existing tagged Text |
| `run` | In | Action, one | Null |
| `value` | Out | Value, one | Existing generic tagged JSON |

Connect Text `value` to INI `input`, INI `value` to existing Select `input`, and
Select `value` to existing Encode JSON `input`. Set Select's `path` to
`{"kind":"json","value":["sections",0,"values","Mode"]}`. With the example
above, Select returns `{"kind":"json","value":"fast"}` and Encode JSON returns
`{"kind":"text","value":"\"fast\""}`. The dynamically supplied JSON shape is
checked when Select consumes it. There is no registry or separate executor.

Construction, placement, wiring, state editing and preview create no occurrences
or downstream effects. Explicit `execution.submit` on `run` retains that node's
consumed Observations, source/state/definition revisions and complete output.
Submit Encode JSON's `run` to retain the encoded literal `"fast"`; this does not
activate a connected sink. Read saved output through `execution_output`.
Later Text edits affect fresh evaluation and fresh commands. Reopening and
reading saved results preserves the original evidence without evaluating
producers. Runtime's retained maps use canonical key ordering.

A semantically invalid document can be admitted as a well-typed Text input and
then retain a failed execution with null outputs and a sanitized error. Check
the execution status after acceptance. Reading failed output returns
`execution_unsuccessful`. Correct Text through `state.compare_set` and submit
with a fresh command ID. Replaying the original command returns its original
receipt and evidence, including an original failure, without reevaluation.
Changing arguments under the same ID returns `command_conflict`.

## Limits and verification

Only built-in strings and supported built-in JSON containers/scalars are
accepted; subclasses, coercions, cycles and malformed Observation/Source
envelopes are refused. Integer fields in Sources reject booleans. The complete
helper request `{"text": text}`, complete retained input map (including every
Source), helper result and complete output map each pass through the public
serialization codecs with
`Limits(max_bytes=65536, max_depth=16, max_values=32768)`. Quotes, escapes, keys,
tags and provenance count toward their respective complete envelope budgets.
Callers must not mutate containers during validation. Returned data is detached.

There are at most 256 explicit sections, excluding `DEFAULT`, and 1,024 option
entries across defaults plus all effective section maps. Inherited copies count:
four defaults and 255 empty explicit sections consume all 1,024 entries. Four
defaults and 256 sections overflow. A local override replaces an inherited
entry. Inherited long strings can exceed the output byte budget even when the
input fits. Any overflow refuses the entire result. Runtime budgets are unchanged.

Failures use fixed messages without supplied values or parser diagnostics:
`invalid_command` for unsupported values, malformed envelopes or INI syntax;
`invalid_utf8` for malformed Unicode, including invalid envelope keys or a
malformed Text suffix beyond the byte limit; `size_limit` for budget overflow.

Build and install a wheel in an isolated temporary target as described in
[development](development.md), then set `PYTHONPATH` to that target and run from
the checkout with the supplied dependency interpreter:

```powershell
python -m pytest tests/test_ini_nodes.py -q
```

The named behavioral test
`test_installed_ini_composition_retains_revisions_failures_correction_and_reopen`
requires installed candidate bytes matching this checkout. It exercises real
FileStore publication, SQLite persistence, Text → INI → Select → Encode JSON,
an inactive effectful sink, exact consumed revisions, correction and reopen.
The focused suite also covers literal syntax, malformed suffixes, inherited
expansion and complete envelope limits. This decoder does not read configuration
paths, publish files, infer application settings or activate other nodes.
