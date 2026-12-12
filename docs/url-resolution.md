# Resolve a supplied HTTP link

Use `plaina.url_resolve.resolve_url(base, reference)` to combine a supplied
response address with a supplied next/resource link. It returns ordinary Text
without fetching anything, resolving DNS, or accessing files or processes.

```python
from plaina.url_resolve import resolve_url

base = "https://example.invalid/a/b?old=1"
assert resolve_url(base, "../c?x=1#part") == "https://example.invalid/c?x=1#part"
assert resolve_url(base, "?page=2") == "https://example.invalid/a/b?page=2"
assert resolve_url(base, "#next") == "https://example.invalid/a/b?old=1#next"
assert resolve_url(base, "//other.invalid/z") == "https://other.invalid/z"
assert resolve_url(base, "") == base
```

Resolution uses standard-library `urllib.parse.urljoin`, with structural checks
through `urlsplit`. Root paths replace the base path, relative dot segments are
resolved, query-only references replace the query, and fragment-only references
retain the base query. Absolute HTTP/HTTPS references replace the base. Percent
spelling such as `%2f`, `%2E` and escaped delimiters remains unchanged; there is
no decoding or re-encoding. The empty reference preserves the base exactly.

Cross-origin references are explicitly allowed, including network-path links
such as `//other.invalid/z`. A resolved address conveys no destination
authorization or network-safety guarantee. A separate operation and deliberate
action must decide whether to fetch it and apply its own current destination
policy. This leaf does not infer a base address from hidden response state.

## Compose and retain

Use an installed candidate wheel (see [development](development.md)). Publish
the actual installed `plaina.url_resolve` source through `file.create` as an
immutable UTF-8 File, then `source.capture`. Build its Code record from the
capture Ref, the SHA256 of those source bytes, the actual
`runtime.describe()["artifact_sha256"]`, and an entrypoint placeholder.
`resolve_definition(code)` detaches the record and sets `execute_resolve`.
Publish the declaration through `definition.put`; Runtime checks source and
artifact identity. Publish installed `plaina.text` bytes the same way for
`text_definition(code)` and `text_definition(code, "join")`.

Place and connect ordinary nodes with revision-checked `graph.edit`:

```text
Text base --------> Resolve base
Text reference ---> Resolve reference
                    Resolve value ---> Join parts
```

Set the Text instances' editable initial states to
`{"text":"https://example.invalid/a/b?old=1"}` and
`{"text":"../c?x=1#part"}`. Resolve has required single tagged Text `base` and
`reference` inputs, a single tagged Text `value` output, and a null `run` action.
Its state is an empty object, defaults are empty, and behavior is pure with
`effects=[]`. The retained ABI consumes ordinary Runtime Observations
`{"value":{"kind":"text","value":"..."},"sources":[...]}`.

Construction, source publication, wiring, edits and preview submit no work.
`runtime.evaluate({"node": resolve_node, "port": "value"})` previews the complete
address `https://example.invalid/c?x=1#part`; Join previews that same Text when
connected to its single `parts` input. To retain one deliberate occurrence:

```python
args = {
    "target": {"node": resolve_node, "port": "run"},
    "expected_definition": resolve_definition_revision,
    "inputs": {}, "parent": None,
}
receipt = runtime.invoke({"id": "resolve-link-1", "op": "execution.submit", "args": args})
# Check receipt.error before reading refs, then check the execution status.
execution_ref = receipt["refs"]["execution"]
execution = runtime.inspect(execution_ref)["body"]
saved = runtime.read({"kind": "execution_output", "execution": execution_ref, "port": "value"})
```

This captures Resolve's occurrence, its complete address, consumed base/reference
values and source/state/definition revisions, and the retained code closure.
Join remains a pure downstream value; Run on Join separately captures its own
consumption. Neither occurrence fetches the address.

Edit reference using `state.compare_set` with the instance's current
`expected_revision` and `value={"text":"../d"}`. Preview now yields
`https://example.invalid/d`. The original occurrence still holds
`https://example.invalid/c?x=1#part`. A fresh command ID deliberately captures
the new address. Replaying the original accepted command returns its original
receipt without evaluation or another occurrence. Reusing its ID with changed
arguments returns `command_conflict`.

For `../bad%2G`, Run on Resolve records a failed occurrence with its original
inputs, a fixed error, and null outputs. Reading that output returns
`execution_unsuccessful`. Correct reference and Run with a fresh command ID.
Replaying the failed command retains the failure. Closing/reopening the same
workspace preserves the original successes, failure, source captures and code.
A malformed upstream value can instead refuse Run on a downstream consumer
before admission. Missing inputs (`missing_port`) or wrongly tagged submitted
values (`invalid_command`) likewise produce no occurrence.

## Validation and limits

Both arguments must be built-in ASCII strings. Invalid Unicode (including
surrogates) returns `invalid_utf8`; valid non-ASCII text returns
`invalid_command`. The base must be absolute HTTP/HTTPS with a nonempty hostname.
The reference may be empty, relative, query-only, fragment-only, network-path,
or an absolute HTTP/HTTPS address. Both strings are checked before resolution,
even if an absolute reference would discard the base. The result must also be
HTTP/HTTPS with a hostname.

Raw ASCII whitespace, controls, DEL, backslashes, malformed percent triplets,
userinfo, malformed bracketed authorities and invalid ports are rejected.
Explicit ports require decimal digits in the inclusive range 0–65535; an empty
port is invalid. Bracketed authorities require exactly one bracket pair.
Unscoped IPv6 literals are validated with the standard library's IPv6 parser;
scoped IPv6 authorities are rejected. IPvFuture literals require the full RFC
3986 form: `v`, hexadecimal version, `.`, and one or more unreserved characters,
sub-delimiters or colons. Nested brackets and forbidden characters such as `>`
are rejected in both base and reference before resolution, even when an absolute
reference would replace the base.
Other schemes such as `javascript:` and `file:` are rejected before resolution.
Escaped bytes such as `%20` remain literal and are not raw whitespace.

The public helper bounds the complete compact JSON request
`{"base":"...","reference":"..."}` and complete tagged Text result
`{"kind":"text","value":"..."}` using
`Limits(max_bytes=65536, max_depth=16, max_values=16384)`. Both empty envelopes
cost 26 bytes. With an empty reference, a 65510-byte ASCII base fits exactly;
one additional byte is refused. A superseded base still counts toward the
combined request budget. JSON escaping counts too. Direct `execute_resolve`
also bounds and detaches the complete supplied Observations, including source
metadata, before selecting either payload. Unsupported values, subclasses,
cycles and nonfinite numbers are rejected; byte/depth/value excess returns
`size_limit`. Runtime's existing enclosing Observation and cumulative execution
budgets remain in force; these helper limits do not enlarge them.

All refusals use the fixed payload-free message
`HTTP URL resolution rejected the request`. Syntax and type errors use
`invalid_command`. No truncation, implicit conversion or fallback occurs.

`tests/test_url_resolve.py` exercises this workflow with real FileStore/Runtime
commands, SQLite reopen, installed source-byte and wheel-artifact checks, and
observation of network/process attempts. From the checkout, with a separately
installed candidate wheel target on `PYTHONPATH`, run:

```powershell
python -B -m pytest tests/test_url_resolve.py -q -p no:cacheprovider
```

Source-only imports and stale installed modules fail the suite's provenance
checks. The test target must be separate from any shared dependency environment.
