# Inspect literal URL authority fields

Use `plaina.url_authority.inspect_authority(text)` to inspect one explicitly
supplied authority, including the `authority` selected from existing URL Parts.
It returns exactly six fields:

```python
from plaina.url_authority import inspect_authority

assert inspect_authority("User:Pass@[2001:DB8::1]:00443") == {
    "userinfo": "User:Pass", "has_userinfo": True,
    "host": "2001:DB8::1", "bracketed": True,
    "port": "00443", "has_port": True,
}
assert inspect_authority("@host:") == {
    "userinfo": "", "has_userinfo": True,
    "host": "host", "bracketed": False,
    "port": "", "has_port": True,
}
```

`Example.test` keeps its case and has empty userinfo/port with false flags.
Empty input has three empty strings and three false flags. The last literal `@`
separates userinfo; earlier `@` characters remain in userinfo. Percent escapes
remain literal, even malformed escapes: `%40` never becomes an `@` separator.
Unicode spelling, case and leading port zeros survive unchanged.

This is a bounded syntactic split. A bracketed host has one opening `[` and one
matching `]`, removed from `host`, followed only by an optional `:` port suffix.
Other literal brackets, including brackets in userinfo, are rejected. An
unbracketed host has at most one colon, which separates its port. A nonempty port
contains only ASCII `0` through `9` and stays a string, without numeric conversion,
range checks or defaulting. Empty hosts and bracketed non-IP text are allowed:
`[]:` and `[Not:An:IP]` describe syntax without validating a destination.

Unmatched/extra brackets, multiple unbracketed colons, non-digit ports, raw ASCII
controls U+0000 through U+0020, DEL, and `/`, `?`, `#` anywhere are rejected.
Non-ASCII whitespace remains literal. No IDNA, case folding, percent decoding,
DNS lookup, network access or credential-store access occurs. These fields do
not authorize transport. The helper inspects supplied text; it never fetches
an address or discovers credentials.

## Compose and retain

Publish `authority_definition(code)` with an immutable FileStore capture of the
actual installed `url_authority.py` bytes. Create the source File with
`file.create`, capture it with `source.capture`, and supply its Ref, SHA256 and
`runtime.describe()["artifact_sha256"]` in the ordinary Code record. Runtime
checks source/artifact pins during `definition.put`. The declaration detaches
caller data and selects `execute_inspect`; it does not register or run anything.

The leaf declares required exact tagged Text `input`, generic tagged JSON
`value`, and one null `run` action, with empty defaults/state and pure
`effects=[]` behavior. Compose ordinary nodes using revision-checked `graph.edit`:

```text
Text -> URL Parts -> Select(["authority"]) -> json_to_text
     -> Authority -> Select(["host"]) -> Encode JSON
```

Each Select uses `path={"kind":"json","value":["authority"]}` or `["host"]`
as appropriate. Use the existing
`plaina.value_adapters.adapter_definition(code, "json_to_text")` between the
first Select and Authority: generic JSON cannot wire directly to required Text.
The adapter changes the tag without parsing, quoting or normalizing the string.
See [URL Parts](url-parts.md) and [value adapters](value-adapters.md).

With Text state `{"text":"HTTPS://User:Pass@[2001:DB8::1]:00443/a%2Fb?q=1#F"}`,
the final preview is Text `"2001:DB8::1"`, including JSON quotes. Authority still
exposes all six fields independently. Source publication, wiring, editing and
`runtime.evaluate({"node": authority_node, "port": "value"})` create no
occurrences. Preview evaluates pure values without external effects.

Capture Authority deliberately:

```python
args = {
    "target": {"node": authority_node, "port": "run"},
    "expected_definition": authority_definition_revision,
    "inputs": {}, "parent": None,
}
receipt = runtime.invoke({"id": "inspect-authority-1", "op": "execution.submit", "args": args})
# Check receipt.error, then the execution's separately recorded status.
execution_ref = receipt["refs"]["execution"]
execution = runtime.inspect(execution_ref)["body"]
saved = runtime.read({"kind": "execution_output", "execution": execution_ref, "port": "value"})
```

Only the target's occurrence is created. Submit Encode JSON separately to retain
the encoded host. Each occurrence keeps its consumed inputs, source/state and
definition revisions, retained code closure and result. Supplied userinfo remains
in the original input/result evidence; error sanitization does not redact that
deliberately retained source data.

Edit Text using `state.compare_set` with its current `expected_revision` and
`value={"text":"https://New.Example:00080/"}`. Preview shows the new fields;
a fresh command ID captures them. Closing/reopening preserves old input/result
evidence and revision pins. Inspection, restoration and exact accepted-command
replay do not evaluate leaves or create new occurrences. Reusing a command ID
with changed arguments returns `command_conflict`.

## Bounds and recovery

The helper request, complete direct-ABI observation map and complete tagged output
port map are validated and detached using public
`Limits(max_bytes=65536, max_depth=16, max_values=16384)`. Compact UTF-8 JSON
envelopes, map keys and escaping count toward inclusive limits. Output overhead
can reject an input that fits its request envelope. Unsupported types, subclasses,
cycles and nonfinite numbers are refused even in unused data. `execute_inspect`
checks the detached `Observation` against the public record schema before reading
Text. Every source needs a `kind`, a `ref` and a nonempty string `revision`.
A missing revision on even the last capture rejects the whole request with
`invalid_command`. Runtime's enclosing Observation and cumulative execution
budgets also apply.

Errors contain fixed payload-free messages: `invalid_command` for malformed
syntax/types, `invalid_utf8` for malformed Unicode, and `size_limit` for byte,
depth or value budgets. Nothing truncates, normalizes or silently substitutes
values. Missing inputs or wrong tags refuse Runtime admission with `missing_port`
or `invalid_command` and no occurrence.

A well-tagged override `{"input":{"kind":"text","value":"Private:Credential@host:bad"}}`
passes port admission but retains a failed Authority occurrence with null outputs
and a sanitized `invalid_command` error. Reading its output reports
`execution_unsuccessful`. Correct the upstream Text or supply a valid override
with a fresh command ID. The failed occurrence remains inspectable after reopen;
no retry or send happens automatically. An invalid upstream preview can instead
refuse a downstream submission before admission.

## Verify the installed node

From the checkout root in a fresh PowerShell session with the
[development dependencies](development.md), use the existing offline wheel
installer. It copies the candidate into a new scratch directory and installs
only there. Keep the wheel available for the digest and byte checks.

```powershell
$scratch = Join-Path $env:TEMP ("authority-" + [guid]::NewGuid())
python -B tests/test_base32_nodes.py $scratch
if ($LASTEXITCODE) { throw "Candidate installation failed" }
$env:PYTHONPATH = Join-Path $scratch "target"
python -m pytest tests/test_url_authority.py -q
```

If an import resolves under `src`, replace `PYTHONPATH` with the target alone
and start a fresh Python process. Clearing pytest's `pythonpath` option leaves
the environment variable in effect. The suite compares the checkout, installed
package and wheel bytes, checks FileStore and Runtime pins, and exercises
revision retention, recovery and replay across workspace reopen.
