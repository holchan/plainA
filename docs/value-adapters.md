# Explicit value adapters

Value adapters bridge the generic JSON value used by Decode JSON, Select, Object,
Collect and Encode JSON with existing typed ports. They are pure leaves: building a
definition, publishing it, wiring it, previewing it, or reopening a workspace does
not create an execution occurrence or send work. Preview evaluates current pure
values. An explicit run creates the usual retained occurrence.

Call `adapt_value(value, operation)` with an exact public tagged Value:

```json
{"kind":"json","value":"Ada"}
```

Text uses `{"kind":"text","value":"Ada"}`. Both input and returned envelopes
have exactly `kind` and `value`. `json_to_text` accepts a
JSON-tagged built-in string and returns a Text-tagged raw string. `text_to_json`
accepts a Text string and returns a JSON-tagged string without parsing or quoting
it. The other operations keep the JSON tag and payload while declaring the
destination port shape. Generic JSON means the existing JSON envelope with an
unrestricted JSON payload; typed shapes still require that same envelope:

| Operation | Input port | Output port | Required payload |
| --- | --- | --- | --- |
| `json_to_text` | generic JSON | Text | built-in string |
| `text_to_json` | Text | generic JSON | built-in string |
| `json_to_number` | generic JSON | JSON number | finite built-in int/float, excluding bool |
| `number_to_json` | JSON number | generic JSON | finite built-in int/float, excluding bool |
| `json_to_boolean` | generic JSON | JSON boolean | built-in bool |
| `boolean_to_json` | JSON boolean | generic JSON | built-in bool |
| `json_to_string_map` | generic JSON | JSON object of strings | built-in dict, strict-Unicode keys, built-in string values |
| `string_map_to_json` | JSON object of strings | generic JSON | built-in dict, strict-Unicode keys, built-in string values |

`adapter_definition(code, operation)` returns a detached pure declaration with
required `input`, null action `run`, and output `value`, empty state and no
defaults. Supply the ordinary retained Code record (`source`, `sha256`,
`artifact_sha256`, `entrypoint`). Construction performs no registration or reads;
publish through `definition.put`, which checks actual source and artifact pins.
The entrypoint is `execute_` followed by the operation name. No other operations
are supported; unknown names raise `invalid_declaration`.

Retained Python entrypoints receive the Runtime Observation envelope and return
a port map of Values. For example:

```python
execute_json_to_text(context, {
    "input": {"value": {"kind": "json", "value": "Ada"}, "sources": []}
})
# {"value": {"kind": "text", "value": "Ada"}}
```

Runtime adds ordered consumed sources and the adapter definition revision to
output Observations; the adapter does not manufacture provenance.

The complete tagged value is validated and detached before the family check. There
is no truthiness, parsing, reference lookup, fallback, or coercion; booleans are not
numbers. The adapter boundary uses inclusive limits of 65,536 UTF-8 bytes, depth
16, and 16,384 values, counting the whole tagged envelope and mapping keys, in
addition to the normal Runtime limits. Errors are
payload-free `invalid_command`, `invalid_utf8`, or `size_limit` refusals. Validation
includes unused map members, empty inputs and the entire tagged result. Large
supported integers, float types and signed zeros survive unchanged. Empty, dotted,
slashed and `__proto__` map keys are literal; adapters impose no Template variable
name policy. Existing Template validation still applies when consuming the map.

Use the existing graph schemas as declared. A direct Select-to-Join, Select-to-Add,
or Select-to-Template connection remains conservatively rejected: a generic JSON
declaration cannot promise the consumer's narrower family merely because today's
payload happens to fit. No existing consumer declaration or compatibility rule is
changed. Insert the matching adapter explicitly:

Start with Text containing
`{"name":"Ada","amount":8,"ready":false,"vars":{"name":"Ada"}}`,
wire it to Decode JSON, and use separate Select nodes for these paths:

1. Decode a Text document and Select `name`; wire `json_to_text` to Join with a
   supplied `!` Text part to produce `Ada!`.
2. Select `amount`; wire `json_to_number` to Add with `2`, then
   `number_to_json` to Object (`total`) and Encode JSON to produce
   `{"total":10}`.
3. Select `ready`; wire `json_to_boolean` to `boolean_to_json` and Encode JSON to
   produce `false`.
4. Select `vars`; wire `json_to_string_map` to Template with `Hello ${name}` to
   produce `Hello Ada`; the same map can be widened with `string_map_to_json` and
   encoded independently.

`Text("null") -> text_to_json -> Encode JSON` produces the exact text `"null"`.
Capture a deliberate run's output and consumed observations, then close and reopen
the workspace to read the same occurrence. Editing the upstream Text through
revision-checked `state.compare_set` affects a later run only; the original output,
state/code revisions, and evidence remain unchanged. Replaying the original command
returns its saved receipt without evaluating the adapter again. A conflicting reuse
is `command_conflict`; correct the producer and submit a new command ID.

Missing or wrongly tagged inputs refuse admission without an occurrence. A
well-tagged generic JSON input can instead be accepted and then fail its adapter
family/budget check: inspect the occurrence status and null outputs, not just the
accepted receipt. For example, correct an upstream `"amount":"8"` to
`"amount":8` using the current revision from `inspect`, then preview and submit
a fresh command. Reopen preserves both the earlier failure and the corrected
capture. Adapters never activate connected consumers or submit a sink; writing a
result requires its own deliberate sink command.

The retained regression suite in `tests/test_value_adapters.py` requires an
installed wheel on `PYTHONPATH`, with a non-null artifact identity. Build from a
temporary copy of the candidate checkout into a task-owned wheel directory and install
with `pip install --no-deps --target <temporary-target> <candidate.whl>`. Keep
shared environments unchanged. The suite independently compares the installed
module bytes with the candidate checkout bytes. It separately checks existing
consumer content against unedited Git blobs, accounting only for checkout CRLF
line endings. The exact installed bytes are published through FileStore; no
normalization is applied to published sources or their digests. The suite exercises all
eight operations through real Runtime graphs, compares complete SQLite preimages
around previews, and checks correction, replay, reopen and separate sink effects.
