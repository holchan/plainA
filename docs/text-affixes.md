# Exact text prefix and suffix decisions

`plaina.text_affixes.starts_with(value, prefix)` and
`ends_with(value, suffix)` are pure, anchored predicates over supplied Text.
Both operands must be built-in Python strings containing valid Unicode scalar
values. Empty prefixes and suffixes return `True`. Matching is case-sensitive
and code-point exact: CR/LF, NUL, astral characters, combining sequences and
punctuation remain literal. There is no trimming, normalization, case folding,
regular-expression interpretation or coercion.

```python
from plaina.text_affixes import ends_with, starts_with

assert starts_with("READY\r\nnext", "READY") is True
assert starts_with("ready", "READY") is False
assert starts_with("", "") is True
assert ends_with("draft\x00", "\x00") is True
assert ends_with("cafe\u0301", "\u00e9") is False
assert ends_with("cafe\u0301", "e\u0301") is True
```

Each complete two-string request is serialized through the public strict JSON
codec with `Limits(max_bytes=65536, max_depth=16, max_values=16384)`. The byte
budget includes JSON punctuation and escaping. Non-string operands, including
containers, produce a payload-free `invalid_command`; lone
surrogates or other invalid Unicode produce `invalid_utf8`; byte, depth and
value overflows produce `size_limit`. The complete tagged output port map is
also checked with these limits. A corrected request is a new pure call.

`affix_definition(code, "starts")` or `affix_definition(code, "ends")`
declares an ordinary empty-state pure leaf. It has tagged Text `input` and
operation-specific `prefix` or `suffix` ports, a tagged JSON boolean `value`
output and the existing null `run` action. Construction only detaches the
declaration. Publish a retained copy of `text_affixes.py` with public
`definition.put`; Runtime verifies the source and installed artifact at that
boundary.

Place a Text producer, connect its `value` to `input`, and supply a Text value
on the `prefix` or `suffix` port. Preview and value wiring evaluate only the
pure value and create no execution records. An explicit submission of `run`
retains the consumed observations and boolean result. Connecting that boolean
to the existing Encode JSON node gives the literal text `true` or `false`; a
separate action composition can use that current encoded value as its equality
gate (`equals: "true"`). Runtime currently requires a string gate literal.
Historical results remain readable after Text edits and workspace reopen, and replaying
an accepted command ID returns the original receipt without reevaluating the
predicate or dispatching a sink.

Bindings require identical schemas in this Runtime version. Narrow the ordinary
Encode JSON declaration's `input` schema to the affix's boolean output schema
before publishing it; its retained encoder implementation stays the same:

```python
from plaina.node_library import node_definition
from plaina.text_affixes import affix_definition

predicate = affix_definition(affix_code, "starts")
encoder = node_definition(library_code, "encode_json")
encoder["ports"][0]["type"] = predicate["ports"][-1]["type"]
```

`affix_code` and `library_code` are ordinary Code records with retained source
captures, exact source digests and the installed artifact digest. The only
operation names are `starts` and `ends`; other names fail with
`invalid_declaration`.

Malformed tagged inputs and invalid Unicode are refused during Runtime admission.
An admitted over-budget affix request retains a failed execution with `size_limit`
and no output. Correct the input and submit a fresh command ID. Reusing an
accepted ID with different arguments returns `command_conflict`.

The focused tests require this candidate installed as a wheel outside `src`.
When using shared development dependencies, install into a dedicated temporary
target and set `PYTHONPATH` to that target; do not install into the shared cache.
Run:

```powershell
C:/wt/.venvs/f6b544f6baafc7423dd9/Scripts/python.exe -B -m pytest tests/test_text_affixes.py tests/test_text.py tests/test_definitions.py tests/test_serialization.py -q -p no:cacheprovider
```

The tests compare installed module bytes with the checkout, publish those bytes
through FileStore, exercise both anchored operations and a real gated file sink,
and verify retained provenance, corrected commands and replay after reopen.
