# Data transformation nodes

`plaina.node_library.node_definition(code, operation)` builds ordinary immutable
Runtime definition bodies. Publish them with `definition.put`, place them with
`graph.edit`, and connect their value ports. There is no separate registry or
executor. All ten operations are pure, have empty instance state, declare no
effects, and make no network, model or process calls. Construction and editing
do not activate work.

## Ports and values

Each node has one output named `value` and an ordinary input action named `run`
with cardinality `one` and schema `{"type":"null"}`. The action explicitly retains
one transformation occurrence through `execution.submit`; no custom sink is
needed. Value ports remain pure and composable. Value inputs and outputs use the
Runtime's tagged Values: text is `{"kind":"text","value":"..."}` and JSON is
`{"kind":"json","value":...}`. A JSON string remains a JSON Value; it is not
implicitly converted to a text Value.
Runtime detaches and normalizes JSON records, so object key order and original
JSON spelling/whitespace are not preserved by a decode/encode graph.

Declarations list the value inputs first, then `run`, then the `value` output.
The first value input and final output remain available to declaration consumers
that specialize or copy their schemas. Existing value ports keep their relative
order.

| Operation | Inputs | Output / behavior |
| --- | --- | --- |
| `decode_json` | `input`: one text | JSON: parse one strict JSON document. |
| `encode_json` | `input`: one JSON | Text: compact JSON with Unicode preserved. |
| `encode_text` | `input`: one text | JSON array of integer UTF-8 octets (0–255). |
| `decode_text` | `input`: one JSON octet array | Text: strict UTF-8, without replacement or trimming. |
| `select` | `input`: one JSON; `path`: one JSON array of strings/nonnegative integers | JSON: select nested object keys/array indices. Empty path returns the entire input. |
| `object` | `key`: one text; `input`: one JSON | JSON object containing exactly one member: the literal key mapped to the input payload. |
| `collect` | `items`: many JSON | JSON array of payloads, preserving order, duplicates, nulls and nested arrays. |
| `concat` | `items`: many JSON arrays | JSON array: concatenate exactly one level. |
| `merge` | `items`: many JSON objects | JSON object: merge disjoint keys; duplicate keys fail even when values agree. |
| `length` | `input`: one JSON array, object or string | JSON number: array element count, object member count or string Unicode code-point count. |

An unbound `many` input produces `[]` for `collect`/`concat` and `{}` for `merge`.
Bindings use unique integer `order` values, independent of insertion order.
The Runtime supplies a many input as one Observation whose payload is an array
of tagged Values. These adapters consume that actual ABI. Explicit submission
of many inputs (including overrides on `run` submission) is unsupported by Runtime
and returns `unsupported_operation`; use graph bindings. Outputs always
have cardinality `one`, including JSON array outputs.

Use `path: {"kind":"json","value":["rows",0,"name"]}` in instance settings or
bind a compatible path output. Segments are literal: a slash or dot in a key
has no special meaning. Numeric strings select object keys; integer segments
select array indices. Negative indices, booleans and implicit coercions are
unsupported. Missing and null remain distinct: selecting a present null succeeds;
selecting an absent key fails. There is no fallback value, recursive search,
expression evaluator, filtering language or implicit reference dereferencing.

Before traversal, `select` applies the default strict serialization budgets
separately to the complete input and path. An invalid unselected member or later
path segment still fails validation when the first key is missing.
Invalid Unicode, non-finite numbers, cycles, unsupported nested values and budget
violations fail even when the selected field is valid. For valid JSON, malformed
path segments report `invalid_path` to direct leaf callers. Traversal can report
`missing_key`, `invalid_index` or `invalid_selection`. An empty path validates
and returns the entire input.
Selected containers are detached, so editing a returned value cannot change the
supplied observations. Integer and float types, including floating signed zero,
are preserved. Runtime admission and captured Error mapping still apply as
described below.

Graph compatibility uses Runtime's structural schema comparison. General JSON
ports share the same schema, with member shape checks for `concat` and `merge`
at consumption. Octet and path ports have narrower schemas; a general JSON
output cannot be connected to them solely because its current value happens to
fit. Supply a tagged setting or an explicitly typed producer. Text ports match
the existing Text/Join declarations.

