# Edit an existing JSON value

Use `plaina.json_update.replace_value(document, path, replacement)` to revise one
existing value in a supplied JSON document and return the complete detached
document. This fills the gap between read-only Select and disjoint Merge: an
editable replacement can revise a reusable request without rebuilding unaffected
fields. The result is supplied JSON data. It does not edit a placed node, change
Runtime settings/state, adopt provider authority, or publish work.

```python
from plaina.json_update import replace_value

document = {"request": {"prompt": "draft", "temperature": 0},
            "meta": {"keep": [None, False, 0]}}
revised = replace_value(document, ["request", "prompt"], "Review release notes")
assert revised == {"request": {"prompt": "Review release notes", "temperature": 0},
                   "meta": {"keep": [None, False, 0]}}
assert document["request"]["prompt"] == "draft"

from plaina.json_update import remove_value

request = {"request": {"optional": None, "keep": False}, "tail": [1, 2, 3]}
assert remove_value(request, ["request", "optional"]) == {
    "request": {"keep": False}, "tail": [1, 2, 3]}
assert remove_value(request, ["tail", 1]) == {
    "request": {"optional": None, "keep": False}, "tail": [1, 3]}
assert request["request"]["optional"] is None
```

## Literal existing-only selection

`path` is a built-in list of at most 32 segments. Each segment must be a built-in
strict-Unicode string or a nonnegative built-in integer of at most 256 bits.
Booleans, subclasses, floats and implicit conversions are refused. Strings select
exact existing object keys; integers select exact existing array indices. For
example, `["rows", 1, "ok"]` replaces only the `ok` member of the second row,
preserving array length, order and duplicate rows. A numeric string selects an
object key, never an array index.

Empty, dotted, slash-containing and `__proto__` keys are literal. There is no
dot/slash parser, expression evaluation, recursive search or reference
dereferencing. An existing null can be replaced; a missing member is an error.
Missing keys, out-of-range indices and wrong intermediate containers fail the
whole operation. No parents, keys or array elements are added or removed. An
empty path replaces the root, including scalar/null roots and empty containers.

The helper detaches all operands before traversal. Its result preserves direct
object key order by assigning existing entries in place. Aliased input containers
become independently owned result containers. Changing a request, replacement or
result cannot rewrite another result. Untouched integers/floats and floating-zero
signs remain distinct, including nested metadata. Runtime normalizes object order;
a Runtime decode/update/encode graph makes no object-order or original JSON
spelling/whitespace guarantee.

## Complete validation and limits

Before selection, the helper validates and detaches the complete combined request
`{"document": document, "path": path, "replacement": replacement}` using
`plaina.serialization.Limits(max_bytes=65536, max_depth=16, max_values=16384)`.
The entire original document is checked even for empty-path replacement, and
unselected fields are checked too. The envelope's bytes, container level, keys
and values count toward these inclusive limits. Object keys count as value
occurrences. Each string must be strict Unicode; CRLF, NUL and supplementary
characters are allowed without normalization.

The complete assembled result must also fit the same limits. A separately valid
replacement can make the assembled document too deep and will be refused. Cycles,
unsupported types, subclasses, nonfinite numbers, unpaired surrogates and excess
selectors/bytes/depth/values or decimal-number conversion are refused without
partial output, truncation or mutation. Runtime's existing Observation,
cumulative evaluation and execution admission bounds still apply independently.

Helper/leaf errors have fixed payload-free messages and empty `refs`/`evidence`:

| Code | Meaning |
| --- | --- |
| `invalid_command` | Malformed JSON operands or path segment types. |
| `invalid_selection` | Missing selected member/index or wrong traversal container. |
| `invalid_utf8` | Invalid Unicode. |
| `size_limit` | Resource, selector or number-conversion excess. |

Keys, paths and document content never appear in these errors. A Runtime may
refuse malformed tagged inputs before calling the leaf, using its own sanitized
schema errors. Missing required inputs give `missing_port`; wrong settings tags
or malformed path payloads give `invalid_result`; incompatible submitted overrides
give `invalid_command`. These refusals create no execution. A well-typed missing
path, over-limit request or assembled-depth overflow reaches the transformation:
`execution.submit` can be locally accepted while the occurrence records `failed`,
the error above and `outputs: null`. Inspect the outcome, not just the receipt.
Runtime's existing JSON Schema integer rule admits integral floats such as `1.0`;
the helper still refuses them with `invalid_command` during transformation.

