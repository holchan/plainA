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
it. Number, boolean, string-map and octet operations keep the JSON tag and payload
while declaring the destination port shape. Generic JSON means the existing JSON
envelope with an unrestricted JSON payload. Ref and Capture use distinct tags:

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
| `json_to_octets` | generic JSON | octet array | built-in list of built-in integers 0..255 |
| `octets_to_json` | octet array | generic JSON | built-in list of built-in integers 0..255 |
| `json_to_ref` | generic JSON | Ref | exact public Ref record |
| `ref_to_json` | Ref | generic JSON | exact public Ref record |
| `json_to_capture` | generic JSON | Capture | exact public Ref record |
| `capture_to_json` | Capture | generic JSON | exact public Ref record |

Octets exclude bool, floats, tuples and subclasses, accept `[]`, and preserve
`[0,255,16]` exactly. At most 16,384 octets are accepted, subject to the complete
codec budgets below. The typed schema is exactly the existing Base32 integer-array
schema. Identity payloads contain exactly nonempty strict-Unicode `workspace` and
`object` strings, for example `{"workspace":"other","object":"absent"}`.
Ref/Capture bridges change only the selected tag and detach the payload. They
perform no lookup, existence assertion, capture or registration. Foreign and absent
identities remain references. A separate consumer decides whether to resolve one.
The typed inline envelopes match Saved Output Ref/Capture and Capture Text.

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
numbers. The original eight operations use inclusive limits of 65,536 UTF-8 bytes, depth
16, and 16,384 values, counting the whole tagged envelope and mapping keys, in
addition to the normal Runtime limits. Errors are
payload-free `invalid_command`, `invalid_utf8`, or `size_limit` refusals. Validation
includes unused map members, empty inputs and the entire tagged result. Large
supported integers, float types and signed zeros survive unchanged. Empty, dotted,
slashed and `__proto__` map keys are literal; adapters impose no Template variable
name policy. Existing Template validation still applies when consuming the map.

The six octet/identity bridges use public
`Limits(max_bytes=65536,max_depth=16,max_values=32768)` for complete direct input
and output Values, complete retained input maps (including every Observation and
Source), and complete output maps. Mapping keys, wrappers and punctuation count;
nothing is truncated. These operations require exactly one `input` Observation
with `value` and `sources`; every Source must satisfy the public record contract.
When present, a Source digest must be exactly 64 lowercase hexadecimal characters,
and selection offsets must be built-in integers with `0 <= start <= end`.
These checks apply to every Source before output, including later entries; they
do not resolve references or assert that a source still exists.
Malformed Sources, cycles, invalid later members, subclasses and surrogate Unicode
are rejected with the same payload-free error categories. Runtime validation and
its independent execution/retention budgets remain unchanged. The original eight
operations retain their existing direct Value bounds and entrypoint behavior.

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

For supplied binary data, compose
`Text('[0,255,16]') -> Decode JSON -> json_to_octets -> Base32 Encode` to obtain
exactly `AD7RA===`. Connect Base32 Decode through `octets_to_json` to Encode JSON
to recover `[0,255,16]`. A direct generic JSON output to Base32 Encode still fails
graph validation; the bridge is the explicit checked narrowing boundary.

To read a discovered retained passage, supply a File filter to the Capture
Catalogue, Select `['entries',0,'ref']`, then connect `json_to_capture` to Capture
Text. Catalogue discovery and adaptation do not read the destination; Capture Text
is the separate read decision. Editing or deleting the external original does not
change the retained passage. `capture_to_json` makes the same identity available
for ordinary JSON composition. Likewise, `Ref -> ref_to_json -> Object('target')
-> Select(['target']) -> json_to_ref` preserves a typed identity without resolving
it, including identities from other workspaces.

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

## Installed verification

Run these commands from the checkout root in a PowerShell session with the
development dependencies installed. The Base32 helper copies the candidate to a
fresh directory, builds a wheel and installs it only into that directory's
`target`. Keep the wheel available through all test runs. The Base32 and bridge
fixtures verify its SHA-256 against the Runtime artifact pin and compare the
imported modules with the archive members and checkout bytes before publication.
The consumer checks allow checkout CRLF differences only when comparing with Git
blobs. FileStore receives the exact installed bytes.

```powershell
$scratch = Join-Path $env:TEMP ('plaina-adapters-' + [guid]::NewGuid())
python -B tests/test_base32_nodes.py $scratch
$env:PYTHONPATH = Join-Path $scratch 'target'
python -B -m pytest tests/test_base32_nodes.py -q -o pythonpath= -o addopts= -p no:cacheprovider -W error
python -B -m pytest tests/test_value_octet_reference_adapters.py -q -o pythonpath= -o addopts= -p no:cacheprovider -W error
python -m pytest tests/test_value_octet_reference_adapters.py tests/test_value_adapters.py -q
```

Set `PYTHONPATH` to the target alone before starting pytest. The `pythonpath=`
override clears pytest's configuration but leaves the environment variable in
effect. If it still points at `src`, the installed-source assertion fails during
fixture setup. The adapter suites exercise all fourteen operations, including
preview without submission, retained failures, correction and replay after reopen.
