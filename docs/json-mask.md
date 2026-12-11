# Select array members with boolean decisions

`plaina.json_mask.mask_values(values, mask)` applies an independently supplied
boolean decision to each complete array member. For
`[{"id":"a"},{"id":"b"},{"id":"a"}]` and `[True, False, True]` it returns
`[{"id":"a"},{"id":"a"}]`. Empty arrays return `[]`. True positions keep
source order, duplicates, nested data, nulls, booleans, integer/float types and
floating zero signs. Returned containers are detached, including repeated aliases.
Reference-shaped JSON remains opaque data.

Both operands must be built-in lists of equal length, at most 1024 each. Every
mask member must be an exact built-in boolean: numeric `1`, `0`, null and strings
are refused. There is no truthiness conversion, matching by key, sorting,
per-member execution or implicit fetching.

The complete combined request `{"values": values, "mask": mask}` is validated
and detached before selection through public serialization
`Limits(max_bytes=65536, max_depth=16, max_values=16384)`. Unselected and later
data must be valid even for an all-false mask. The complete result envelope
`{"kind":"json","value": selected_array}` is validated with the same limits.
Budgets include UTF-8 bytes, punctuation, wrapper containers, object keys and
every value occurrence. Limits are inclusive; excess fails without truncation.
Runtime's observation and cumulative execution budgets apply unchanged.

Failures raise payload-free `ApiError` records with message
`JSON boolean mask rejected the request` and empty `refs` and `evidence`:

| Code | Meaning |
| --- | --- |
| `invalid_command` | Wrong operand shape, non-boolean decision, unsupported type/subclass, cycle or nonfinite number |
| `invalid_selection` | Different array lengths |
| `invalid_utf8` | Malformed Unicode in either array, including unused members or keys |
| `size_limit` | Array count, combined bytes/depth/value occurrences, integer conversion or tagged result excess |

Validation of serialized data precedes decision and length checks. Do not mutate
inputs during a call. Failure never returns a partial selection or changes inputs.

## Ordinary node contract

`mask_definition(code)` returns a detached, empty-state, pure definition with
`effects=[]` and no defaults. Its required single value inputs are `input` and
`mask`; its single value output is `value`. All three use the existing generic
tagged JSON schema, with unrestricted payload schema. `run` is the single null
action. Payload shape is checked when consumed; missing inputs and wrong tags
are refused before occurrence admission. The factory selects `execute_mask`
without modifying the caller's Code record or registering anything.

`execute_mask(context, inputs)` consumes ordinary Observations
`{"value": {"kind":"json","value": ...}, "sources": [...]}` and returns
`{"value": {"kind":"json","value": selected_array}}`. Publish actual installed
module bytes using FileStore's `file.create` and `source.capture`; Code retains
that capture, its SHA-256 and the host's non-null installed artifact identity.
See [Runtime](runtime.md), [files](files.md) and [node library](node-library.md).

## Executable composition and correction

Run this example with an installed wheel from a writable scratch directory. It
creates a temporary workspace and composes two editable Text nodes through Decode
JSON into Mask, then into existing Encode JSON. Text and JSON schemas match the
existing nodes exactly. Construction, publication, wiring, editing and preview
create no occurrences or external effects. Only an explicit run retains work;
attached consumers remain inactive until independently submitted.