For `object`, supply `key: {"kind":"text","value":"title"}` and
`input: {"kind":"json","value":false}` to obtain
`{"kind":"json","value":{"title":false}}`. Either input can instead be bound
from an ordinary compatible output. Empty, Unicode, dotted, slash-containing and
`__proto__` keys are ordinary literal keys. Construction does not interpret paths,
evaluate expressions, coerce values, merge objects or dereference references.
Null, false, zero, arrays and nested objects remain distinct JSON payloads.
Connect several `object` outputs to `merge.items` to assemble a larger object;
duplicate constructed keys fail at `merge`, even when their values agree.

`length` accepts only built-in lists, dicts and strings. Empty containers and
strings return integer `0`; duplicates and nested values each count as one array
element. Object keys, including `__proto__` and Unicode keys, are literal members;
the count does not traverse keys or resolve paths. String length counts code
points: `"A🚀e\u0301\u0000\r\n"` has length `7`, including the combining mark,
NUL and both line-ending characters. It does not count bytes or grapheme clusters.
Null, booleans, numbers, subclasses and other containers are rejected without
coercion or a fallback count.

The required `input` uses the generic tagged JSON schema. The `value` output uses
`{"kind":"json","value":<number>}`, with payload schema `{"type":"number"}`
matching the existing arithmetic/comparison inputs. The count itself is an exact
built-in integer. Connect `collect.value` or `merge.value` to separate `length`
nodes to count collected values or merged members.

For a count-to-comparator composition, publish the captured `node_library.py`
source with `node_definition(code, "decode_json")` and
`node_definition(code, "length")`, and the captured `math_nodes.py` source with
`plaina.math_nodes.math_definition(math_code, "greater_than")`. Place and wire:

```text
Text.value → decode_json.input
decode_json.value → length.input
length.value → greater_than.left
greater_than.right setting: {"kind":"json","value":2}
```

Text state `{"text":"[1,1,null]"}` previews count `3` and comparison `true`.
Changing it to `{"text":"[]"}` previews `0` and `false`. Submit `length.run`
to retain just the count occurrence, or `greater_than.run` to retain the
comparison and its consumed count. Neither action activates a connected
consumer. Preview, wiring and state edits submit no execution.

## Preview and explicitly capture a composition

From the repository, make `src` importable (`$env:PYTHONPATH = 'src'` in
PowerShell) or use an installed package containing these modules. The following
example captures actual adapter source, gives two independently parsed values
named fields, merges the objects and serializes the result through real Runtime.
It previews without creating an execution, explicitly captures the formatter's
result, then reads that occurrence after closing and reopening the workspace.
It owns a temporary workspace and removes it after closing the host.

