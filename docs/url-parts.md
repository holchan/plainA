# Inspect literal URL components

Use `plaina.url_parts.split_url(text)` to inspect a supplied URI reference.
It returns exactly five string members: `scheme`, `authority`, `path`, `query`
and `fragment`. No network request, DNS lookup, environment expansion, percent
decoding or path normalization occurs. The result does not establish that an
address is valid or eligible for safe transport.

```python
from plaina.url_parts import split_url

assert split_url("https://example.test/a%2Fb?q=x&q=y#part") == {
    "scheme": "https", "authority": "example.test", "path": "/a%2Fb",
    "query": "q=x&q=y", "fragment": "part",
}
assert split_url("../notes?x=1#n") == {
    "scheme": "", "authority": "", "path": "../notes",
    "query": "x=1", "fragment": "n",
}
```

The first `#` starts the fragment. The first `?` before that fragment starts
the query. Later delimiters remain literal component text. A scheme is recognized
only at the beginning and only with ASCII spelling `[A-Za-z][A-Za-z0-9+.-]*:`.
Authority exists only after a leading `//` following the optional scheme; it ends
at the first slash or query/fragment boundary. Missing components and empty
delimiters yield empty strings, including all five members for the empty reference.

Case, duplicate query names, escapes, Unicode spelling, credentials and ports
survive unchanged. For example, `HTTPS://User:Pass@[2001:DB8::1]:bad/a/../b%2f`
has scheme `HTTPS`, authority `User:Pass@[2001:DB8::1]:bad` and path
`/a/../b%2f`. Hostnames, bracket syntax and ports are not validated.
`mailto:User@Example.test` has scheme `mailto`, empty authority and path
`User@Example.test`. An invalid scheme prefix such as `1a:` stays in the path.

## Compose and retain

Publish `url_parts_definition(code)` with a retained capture of the actual installed
`url_parts.py` bytes. For example, create an immutable UTF-8 source File with
`file.create`, capture it with `source.capture`, then supply the capture Ref,
SHA256 of those bytes and `runtime.describe()["artifact_sha256"]` in the Code
record. Runtime checks source integrity and installed artifact identity during
`definition.put`. The adapter detaches caller Code and declarations and chooses
`execute_split`. It does not edit a registry or publish anything implicitly.

Place and wire the following ordinary nodes with revision-checked `graph.edit`:

```text
Text -> Split URL -> Select -> Encode JSON
                     path = tagged JSON ["query"]
```

Text's editable state is `{"text":"https://example.test/a%2Fb?q=x&q=y#part"}`.
Split URL consumes required tagged Text `input` and emits generic tagged JSON
`value`. Set existing Select's `path` setting to
`{"kind":"json","value":["query"]}`. Existing Encode JSON then previews the
Text `"q=x&q=y"`, including JSON quotes. Split URL still exposes all five
original parts; selection does not remove them from its retained output.
The address is already Text, so Decode JSON is unnecessary here. A generic
Decode JSON output cannot wire directly to Select's narrower typed path port.

The Split declaration has empty object state, empty defaults, pure Python
behavior, `effects=[]`, single required value ports and a single `run` action
accepting one null occurrence. Trusted Python executes through the existing
Runtime; this is not a sandbox.

Construction, source publication, placement, wiring, editing and
`runtime.evaluate({"node": split_node, "port": "value"})` create no executions.
Capture Split's complete parts with one deliberate command:

```python
args = {
    "target": {"node": split_node, "port": "run"},
    "expected_definition": split_definition_revision,
    "inputs": {}, "parent": None,
}
receipt = runtime.invoke({"id": "inspect-address-1", "op": "execution.submit", "args": args})
# Check receipt.error, then inspect the separately recorded execution status.
execution_ref = receipt["refs"]["execution"]
execution = runtime.inspect(execution_ref)["body"]
saved = runtime.read({"kind": "execution_output", "execution": execution_ref, "port": "value"})
```

This creates only Split's occurrence. Connected Select and Encode JSON remain
available values; a separate explicit action captures a consumer if desired.
The occurrence retains exact Text inputs, consumed source/state/definition
revisions, the code closure and complete tagged result. Replaying the exact
accepted command returns its original receipt without evaluation or a new
occurrence. Changed arguments under the same command ID return `command_conflict`.

Edit the upstream Text with `state.compare_set`, using its current
`expected_revision` and `value={"text":"../notes?x=1#n"}`. Fresh preview now shows
the relative parts above, and Encode JSON shows `"x=1"`. Submit with a fresh
command ID to retain the new result. Closing/reopening the same workspace preserves
both occurrences and their original inputs and outputs; reading or replaying the
old occurrence does not reinterpret it using new state.

## Limits and recovery

The helper accepts only a built-in strict-Unicode string. Raw U+0000 through
U+0020 and DEL are rejected anywhere before parsing; percent spellings such as
`%00` and `%20` remain literal text. Non-ASCII whitespace remains literal.
Malformed Unicode, including isolated surrogates and a Python string containing
surrogate code units for an astral character, is rejected without replacement.

Public serialization validates the complete tagged request and complete tagged
result using `Limits(max_bytes=65536, max_depth=16, max_values=16384)`.
Compact JSON envelope bytes and escaping count toward these inclusive limits.
The direct ABI also validates the complete supplied Observations, including later
source metadata, before selecting the Text payload. Subclasses, cycles,
nonfinite numbers and unsupported values are rejected even in unused metadata.
No truncation or fallback occurs. For a path of ASCII `a` characters, the result
envelope costs 87 bytes: 65449 characters fit and 65450 exceed the output limit.
Runtime's existing enclosing Observation and cumulative execution budgets still
apply; a helper-level maximum does not waive them.

Failures use fixed payload-free messages with `invalid_command` for malformed
requests or raw controls/whitespace, `invalid_utf8` for malformed Unicode and
`size_limit` for byte, depth or value limits. Component inspection does not need
a selector and does not emit `invalid_selection`.

Runtime refuses missing inputs (`missing_port`) or submitted wrong tags
(`invalid_command`) before admission, with no occurrence. A well-tagged Text
such as `https://example.test/ bad` instead passes port admission and records a
failed Split occurrence, its original inputs and null outputs. Reading its output
reports `execution_unsuccessful`. Correct the Text or submit a valid Text override
with a fresh command ID; the failed evidence remains inspectable after reopen.
A semantic failure during upstream preview can instead refuse a downstream
submission before admission. Nothing retries or sends automatically.

`tests/test_url_parts.py` exercises these literal cases and the graph above using
real FileStore captures, Runtime commands and SQLite reopen. Run
`python -m pytest tests/test_url_parts.py -q` with an isolated installed candidate
on `PYTHONPATH`, as described in [development](development.md). The suite requires
a real wheel hash and installed module bytes matching the candidate checkout;
source-only imports are not installed-artifact evidence.