## Ordinary node envelopes

`update_definition(code)` returns a detached ordinary Python declaration selecting
`execute_update` through the existing retained leaf ABI. `code` is a public Code
record with `source` (capture Ref), `sha256`, `artifact_sha256` and `entrypoint`.
The builder replaces `entrypoint`, declares empty object state, no defaults,
`behavior: "pure"` and `effects: []`. Construction performs no registration,
source reads or evaluation. The caller captures source and publishes the
declaration with `definition.put`; Runtime verifies source digest and artifact.

All ports have cardinality `one`:

| Port | Direction/mode | Envelope |
| --- | --- | --- |
| `input` | in/value, required | `{"kind":"json","value": document}` |
| `path` | in/value, required | `{"kind":"json","value":["request","prompt"]}` |
| `replacement` | in/value, required | `{"kind":"json","value": replacement}` |
| `run` | in/action | Null-schema explicit occurrence action. |
| `value` | out/value | `{"kind":"json","value": complete_revised_document}` |

Generic JSON ports require exactly `kind` and `value`, `kind` is the constant
`"json"`, and payload schema is `{}`. The path port is structurally identical to
existing node-library Select: payload schema `{"type":"array","items":{"oneOf":
[{"type":"string"},{"type":"integer","minimum":0}]}}`. Selector count/bit limits
are enforced during transformation. A generic JSON producer cannot bind to this
narrow path schema just because its current value fits; use a tagged setting or
an ordinarily declared producer with the matching schema.

`execute_update(context, inputs)` consumes one Observation per value input:
`inputs["input"] == {"value": {"kind":"json","value": document}, "sources": [...]}`
(likewise for `path` and `replacement`). It returns
`{"value":{"kind":"json","value": complete_revised_document}}`. Runtime owns
the output Observation, consumed evidence and explicit occurrence retention.

## Compose, preview, capture and reopen

Compose editable Text -> existing Decode JSON -> Update -> existing Select and
Encode JSON. Connect a state-bearing ordinary JSON producer to `replacement`;
use `path: {"kind":"json","value":["request","prompt"]}`. Select reads the revised
prompt; Encode JSON formats the complete revised request. These are ordinary
replaceable nodes; no new runner, schema keyword, registry or provider is required.

The following example requires an installed candidate wheel with a non-null
artifact identity. It captures the actual installed Text/node-library/update
sources through FileStore/public commands and authors a small ordinary JSON
producer. It owns a temporary workspace and sends no external work.