```python
import hashlib
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

import plaina.node_library as library
from plaina.runtime import open_workspace


def accepted(runtime, operation, args):
    receipt = runtime.invoke({"id": uuid4().hex, "op": operation, "args": args})
    if receipt["error"] is not None:
        raise RuntimeError(receipt["error"])
    return receipt["refs"]


with TemporaryDirectory() as directory:
    with open_workspace(directory) as runtime:
        source = Path(library.__file__).read_bytes()
        code = {
            "source": runtime.sources.retain(source),
            "sha256": hashlib.sha256(source).hexdigest(),
            "artifact_sha256": runtime.describe()["artifact_sha256"] or "a" * 64,
            "entrypoint": "unused",  # node_definition selects the entrypoint
        }
        definitions = {}
        for operation in ("decode_json", "object", "merge", "encode_json"):
            ref = accepted(runtime, "definition.put", {
                "body": library.node_definition(code, operation)})["definition"]
            definitions[operation] = {"ref": ref, "revision": runtime.inspect(ref)["revision"]}
        root = accepted(runtime, "composition.create", {"name": "Report"})["composition"]
        placements = [
            ("names", "decode_json", {"input": {"kind": "text", "value": '["Ada","Lin"]'}}),
            ("flag", "decode_json", {"input": {"kind": "text", "value": 'false'}}),
            ("first", "object", {"key": {"kind": "text", "value": "names"}}),
            ("second", "object", {"key": {"kind": "text", "value": "a/b"}}),
            ("fields", "merge", {}),
            ("format", "encode_json", {}),
        ]
        edits = [{"kind": "add", "child": {"key": key, "definition": definitions[operation],
                                            "settings": settings}}
                 for key, operation, settings in placements]
        for source_key, target_key, port, order in [
            ("names", "first", "input", 0), ("flag", "second", "input", 0),
            ("second", "fields", "items", 20), ("first", "fields", "items", 10),
            ("fields", "format", "input", 0),
        ]:
            edits.append({"kind": "connect", "binding": {
                "source": {"child": source_key, "port": "value"},
                "target": {"child": target_key, "port": port}, "order": order, "read": "current"}})
        nodes = accepted(runtime, "graph.edit", {"composition": root,
            "expected_revision": runtime.inspect(root)["body"]["graph_revision"], "edits": edits})
        result = runtime.evaluate({"node": nodes["format"], "port": "value"})
        assert result["value"] == {"kind": "text", "value": '{"a/b":false,"names":["Ada","Lin"]}'}
        assert {"kind": "definition", **definitions["object"]} in result["sources"]

        # The caller owns the command ID and retains the exact command for retry.
        capture_command = {"id": uuid4().hex, "op": "execution.submit", "args": {
            "target": {"node": nodes["format"], "port": "run"},
            "expected_definition": definitions["encode_json"]["revision"],
            "inputs": {}, "parent": None}}
        receipt = runtime.invoke(capture_command)
        assert receipt["error"] is None  # durable local acceptance
        execution = runtime.inspect(receipt["refs"]["execution"])["body"]
        assert execution["status"] == "succeeded"  # separate execution outcome
        assert execution["inputs"]["input"]["value"] == {
            "kind": "json", "value": {"a/b": False, "names": ["Ada", "Lin"]}}
        request = {"kind": "execution_output", "execution": receipt["refs"]["execution"], "port": "value"}
        saved = runtime.read(request)
        assert saved["value"] == {"kind": "text", "value": '{"a/b":false,"names":["Ada","Lin"]}'}
        assert {"kind": "definition", **definitions["object"]} in saved["sources"]

    with open_workspace(directory) as runtime:
        assert runtime.read(request) == saved  # historical read, no evaluation
        assert runtime.inspect(receipt["refs"]["execution"])["body"] == execution
        assert runtime.invoke(capture_command) == receipt  # no second occurrence
```

The example's `a` digest is an explicit author pin for a source checkout with no
installed artifact identity; it is not evidence of a built wheel. Installed
hosts must use their reported artifact hash. `code` must name an immutable
UTF-8 source capture of `node_library.py` with the matching SHA256. The builder
returns detached data, overwrites `entrypoint`, and leaves publication/integrity
validation to Runtime. `runtime.sources.retain` is the current host's Python
capture boundary; hosts without source support cannot publish these leaves.

Captured source imports the installed `plaina.api` and `plaina.serialization`.
Runtime pins the adapter bytes and host artifact, not a recursively captured
dependency environment. See [runtime](runtime.md) for installed-artifact,
trusted-Python and reopening limits.

## Revisions, errors and limits

Adapters return Values; Runtime adds the consumed input sources and definition
revision to output Observations. Selection/formatting do not promote data into
instructions or overwrite its provenance. Current evaluation recomputes using
current upstream state and creates no occurrence. Submit a node's `run` action to
capture its resolved inputs and result; inspect the returned execution reference
for its consumed Observations and outcome, and use `execution_output` to read the
saved output. Later edits affect current evaluation and new submissions, while
the saved occurrence retains its original values and source revisions after
reopening. Connecting a value consumer does not activate it: capturing a formatter
does not run a connected file writer. Submit the writer independently when wanted.

Reuse the exact caller-owned command ID and arguments to retrieve its identical
receipt without reevaluating inputs or creating another execution. Changed
arguments with the same ID return `command_conflict`. Use a fresh ID for a new
occurrence, including a retry after correcting failed input. Reopening, preview,
publication, placement, connection and autosave never submit `run` automatically.
Existing persisted value-only declarations remain unchanged and return
`missing_port` on `run`; publish the new declaration and explicitly adopt it with
`graph.edit` (`kind: "adopt"`) to enable capture on that instance.

