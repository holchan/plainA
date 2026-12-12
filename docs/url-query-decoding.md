# Decode ordered form-query Text

Use `plaina.url_query_decode.decode_query(text)` to inspect a supplied query
component as a complete JSON array of `[name, value]` pairs. Order, duplicate
names, empty names and empty values survive. Decoding performs no HTTP request,
socket, process launch or file publication, and does not interpret host routes.

```python
from plaina.url_query_decode import decode_query

assert decode_query("tag=a%20b&tag=c%2Bd&=&slash=a%2Fb") == [
    ["tag", "a b"], ["tag", "c+d"], ["", ""], ["slash", "a/b"]
]
assert decode_query("q=a+b&q=a%2Bb") == [["q", "a b"], ["q", "a+b"]]
assert decode_query("x=a=b") == [["x", "a=b"]]
assert decode_query("q=%F0%9F%A7%AD%0D%0A") == [["q", "\U0001f9ed\r\n"]]
assert decode_query("") == []
assert decode_query("=") == [["", ""]]
```

Supply a built-in strict-Unicode string containing literal ASCII query-component
text. Omit a leading `?`, any raw `#`, and the base URL. A URL without pair
framing, such as `https://example.invalid/search`, is refused for lacking `=`;
this leaf provides no URL or destination validation authority. Other literal
ASCII within fields remains exact, including additional `=` in values.

Only raw `&` separates fields. Every field must contain `=`; its first `=`
separates name from value. Leading, trailing and doubled `&` are errors.
Every literal `%` must start two hexadecimal digits, case-insensitively.
After complete framing/percent preflight, standard-library
`urllib.parse.unquote_plus(encoding="utf-8", errors="strict")` unquotes each
member. Literal `+` becomes space; `%2B` becomes plus. Decoded `&` or `=` never
reframes a field. `%25ZZ` yields the literal `%ZZ`, without another decode pass.
`%00` yields NUL. Percent-encoded Unicode uses strict UTF-8, preserving astral
and combining characters without normalization. Literal non-ASCII, malformed
escapes, invalid UTF-8, type subclasses and coercible objects are refused.
No earlier pair is returned when a later field fails.

## Compose editable requests

Publish `query_decode_definition(code)` as an ordinary retained node. Its required
single `input` accepts `{"kind":"text","value":text}`. Its single `value`
output is generic tagged JSON, `{"kind":"json","value":[[name,value],...]}`,
structurally compatible with the existing Select and Encode JSON nodes. The
leaf validates the decoded pair payload without narrowing generic JSON schemas.
It declares empty object state, no defaults, pure behavior, `effects=[]` and one
`run` action accepting one null occurrence.

Connect editable Text containing the literal query above to Decode query, its
`value` to existing Select's `input`, and Select's `value` to Encode JSON's
`input`. Supply Select's `path` as tagged JSON `[1,1]` (or connect editable Text
`[1,1]` through Decode JSON, declaring that producer's output with the existing
Select `path` schema so Runtime validates it as an array path). Select yields
tagged JSON `"c+d"`; Encode JSON
yields tagged Text whose wire content is `"c+d"`, including the double quotes.
The full pair array remains independently available at Decode query's output.
For the compass/CRLF example, Select path `[0,1]` yields actual compass and CRLF;
Encode JSON emits the compass literally and escapes CRLF as `\r\n`.
This workflow does not require a query encoder.

Retain the actual installed `url_query_decode.py`, `node_library.py` and `text.py`
source bytes through FileStore/public `file.create` and `source.capture` commands.
Each Code record supplies `source`, its byte `sha256`, and the non-null installed
`runtime.describe()["artifact_sha256"]`. The constructor detaches that record
and selects `execute_decode`; it performs no reads, registration or evaluation.
Publish through `definition.put` and place/connect through revision-checked
`graph.edit`. Runtime verifies source digest and artifact identity. See
[node library](node-library.md) and [files](files.md) for the public command shapes.

Preview with `runtime.evaluate({"node": decoder_node, "port": "value"})`.
Construction, publication, placement, wiring, editing and successful/refused
previews create no occurrences and activate no connected consumer or sink.
To retain a deliberate result, invoke:

```python
args = {
    "target": {"node": decoder_node, "port": "run"},
    "expected_definition": decoder_definition_revision,
    "inputs": {}, "parent": None,
}
receipt = runtime.invoke({"id": "decode-request-1", "op": "execution.submit", "args": args})
# First check receipt.error, then inspect the separate execution outcome.
execution_ref = receipt["refs"]["execution"]
execution = runtime.inspect(execution_ref)["body"]
saved_request = {"kind": "execution_output", "execution": execution_ref, "port": "value"}
saved = runtime.read(saved_request)
```

A succeeded run retains only its own occurrence, complete output, pinned Code
identity and ordered consumed Observations, including actual Text state and
definition revisions and the captured input bytes. The retained closure preserves
source/definition revisions. Select, Encode JSON and sinks remain inactive until
explicitly submitted themselves. Close/reopen the workspace and read
`saved_request` to retrieve the original accepted result without reevaluation.
Replaying the exact original command also creates no evaluation or occurrence.
Reusing its ID with different arguments yields `command_conflict`.

## Bounds, failures and correction

The raw input and combined compact JSON `{"input":text}` each have an inclusive
65536-byte ceiling. Framing scans incrementally and retains at most 1024 field
spans. The complete tagged JSON result must satisfy public serialization
`Limits(max_bytes=65536, max_depth=16, max_values=16384)`; nothing is truncated.
For example, `"=" + "a" * 65503` fits the complete tagged output exactly;
65504 value characters exceed it. Decoded control characters count with JSON
escaping. Runtime's unchanged Observation and cumulative execution bounds also
apply independently.

Malformed component/framing/percent/envelope/types produce fixed payload-free
`invalid_command`; invalid Unicode or decoded UTF-8 produces `invalid_utf8`;
resource excess produces `size_limit`. Messages contain only
`Query decoding rejected: <code>`. Missing input or a wrong tagged Value is
refused before admission (`missing_port`, `invalid_result` for incompatible
settings, `invalid_command` for incompatible submitted overrides). Runtime also
refuses a surrogate Text before the leaf runs. These refusals have no occurrence.

An admissible tagged Text such as `ok=first&later=%ZZ` passes input admission
when Decode query itself is submitted, but retains a **failed** occurrence with
null outputs. An accepted receipt alone does not mean transformation success.
Reading its output reports `execution_unsuccessful`. If that failure occurs
while resolving an upstream value for a consumer, the consumer is refused before
admission instead.

Correct the same ordinary Text producer explicitly with `state.compare_set`,
its current `expected_revision`, and `value={"text": corrected_query}`. Revise
an editable selector the same way. Fresh preview uses the corrected revisions;
a **fresh command ID** retains the new result. Original succeeded outputs, failed
occurrences and consumed evidence remain unchanged through correction and actual
workspace reopen. Nothing retries or transmits automatically.

`tests/test_url_query_decode.py` builds and installs the exact candidate wheel
into temporary owned directories, verifies installed source bytes against the
checkout and requires a non-null Runtime artifact. Run it with that isolated
target on `PYTHONPATH`, alongside the existing node-library, serialization and
definition suites. Its assertions use literal data/wires, real SQLite preimages,
FileStore source readback, connected scratch sinks and actual close/reopen.