```python
import hashlib
import importlib
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from plaina import json_mask, node_library
from plaina.definitions import text_definition
from plaina.runtime import open_workspace


def invoke(runtime, op, args, identity=None):
    receipt = runtime.invoke({"id": identity or uuid4().hex, "op": op, "args": args})
    assert receipt["error"] is None, receipt
    return receipt


def publish(runtime, root, module, factory):
    data = Path(module.__file__).read_bytes()
    file = invoke(runtime, "file.create", {"owner": root,
        "relative_path": Path(module.__file__).name, "content": data.decode("utf-8"),
        "encoding": "utf-8", "immutable": True})["refs"]["file"]
    capture = invoke(runtime, "source.capture", {"file": file})["refs"]["capture"]
    code = {"source": capture, "sha256": hashlib.sha256(data).hexdigest(),
        "artifact_sha256": runtime.describe()["artifact_sha256"], "entrypoint": "unused"}
    ref = invoke(runtime, "definition.put", {"body": factory(code)})["refs"]["definition"]
    return {"ref": ref, "revision": runtime.inspect(ref)["revision"]}, code


def wire(source, target, port="input"):
    return {"kind": "connect", "binding": {"source": {"child": source, "port": "value"},
        "target": {"child": target, "port": port}, "order": 0, "read": "current"}}


def set_text(runtime, node, text):
    invoke(runtime, "state.compare_set", {"instance": node,
        "expected_revision": runtime.inspect(node)["body"]["state_revision"],
        "value": {"text": text}})


def saved_output(receipt):
    return {"kind": "execution_output", "execution": receipt["refs"]["execution"], "port": "value"}


with TemporaryDirectory(dir=".") as scratch:
    workspace = Path(scratch) / "workspace"
    with open_workspace(workspace) as runtime:
        root = invoke(runtime, "composition.create", {"name": "Selected batch"})["refs"]["composition"]
        text, _ = publish(runtime, root, importlib.import_module("plaina.text"), text_definition)
        mask, _ = publish(runtime, root, json_mask, json_mask.mask_definition)
        decode, library_code = publish(runtime, root, node_library,
            lambda code: node_library.node_definition(code, "decode_json"))
        ref = invoke(runtime, "definition.put", {"body":
            node_library.node_definition(library_code, "encode_json")})["refs"]["definition"]
        encode = {"ref": ref, "revision": runtime.inspect(ref)["revision"]}
        nodes = [("records", text, {"text": '[{"id":"a"},{"id":"b"},{"id":"a"}]'}),
                 ("decisions", text, {"text": "[true,false,true]"}),
                 ("decode", decode, {}), ("decode_mask", decode, {}),
                 ("mask", mask, {}), ("encode", encode, {})]
        edits = [{"kind": "add", "child": {"key": key, "definition": definition,
            "settings": {}, "initial_state": state}} for key, definition, state in nodes]
        edits += [wire("records", "decode"), wire("decisions", "decode_mask"),
                  wire("decode", "mask"), wire("decode_mask", "mask", "mask"), wire("mask", "encode")]
        refs = invoke(runtime, "graph.edit", {"composition": root,
            "expected_revision": runtime.inspect(root)["body"]["graph_revision"], "edits": edits})["refs"]
        selected = {"kind": "json", "value": [{"id": "a"}, {"id": "a"}]}
        assert runtime.evaluate({"node": refs["mask"], "port": "value"})["value"] == selected
        assert runtime.evaluate({"node": refs["encode"], "port": "value"})["value"] == {
            "kind": "text", "value": '[{"id":"a"},{"id":"a"}]'}
        args = {"target": {"node": refs["mask"], "port": "run"},
                "expected_definition": mask["revision"], "inputs": {}, "parent": None}
        first = invoke(runtime, "execution.submit", args, "first-selection")
        original = runtime.read(saved_output(first))
        assert original["value"] == selected

        # A later numeric 1 refuses the whole leaf request, retaining no outputs.
        set_text(runtime, refs["decisions"], "[true,false,1]")
        bad = invoke(runtime, "execution.submit", args, "invalid-decisions")
        failure = runtime.inspect(bad["refs"]["execution"])["body"]
        assert failure["status"] == "failed" and failure["outputs"] is None
        assert failure["error"]["code"] == "invalid_command"
        set_text(runtime, refs["decisions"], "[false,true,false]")
        corrected = invoke(runtime, "execution.submit", args, "corrected-decisions")
        assert runtime.read(saved_output(corrected))["value"] == {"kind": "json", "value": [{"id": "b"}]}

    with open_workspace(workspace) as runtime:
        assert runtime.read(saved_output(first)) == original
        assert runtime.inspect(bad["refs"]["execution"])["body"] == failure
        assert runtime.read(saved_output(bad))["error"]["code"] == "execution_unsuccessful"
        assert runtime.read(saved_output(corrected))["value"] == {"kind": "json", "value": [{"id": "b"}]}
        assert invoke(runtime, "execution.submit", args, "first-selection") == first
```

An accepted command receipt does not establish leaf success: inspect execution
`status`, `error` and `outputs`. Consumed inputs retain their original Text state,
definition revisions and captured code. Later edits apply to fresh previews and
fresh commands. Saved-output reads and accepted-command replay do not reevaluate
the graph; reusing an ID with different arguments fails `command_conflict`.
Correct data and submit a fresh command ID; the earlier failed evidence remains
unchanged with null outputs, including after close/reopen.

## Verification

Build the candidate wheel into a dedicated temporary target following
[development](development.md), and set `PYTHONPATH` to that target. Do not install
into a shared dependency environment. From the checkout, run:

```powershell
python -m pytest tests/test_json_mask.py -q
```

The suite requires installed candidate imports, compares installed source bytes
to the checkout, builds/probes a separate wheel target, verifies artifact identity,
publishes retained source through real FileStore/Runtime commands and executes
the example above. It uses literal expected selections, exact limit boundaries,
SQLite preimages, real close/reopen, replay evaluation observers with positive
controls, and a connected filesystem sink to check effect cardinality.
