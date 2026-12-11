# Ordered URL query Text

Use `plaina.url_query.encode_query(pairs)` to prepare a query string, or publish
`query_definition(code)` as an ordinary retained pure node. Encoding does not
validate a destination or authorize transmission. It performs no request.

## Input and spelling

Supply a built-in list of at most 1024 built-in two-element lists. Both members
must be built-in strict-Unicode strings. The first member is the name and the
second is its value. Tuples, subclasses, scalars and nested list values are
rejected rather than coerced or interpreted as fanout.

```python
from plaina.url_query import encode_query

assert encode_query([
    ["tag", "a b"], ["tag", "c+d"], ["", ""], ["slash", "a/b"]
]) == "tag=a%20b&tag=c%2Bd&=&slash=a%2Fb"
assert encode_query([]) == ""
assert encode_query([["", ""]]) == "="
assert encode_query([["escape", "%2f"], ["lines", "\r\n"]]) == "escape=%252f&lines=%0D%0A"
```

Pair order, duplicate names, empty names and empty values survive. The encoder
adds neither `?` nor a base URL. It does not sort, deduplicate, parse existing
escapes, normalize Unicode or decode queries. Standard-library
`urllib.parse.urlencode` receives `encoding="utf-8"`, `errors="strict"`,
`quote_via=quote`, `safe=""` and `doseq=False`. Spaces become `%20`, literal plus
`%2B`, slash `%2F`, percent `%25`, NUL `%00` and actual CRLF `%0D%0A`.
Unreserved ASCII (`A-Z a-z 0-9 - . _ ~`) remains literal. Generated percent
octets use uppercase hex. Existing literal text keeps its case: `%2f` becomes
`%252f`. Astral characters use their strict UTF-8 octets; composed and combining
Unicode remain distinct.

## Compose and capture

Connect editable Text containing literal JSON such as
`[["tag","a b"],["tag","c+d"]]` to the existing Decode JSON node, then connect
its generic tagged JSON `value` to Query Encode's required `input`. Connect Query
Encode's tagged Text `value` and a literal prefix Text such as
`https://example.invalid/search?` to the existing Join node's ordered `parts`
input (prefix first, query second, empty separator). Join yields
`https://example.invalid/search?tag=a%20b&tag=c%2Bd`. Its Text output can feed the
existing `encode_text` node to retain UTF-8 octets. Empty query Text still leaves
the prefix exactly as supplied; the encoder does not decide URL punctuation.

For publication, retain the actual installed `url_query.py` bytes through
`runtime.sources.retain`, compute their SHA256 and set the Code record's
`artifact_sha256` to the non-null `runtime.describe()["artifact_sha256"]`.
`query_definition(code)` detaches the Code record and selects only
`execute_encode`. Publish it through `definition.put`, then place/connect it
through revision-checked `graph.edit`, like the [other data leaves](node-library.md).
The declaration has empty state/defaults, `pure` behavior, no effects, one
required generic tagged JSON `input`, one tagged Text `value`, and a single
`run` action accepting one null occurrence. Source digest and installed artifact
mismatches are refused by Runtime. Retained source imports the installed public
API and serialization modules; trusted Python leaves are not a sandbox.

Preview with `runtime.evaluate({"node": query_node, "port": "value"})`. Preview,
construction, definition publication, placement, wiring and producer editing
create no execution and activate no connected consumer. To explicitly capture,
invoke `execution.submit` with a caller-owned fresh command ID and arguments:

```python
args = {
    "target": {"node": query_node, "port": "run"},
    "expected_definition": query_definition_revision,
    "inputs": {}, "parent": None,
}
capture_command = {"id": "capture-query-1", "op": "execution.submit", "args": args}
receipt = runtime.invoke(capture_command)
# Check receipt.error, then inspect the separately recorded execution outcome.
execution_ref = receipt["refs"]["execution"]
execution = runtime.inspect(execution_ref)["body"]
saved_request = {"kind": "execution_output", "execution": execution_ref, "port": "value"}
saved = runtime.read(saved_request)
```

Successful capture retains its own occurrence, exact Text and consumed
Observations with actual state, definition and code-source revisions. A value
connection does not submit the downstream Join, encoder or sink. Each desired
capture needs its own explicit action. After closing/reopening the same workspace,
`runtime.read(saved_request)` returns the original output without transformation
evaluation. Replaying the exact original command returns its receipt without
evaluation or a new occurrence; changed arguments under that ID return
`command_conflict`.

Change the upstream Text through `state.compare_set` with its current
`expected_revision` and `value={"text": new_json_text}`. Fresh preview and a new
explicit command use the new value. Original outputs and consumed evidence remain
unchanged after reopen.

## Bounds and correction

The complete supplied pair list is validated and detached through public
serialization `Limits(max_bytes=65536, max_depth=16, max_values=16384)` before
encoding. JSON syntax/escaping counts toward the input bound. Raw emitted ASCII
and the complete tagged Text Value each have a 65536-byte inclusive ceiling.
The encoder counts exact UTF-8 percent expansion (up to three output characters
per byte), `=` and `&` separators and Text-envelope overhead before constructing
the encoded result. It rejects excess without truncation. For example, an empty
name with 65509 unreserved ASCII value characters fits; 65510 exceeds the tagged
Text ceiling. Runtime's unchanged Observation and cumulative execution budgets
also apply; reaching a node ceiling does not waive those enclosing limits.

Malformed envelopes/rows/member types yield fixed payload-free `invalid_command`,
invalid Unicode yields `invalid_utf8`, and count, byte or codec excess yields
`size_limit`. Empty earlier pairs never hide later invalid values. Missing input
or a wrong Value tag is refused by Runtime before admission (`missing_port`,
`invalid_result` for incompatible settings, or `invalid_command` for incompatible
submitted overrides), with no occurrence. Runtime's stricter Unicode admission
can also refuse a surrogate before the leaf runs.

A well-tagged JSON payload can pass admission yet fail inside the leaf, for
example `[["name",[]]]` or an excessively expanding string. Directly submitting
Query Encode then records an accepted execution with `status="failed"`, the safe
error and null outputs; reading that output reports `execution_unsuccessful`.
A failing upstream preview instead refuses the downstream submission before
admission. Correct the producer or supply a valid tagged JSON override and submit
with a **fresh command ID**. The failed occurrence and original inputs remain
inspectable; nothing retries or sends automatically.
