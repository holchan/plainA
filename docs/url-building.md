# Construct literal URL references

`plaina.url_build.build_url(parts)` assembles a URL reference from exactly five
literal components: `scheme`, `authority`, `path`, `query` and `fragment`.
`scheme` and `path` are strings. The other components are strings or `None`.
`None` omits that component's delimiter; an empty string preserves its delimiter.
An empty scheme omits `:`; a nonempty scheme must match the ASCII expression
`[A-Za-z][A-Za-z0-9+.-]*`. Every supplied string must be built-in strict Unicode
(no surrogate code units), and the complete request must be a built-in
object with exactly these keys. Subclasses and coercions are rejected.

```python
from plaina.url_build import build_url

assert build_url({"scheme": "HTTPS", "authority": "Example.test",
                  "path": "/a%2Fb", "query": "x=1&x=2", "fragment": ""}) \
       == "HTTPS://Example.test/a%2Fb?x=1&x=2#"
assert build_url({"scheme": "mailto", "authority": None,
                  "path": "User@Example.test", "query": None,
                  "fragment": None}) == "mailto:User@Example.test"
assert build_url({"scheme": "", "authority": None, "path": "",
                  "query": None, "fragment": None}) == ""
assert build_url({"scheme": "", "authority": "", "path": "",
                  "query": "", "fragment": ""}) == "//?#"
assert build_url({"scheme": "", "authority": None, "path": "../a",
                  "query": "q=%2f+X", "fragment": None}) == "../a?q=%2f+X"
```

The operation performs no parsing, percent conversion, case conversion, base
resolution, dot-segment removal, DNS lookup or transport request. Component text
and percent spelling remain unchanged. A missing authority means `path` cannot
start with `//`; when an authority is supplied, the path is empty or begins with
`/`. Empty scheme relative paths cannot have a colon in their first segment.
Authority cannot contain `/`, `?` or `#`; path cannot contain `?` or `#`; query
cannot contain `#`. ASCII controls and spaces (U+0000 through U+0020 and U+007F)
are rejected in every component. These are construction rules, not hostname or
safe-transport validation.

Fragment may contain later `#` and `?`; query may contain later `?`. Percent
spellings, including malformed escapes, remain literal. Host, port and bracket
syntax are not validated. Build URL does not promise a lossless roundtrip through
[Split URL](url-parts.md), which collapses absent and empty delimiters.

`build_url_definition(code)` declares the ordinary pure leaf ABI: a generic tagged
JSON input, a tagged Text output, a null `run` action, empty state and defaults,
and `effects=[]`. `execute_build` consumes a complete resolved JSON observation.
The helper's complete `{"input":{"kind":"json","value":parts}}` request,
the direct ABI's complete supplied observations (including later source metadata),
and the complete `{"value":{"kind":"text","value":text}}` result are detached
with public serialization using
`Limits(max_bytes=65536, max_depth=16, max_values=16384)`. Compact JSON envelope
bytes, escaping, container depth and key/value occurrences count toward the
inclusive limits. The five-component input envelope is larger than the result;
for valid requests the input byte budget dominates. Runtime's own enclosing
Observation and cumulative budgets still apply. Cycles, nonfinite numbers and
unsupported values are refused, including unused metadata. Errors use
`invalid_command` for shape/construction failures, `invalid_utf8` for invalid
Unicode, or `size_limit` for resource excess. Messages never contain supplied
values. There is no truncation or fallback.

Publish a retained capture of the actual installed `url_build.py` bytes using
`file.create` and `source.capture`, then pass its Ref, source SHA256 and
`runtime.describe()["artifact_sha256"]` as the Code record to
`build_url_definition(code)`. Runtime validates those pins at `definition.put`.
The declaration detaches the caller's Code and selects `execute_build`. This uses
the existing trusted Python executor; it is not a sandbox or a new executor.

Place and wire ordinary nodes with revision-checked `graph.edit`:

```text
Editable Text -> Decode JSON -> Build URL -> Join
```

Text state can contain this JSON document:

```json
{"scheme":"HTTPS","authority":"Example.test","path":"/a%2Fb","query":"x=1&x=2","fragment":""}
```

Use `text_definition(code)` for the producer, existing
`node_library.node_definition(code, "decode_json")` for Decode JSON, and
`text_definition(code, "join")` for the Text consumer. Connect Build URL's
`value` to Join's `parts`. Join's default separator is empty. All ports reuse
existing tagged schemas, so a request node that accepts tagged Text can consume
the same result. No request adapter or provider is invoked by construction.

`runtime.evaluate({"node": build_node, "port": "value"})` previews
`HTTPS://Example.test/a%2Fb?x=1&x=2#`. Preview, wiring, description and editing
create zero occurrences and no external calls. Retain a deliberate result with:

```python
args = {"target": {"node": build_node, "port": "run"},
        "expected_definition": build_definition_revision,
        "inputs": {}, "parent": None}
receipt = runtime.invoke({"id": "build-address-1", "op": "execution.submit", "args": args})
# Check receipt.error, then inspect the execution's separate success/failure status.
execution_ref = receipt["refs"]["execution"]
execution = runtime.inspect(execution_ref)["body"]
saved = runtime.read({"kind": "execution_output", "execution": execution_ref, "port": "value"})
```

Only the targeted node gets an occurrence. Run Join separately to retain its
consumer result. Runtime records the exact Text, consumed component values,
source/state/definition revisions and captured code/topology closure. Editing
upstream state affects later reads; it does not rewrite saved evidence.
Run Decode JSON separately to retain the exact original JSON Text and its UTF-8
source capture as well as the decoded component object. Build URL consumes and
retains the decoded object rather than the original document's whitespace.

For correction, set the source state with `state.compare_set`, its current
`expected_revision`, and `value={"text": corrected_json_document}`. For example,
`path="private-payload?not-a-path"` is well-tagged JSON but fails construction
when Build URL is explicitly run. The accepted occurrence has status `failed`,
original consumed inputs, a sanitized error and null outputs. Reading its output
reports `execution_unsuccessful`. Replace it with `path="../a"`, empty scheme,
null authority/fragment and `query="q=%2f+X"`; preview now shows `../a?q=%2f+X`.
Submit with a fresh command ID to retain the corrected result. The old failure
and all successful outputs survive SQLite close/reopen. Replaying an old command
returns its original receipt without reevaluation; changed arguments under the
same ID produce `command_conflict`. Source edits alone do not change an already
accepted command's identity or cause retries.

Missing inputs or wrong submitted tags fail before admission with no occurrence
(`missing_port` or `invalid_command`). A malformed upstream preview can likewise
refuse a downstream submission before it is admitted. Nothing sends or retries
automatically.

Run `python -m pytest tests/test_url_build.py -q` with an isolated installed wheel
on `PYTHONPATH`, as described in [development](development.md). The suite compares
installed runtime bytes with the candidate, verifies retained code through
FileStore/SQLite, and exercises the graph, correction and reopen/replay. These
are local construction and persistence checks; no live-provider conformance is
claimed.
