# Select an optional JSON field with a fallback

`plaina.json_lookup.lookup_value(value, path, fallback)` returns the selected
literal value when present, or the complete supplied fallback when absent.
Present null, false, zero, empty strings, arrays and objects remain unchanged.
An empty path selects the complete input, including a scalar. Results are detached
from caller data; changing a result cannot change the input or fallback.

```python
from plaina.json_lookup import lookup_value

configuration = {"options": {"ready": False, "note": None}}
assert lookup_value(configuration, ["options", "ready"], True) is False
assert lookup_value(configuration, ["options", "note"], "unspecified") is None
assert lookup_value(configuration, ["options", "absent"], {"mode": "manual"}) == {"mode": "manual"}
assert lookup_value(42, [], None) == 42
```

Strings address exact object keys and nonnegative integers address array indices.
Empty keys, `__proto__`, dots and slashes are literal names. For example,
`["", "__proto__", "a/b", 1, "a.b"]` selects those five segments. A missing
key, out-of-range index or container/type mismatch means absent. Strings such as
`"0"` address object keys, never array indices. Reference-shaped JSON stays data;
Lookup does not dereference anything. Presence and selection reuse the public
`path_exists` and ordinary Select leaf semantics.

## Limits and errors

Input and fallback must be built-in JSON values. Path must be a built-in list
of at most 32 built-in strings or nonnegative built-in integers; integer indices
have at most 256 bits. Booleans are not indices. The complete combined request
`{"input": value, "path": path, "fallback": fallback}` is validated before
traversal, including unselected input and unused fallback data. The complete
tagged result `{"kind":"json","value":result}` is validated too. Both use public
serialization limits of 65536 UTF-8 bytes, 16 container levels and 16384 value
occurrences, including their wrappers and object keys. Runtime retains its own
existing observation and execution budgets.

Subclasses, cycles, unsupported values and nonfinite numbers raise `ApiError`
with `invalid_command`. Malformed selectors remain errors even after an absent
segment. Invalid Unicode uses `invalid_utf8`; byte, depth, value, path length
and index bit limits use `size_limit`. The message is always
`Literal JSON lookup rejected the request`, without request contents. Absence
uses the fallback and is not an `invalid_selection` error.

## Compose and retain an optional configuration

Capture the actual installed `plaina.json_lookup` module bytes through FileStore
(`file.create`, `source.capture`). Supply the retained source reference, SHA256
and installed wheel artifact hash to `lookup_definition(code)`. Publish with
`definition.put`, then place and connect children with `graph.edit`:

```text
editable Text -> Decode JSON -> Lookup -> Encode JSON
                               path     = ["options", "ready"]
                               fallback = {"mode":"manual","limits":[null,false,-0.0]}
```

Text uses `text_definition`; Decode JSON and Encode JSON use existing
`node_library.node_definition` operations `decode_json` and `encode_json`.
By default Lookup's required `input`, `path`, `fallback` and output `value` use ordinary
tagged generic JSON, e.g. `{"kind":"json","value":["options","ready"]}`.
It declares pure Python `execute_lookup`, `effects=[]`, empty object state,
empty defaults and a single null `run` action. Declarations and caller Code
are detached. No registry changes or special execution route are needed.

With Text `{"options":{"ready":false,"note":null}}`, Encode JSON previews
the text `false`. A lookup of `note` returns null rather than fallback. Changing
Text to `{"options":{}}` previews
`{"limits":[null,false,-0.0],"mode":"manual"}` (Runtime canonically orders
object keys). Construction, wiring, state
editing and preview create zero executions.

Deliberately submit `execution.submit` to Lookup's `run` action to retain its
exact consumed observations, upstream Text state and definition revisions,
source capture/digest and result. A fresh command after the Text edit retains
the fallback; the first occurrence still contains false and its original input.
Closing/reopening preserves both. Replaying the exact accepted command ID and
body returns its original receipt without evaluating any leaf.

A well-tagged path `["options", true]` is admitted but fails semantically with
`invalid_command`, exact inputs and no output. Correct the path to
`["options", "note"]` and use a fresh command ID: the result is null and the
failed occurrence remains readable after reopening. Wrong-tag inputs or any
missing required input are refused before admission and create no occurrence.
Do not retry a corrected body under an already accepted command ID.

## Route by the native status of this occurrence

Graph bindings compare port schemas exactly. For an external operation, take the
whole tagged schema from the published `evidence` port, not just its payload:

```python
from plaina.json_lookup import lookup_definition

ports = runtime.inspect(provider_definition["ref"])["body"]["ports"]
evidence_type = next(port["type"] for port in ports if port["id"] == "evidence")
lookup = lookup_definition(code, input_schema=evidence_type)
```

`input_schema` must be a supported, closed object schema requiring exactly
`kind` (constant `json`) and `value`. Lookup validates the entire schema,
including local `$defs` and references, and copies it unchanged to `input` only.
`path`, `fallback` and `value` stay generic. The same literal selection, limits
and distinction between absent and null apply.

Give the composition its own `run` action. Route `$entry.run` to `provider.run`,
bind `provider.evidence` to `lookup.input` with `read: "result"`, and set the
tagged JSON settings `path` to `["native", "status"]` and `fallback` to
`"unreported"`. Add two actions from `provider.$succeeded`:

| Gate on `lookup.value` | Target |
| --- | --- |
| equals `"running"` | `pending.run` |
| equals `"succeeded"` | `complete.run` |

`$succeeded` means the local leaf captured evidence, not that the provider
finished. A running job keeps its native handle for review. A lost acknowledgement
leaves `dispatch` and `native.status` at `"unknown"`; neither marker runs.
Reconcile the original request before considering another dispatch. Missing or
null status also selects neither marker.

The result binding reads only the provider child of this invocation. Previewing
Lookup without that frame returns `activation_required`, even after a previous
run. After reopening, inspect the child execution's `parent` and read its saved
output rather than previewing or running it again. Reposting the same command ID
and body returns the saved receipt without another call.

## Verify an isolated installed candidate

From the assigned checkout, use the configured Python interpreter. The following
PowerShell commands build from an owned scratch copy and install only into an
isolated target, never into a shared dependency environment:

```powershell
$python = (Resolve-Path .venv/Scripts/python.exe).Path
$scratch = Join-Path $env:TEMP "plaina-lookup-$([guid]::NewGuid().ToString('N'))"
New-Item -ItemType Directory "$scratch/source" | Out-Null
Copy-Item pyproject.toml,README.md,MANIFEST.in,LICENSE "$scratch/source"
Copy-Item src "$scratch/source/src" -Recurse
& $python -I -m pip wheel --no-index --no-deps --no-build-isolation --wheel-dir "$scratch/wheels" "$scratch/source"
$wheel = (Get-ChildItem "$scratch/wheels/*.whl").FullName
& $python -I -m pip install --no-index --no-deps --no-compile --target "$scratch/target" $wheel
$env:PYTHONPATH = "$scratch/target"
$env:PYTHONDONTWRITEBYTECODE = "1"
& $python -B -m pytest -q -p no:cacheprovider tests/test_json_lookup.py tests/test_native_status_route.py --basetemp "$scratch/tests"
```

Tests require the actual wheel file to remain available. They independently hash
it, compare wheel and installed module bytes with the candidate source, and
check Runtime's artifact identity. They exercise the literal results, combined
limits, real source captures, retained graph workflow, recovery and refusals
described above. The routing tests use loopback HTTP for preview and readback,
closing the server before opening Runtime with a deterministic provider binding.
They make no live provider calls. A source-only import cannot satisfy this check.