```python
from copy import deepcopy
import hashlib
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

import plaina.json_update as update
import plaina.node_library as library
import plaina.text as text
from plaina.definitions import text_definition
from plaina.runtime import open_workspace


def command(runtime, operation, args):
    receipt = runtime.invoke({"id": uuid4().hex, "op": operation, "args": args})
    assert receipt["error"] is None, receipt
    return receipt["refs"]


with TemporaryDirectory() as directory:
    with open_workspace(directory) as runtime:
        artifact = runtime.describe()["artifact_sha256"]
        assert artifact is not None, "Use an installed wheel"
        root = command(runtime, "composition.create", {"name": "Request"})["composition"]

        def capture(module):
            path = Path(module.__file__).resolve()
            file = command(runtime, "file.reference", {"owner": root, "path": str(path)})["file"]
            source = command(runtime, "source.capture", {"file": file})["capture"]
            return {"source": source, "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
                    "artifact_sha256": artifact, "entrypoint": "unused"}

        def publish(body):
            ref = command(runtime, "definition.put", {"body": body})["definition"]
            return {"ref": ref, "revision": runtime.inspect(ref)["revision"]}

        update_code = capture(update)
        library_code = capture(library)
        definitions = {"text": publish(text_definition(capture(text))),
                       "update": publish(update.update_definition(update_code))}
        for operation in ("decode_json", "select", "encode_json"):
            definitions[operation] = publish(library.node_definition(library_code, operation))
        producer_source = b'''def execute(context, inputs):
    observed = context.runtime.read({"kind": "state_current", "instance": context.instance})
    return {"value": {"value": {"kind": "json", "value": observed["value"]["value"]["payload"]},
                      "sources": observed["sources"]}}
'''
        producer = update.update_definition(update_code)
        producer["ports"] = deepcopy(producer["ports"][-2:])
        producer["state"] = {"schema": {"type": "object", "required": ["payload"],
            "additionalProperties": False, "properties": {"payload": {}}}, "initial": {"payload": None}}
        producer["implementation"]["code"] = {
            "source": runtime.sources.retain(producer_source),
            "sha256": hashlib.sha256(producer_source).hexdigest(),
            "artifact_sha256": artifact, "entrypoint": "execute"}
        definitions["producer"] = publish(producer)
        edits = []
        for key, operation, settings, state in [
            ("document", "text", {}, {"text": '{"request":{"prompt":"draft","temperature":0},"meta":{"keep":[null,false,0]}}'}),
            ("decode", "decode_json", {}, None),
            ("replacement", "producer", {}, {"payload": "Review release notes"}),
            ("update", "update", {"path": {"kind":"json","value":["request","prompt"]}}, None),
            ("select", "select", {"path": {"kind":"json","value":["request","prompt"]}}, None),
            ("encode", "encode_json", {}, None),
        ]:
            child = {"key": key, "definition": definitions[operation], "settings": settings}
            if state is not None:
                child["initial_state"] = state
            edits.append({"kind": "add", "child": child})
        for source, target, port in [("document", "decode", "input"), ("decode", "update", "input"),
                                     ("replacement", "update", "replacement"),
                                     ("update", "select", "input"), ("update", "encode", "input")]:
            edits.append({"kind": "connect", "binding": {"source": {"child": source, "port": "value"},
                "target": {"child": target, "port": port}, "order": 0, "read": "current"}})
        nodes = command(runtime, "graph.edit", {"composition": root,
            "expected_revision": runtime.inspect(root)["body"]["graph_revision"], "edits": edits})
        expected = {"request": {"prompt": "Review release notes", "temperature": 0},
                    "meta": {"keep": [None, False, 0]}}
        assert runtime.evaluate({"node": nodes["update"], "port": "value"})["value"] == {
            "kind": "json", "value": expected}
        assert runtime.evaluate({"node": nodes["select"], "port": "value"})["value"]["value"] == "Review release notes"
        assert runtime.evaluate({"node": nodes["encode"], "port": "value"})["value"]["value"] == (
            '{"meta":{"keep":[null,false,0]},"request":{"prompt":"Review release notes","temperature":0}}')
        capture_command = {"id": uuid4().hex, "op": "execution.submit", "args": {
            "target": {"node": nodes["update"], "port": "run"}, "inputs": {}, "parent": None,
            "expected_definition": definitions["update"]["revision"]}}
        receipt = runtime.invoke(capture_command)
        assert receipt["error"] is None
        execution = runtime.inspect(receipt["refs"]["execution"])["body"]
        assert execution["status"] == "succeeded"
        output_request = {"kind": "execution_output", "execution": receipt["refs"]["execution"], "port": "value"}
        saved = runtime.read(output_request)
        assert saved["value"] == {"kind": "json", "value": expected}
        revision = runtime.inspect(nodes["replacement"])["body"]["state_revision"]
        command(runtime, "state.compare_set", {"instance": nodes["replacement"],
            "expected_revision": revision, "value": {"payload": "Corrected request"}})
        assert runtime.evaluate({"node": nodes["select"], "port": "value"})["value"]["value"] == "Corrected request"
        assert runtime.read(output_request) == saved
    with open_workspace(directory) as runtime:
        assert runtime.read(output_request) == saved
        assert runtime.inspect(receipt["refs"]["execution"])["body"] == execution
        assert runtime.invoke(capture_command) == receipt
```

Publication, placement, wiring, request edits and repeated current preview create
no occurrences or sink effects. Submit only Update's `run` to retain its own exact
complete result and consumed document/path/replacement Observations in declaration
order, with actual state and definition revisions. Those definitions pin the
retained code-source captures and artifact. Connected consumers/sinks are not
submitted. A file writer requires its own deliberate submission.