Unframed preview failures retain the existing safe codes, such as `invalid_json`,
`duplicate_key`, `invalid_unicode`, `invalid_utf8`, `non_finite_number`,
`byte_limit`, `depth_limit` and `value_limit`. Selection reports `missing_key`,
`invalid_index` or `invalid_selection`. Collection member-shape errors report
`invalid_collection`; merge collisions report `duplicate_key`. Runtime returns
its own schema/type errors before calling the adapter when a tagged input is
incompatible. Missing required inputs return `missing_port`; incompatible settings
return `invalid_result`, while incompatible submitted single-input overrides
return `invalid_command`. These pre-admission refusals create no execution/output.
Unknown operation names raise `ApiError` with `invalid_declaration`.

A well-typed input can be invalid for the transformation: malformed JSON, invalid
UTF-8, an absent selection, a non-array concat member or a duplicate merge key.
Direct `run` submission can then be locally accepted (`receipt.error is None`)
while the execution records `status: "failed"`, its sanitized transformation error
and no output. Runtime's persisted Error vocabulary is closed: leaf-specific
codes such as `invalid_json`, `missing_key`, `invalid_collection` and `duplicate_key`
become `invalid_result` with message `Data transformation rejected: <code>` during
execution. Supported Runtime codes such as `invalid_utf8` remain unchanged;
unframed preview retains the original leaf-specific codes. Inspect that outcome;
reading its output returns `execution_unsuccessful`. An error while resolving an upstream transform instead
refuses the downstream submission before admission. Errors contain no input
payloads. Fix the input or binding and explicitly retry with a fresh ID; the old
failed occurrence stays inspectable and no node retries automatically.

For `length`, a well-typed JSON scalar previews `invalid_length_input` with the
fixed message `Length requires an array, object, or string`. Direct `length.run`
is accepted but records a failed execution with null outputs and
`invalid_result`, message `Data transformation rejected: invalid_length_input`.
For example, Text state `{"text":"17"}` decodes successfully but cannot be
counted. Change it to `{"text":"[\"ok\",null]"}` and submit with a fresh command
ID to retain count `2`. The failed occurrence and earlier successful counts keep
their original consumed values and source revisions after reopening. Replaying
an accepted command returns its original receipt and never retries the failure.

The existing [serialization limits](serialization.md#resource-limits) apply:
1 MiB UTF-8, 64 container levels and 100,000 value occurrences by default.
Object and collection outputs use the same codec validator, including the extra
container, key and value occurrences added by `object`. For `select`, the input
`{"keep":7,"discard":[]}` contains five occurrences including both keys.
With 99,995 zeros in `discard`, path `["keep"]` still selects `7` because the
path has its own budget. One more zero exceeds the input limit.
Runtime can admit this request, but the captured execution fails with
`invalid_result` and message `Data transformation rejected: value_limit`.
These nodes have fixed limits. Runtime also enforces its own cumulative
retained-value and envelope bounds. An octet array costs more than raw bytes and
may reach those bounds before the text codec's byte ceiling. No streaming,
base64 or arbitrary binary Value is supplied. Operations do not mutate input
containers; callers of the trusted leaf ABI must not mutate them concurrently.
Before counting, `length` validates the entire supplied payload against these
same strict finite JSON, Unicode and resource limits, including all nested
members and the encoded JSON byte size. A small outer collection containing an
invalid or oversized member fails; it never produces a partial or truncated
successful count. The generic input schema does not bypass validation. Runtime
may reject malformed records or large envelopes before the adapter is called.

Run the behavioral checks with the configured Python environment:

```powershell
$env:PYTHONPATH = 'src'
python -m pytest tests/test_node_library.py -q
```

Tests exercise actual Runtime graphs, SQLite/FileStore capture retention,
ordered many bindings, invalid inputs, source digests, source-state revisions,
explicit activation replay, saved outputs after reopening, and the example above.
