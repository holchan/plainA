# Decode supplied TOML

`plaina.toml_nodes.decode_toml(text)` decodes a complete supplied TOML document
using standard-library `tomllib.loads`. It accepts only built-in Unicode `str`.
Empty or comment-only input returns `{}`. Strings, finite numbers, booleans,
arrays, inline tables, tables and arrays of tables become ordinary JSON values.
All table members, array order and integer precision are retained. TOML syntax
interprets escapes and multiline strings; no additional normalization, environment
expansion, path lookup, import, file read or producer invocation occurs.

```python
from plaina.toml_nodes import decode_toml

configuration = '# request\n[request]\nname = "Ada"\nretries = 2\nenabled = true\ntags = ["x", "y"]\n'
assert decode_toml(configuration) == {
    "request": {"name": "Ada", "retries": 2, "enabled": True, "tags": ["x", "y"]}}
assert decode_toml('# only a comment\n') == {}
assert decode_toml("path = '${HOME}/~'\n") == {"path": "${HOME}/~"}
```

Native TOML dates, times and datetimes are unsupported anywhere in the document,
including unused later tables and nested arrays. They are never stringified or
dropped. Malformed syntax, duplicate keys/tables, unsupported input types and
subclasses, and nonfinite numbers refuse the whole document with `invalid_command`.
Invalid Unicode returns `invalid_utf8`; resource excess, parser recursion and
allocation failures return `size_limit`. Errors use the fixed message
`TOML decoding rejected`, with no source content, references or evidence. No
partial document is returned. Python's integer conversion guard remains enabled.

## Declare, compose and retain

`toml_definition(code)` detaches and validates a complete public Code record and
selects `execute_decode`. Capture the actual installed `plaina.toml_nodes` module
through Runtime `file.reference` and `source.capture`; supply its capture ref,
SHA-256, installed Runtime `artifact_sha256` and a nonempty entrypoint in Code.
The factory replaces the entrypoint with `execute_decode`. Publish through
`definition.put`; Runtime verifies the source and artifact pins. Construction
neither reads nor executes code.

The declaration is pure with `effects=[]`, empty object state and no defaults.
It has required one-cardinality `input` Text, null `run` action, and generic tagged
JSON `value` output. These schemas match existing Text and Select nodes exactly.
Compose ordinary editable value bindings:

```text
Text(configuration) -> TOML Decode -> Select -> Encode JSON -> explicit sink
```

Set Select's `path` setting to `{"kind":"json","value":["request","name"]}`.
The decoder outputs the complete tagged JSON document; Select outputs tagged JSON
`"Ada"`, and Encode JSON outputs Text whose literal content is `"Ada"`, including
the quotes. Further Select, Object, Merge or other ordinary leaves can construct
request/report values from the complete document.

`runtime.evaluate({"node": instance, "port": "value"})` previews current values.
Publication, placement, wiring, edits and repeated previews create no occurrences
or downstream effects. To retain the decoder result, explicitly submit
`execution.submit` to its `run` port with current `expected_definition`,
`inputs={}`, `parent=None` and a fresh command ID. Inspect the resulting execution
status. A successful occurrence retains the complete original Text Observation,
consumed state/definition revisions, captured Code identity and complete JSON
document. Runtime owns this evidence and may add a retained Text capture. The
decoder creates no Sources or captures. The downstream sink needs its own run.

Edit the Text name to `Lin` through `state.compare_set`: fresh preview changes,
while the original execution output stays unchanged through workspace close and
reopen. Read it with `runtime.read({"kind":"execution_output",
"execution": execution_ref,"port":"value"})`. Exact command replay returns the
original receipt without reevaluation. Retaining the corrected document requires
a new command ID.

A well-tagged malformed later assignment is admitted as a failed occurrence
with `outputs=null`; output reading returns `execution_unsuccessful`. Correct
the Text and submit a fresh ID to succeed. The earlier failed inputs and sanitized
error remain readable after reopen. Missing required input and wrong tagged input
are refused before admission.

## Inclusive resource limits

Strict Unicode input is bounded before parsing. Public serialization validates
and detaches the complete tagged helper request/result, Code/declaration, full
leaf request (including every Observation Source), and full tagged output map
using `Limits(max_bytes=65536,max_depth=16,max_values=16384)`. Compact UTF-8 JSON
punctuation and escapes count toward bytes; dictionary keys count toward values;
every enclosing map counts toward depth. Runtime budgets remain unchanged.

For example, `x=` followed by 14 nested arrays containing `0` fits the helper's
depth budget; a fifteenth array refuses. The leaf output map adds a level, so its
maximum is 13 arrays. A helper document `x=[0,...]` fits 16377 zeros; the leaf
result fits 16375. Inherited source metadata can exhaust the request budget even
when the Text itself is short. Larger envelopes can refuse a helper-sized value.

For focused installed verification, build a wheel from a scratch copy of the
candidate source and install it with `pip install --no-deps --target` into an
isolated scratch directory. Put that target on `PYTHONPATH`, then run from the
checkout using the configured dependency interpreter:

```powershell
python -m pytest tests/test_toml_nodes.py -q
```

The tests compare installed module bytes against checkout bytes, publish them
through real FileStore/Runtime commands and check SQLite evidence and reopen.
Full installed-package qualification remains an integration requirement.