Use revision-checked `state.compare_set` for upstream Text or JSON producer edits.
Fresh preview and a fresh explicit Update occurrence use the corrected current
values; the original output and consumed evidence stay exact after close/reopen.
Read `execution_output` to retrieve saved output without reevaluation. Replay the
exact accepted command to retrieve its identical receipt without reevaluation or
a new occurrence; different arguments under that ID give `command_conflict`.

After a failed occurrence, correct the document, typed path producer/setting or
replacement and submit a fresh command ID. The earlier failure remains inspectable
after reopen; reading its output gives `execution_unsuccessful`. There is no
automatic retry, empty fallback or partially revised document.

The scoped tests build/install the candidate only in task-owned temporary
wheel/target directories, require an installed artifact and independently compare
installed module bytes with the candidate. With that isolated installed target
on `PYTHONPATH`, run:

```powershell
C:/wt/.venvs/f6b544f6baafc7423dd9/Scripts/python.exe -B -m pytest tests/test_json_update.py tests/test_node_library.py tests/test_serialization.py tests/test_definitions.py -q -p no:cacheprovider
```

## Remove one existing member

`remove_value(document, path)` returns the complete detached document with one
existing object key or array member deleted. Array deletion shifts following
members left once. It never substitutes null, creates parents or removes the
root. An empty path fails `invalid_selection`. Missing keys, out-of-range indices
and wrong traversal containers fail with the same code. The original request,
including the removed field, stays unchanged.

Removal uses the literal selector rules above: a nonempty built-in list of at
most 32 built-in strings or nonnegative built-in integers of at most 256 bits.
Booleans and subclasses are refused. Dots, slashes, empty strings and `__proto__`
remain literal keys; string `"0"` selects an object key, while integer `0` selects
an array index. There is no path-expression parser.

Before traversal, removal validates and detaches the complete combined envelope
`{"document": document, "path": path}` with
`Limits(max_bytes=65536, max_depth=16, max_values=16384)`. Removed subtrees and
later fields are validated in full. Before returning, the complete tagged output
`{"kind":"json","value": complete_document}` must fit those same limits.
Envelope keys and container levels count toward the limits. Cycles, nonfinite
numbers, malformed Unicode, unsupported types and budget overflow fail without
mutation or partial output. Unicode is preserved without normalization.

`removal_definition(code)` returns a detached ordinary pure declaration selecting
`execute_remove`, with empty state/defaults and no effects. It uses the same Code
record, source capture and publication process as Update. Its ports are `input`,
`path`, `run` and `value`, with the same envelopes and cardinalities as above;
there is no `replacement` port. `execute_remove(context, inputs)` consumes input
and path Observations and returns
`{"value":{"kind":"json","value": complete_document}}`. Runtime owns source,
state, topology, occurrence and output retention. Construction performs no reads
or registration. Removal shares the fixed payload-free JSON update error messages
and codes above. Runtime admission, cumulative budgets and effect rules apply.

Compose editable Text -> Decode JSON -> Remove -> existing Select and Encode
JSON. For the request in the first example, begin with the tagged path
`["request","missing"]` and explicitly run Remove. The accepted occurrence fails
`invalid_selection` with `outputs: null`. Correct its path setting to
`["request","optional"]`; preview shows `{"request":{"keep":false},"tail":[1,2,3]}`
without creating work. Select can read `["request","keep"]`; Encode JSON formats
the complete surviving request. Run with a fresh command ID to retain success.
Edit the upstream Text, then explicitly run with another fresh ID to capture its
new state revision. Replaying an earlier command ID returns its original receipt
without reevaluation. Reopening preserves both original outputs, the removed
input evidence, source/topology pins and the earlier failed occurrence. Reading
the failed occurrence's output gives `execution_unsuccessful`; correction does
not erase or retry that failure. Publication, wiring, preview and editing create
zero occurrences.

With the isolated candidate wheel target on `PYTHONPATH`, verify removal and
replacement together:

```powershell
C:/wt/.venvs/f6b544f6baafc7423dd9/Scripts/python.exe -m pytest tests/test_json_remove.py tests/test_json_update.py -q
```

The suites require installed candidate bytes, build a separate scratch wheel and
target, capture real module sources through FileStore commands, and reopen their
temporary workspaces. No package is installed into the shared dependency cache.
