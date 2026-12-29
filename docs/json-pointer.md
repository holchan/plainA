# JSON Pointer strings, literal tokens and Select paths

Use `plaina.json_pointer` to prepare RFC 6901 string representations for request
metadata, inspect supplied pointer Text as JSON token data, or verify an address
against a JSON document. The string codecs do no document lookup. None of these
operations resolves URIs or decodes URI fragments.

`encode_pointer(tokens)` accepts a built-in list of at most 32 built-in Unicode
strings. `decode_pointer(text)` accepts a built-in string and returns a fresh
list of strings. Numeric spellings are literal: `/01` decodes to `["01"]`.

| Tokens | Pointer Text |
| --- | --- |
| `[]` | `""` |
| `["a/b", "~key", "0", ""]` | `/a~1b/~0key/0/` |
| `[""]` | `/` |
| `["~1"]` | `/~01` |

Encoding escapes `~` as `~0` and `/` as `~1`. Decoding interprets each escape
once. Spaces, percent characters, empty keys, NUL, line endings and Unicode
code points are preserved without trimming, normalization or percent decoding.
Nonempty input must start with `/`; `#/a`, dangling `~` and escapes other than
`~0` and `~1` are invalid. A literal `#` inside a slash-prefixed token is allowed.

## Compose retained leaves

Capture the installed candidate module through FileStore, then call
`pointer_definition(code, "encode")` or `pointer_definition(code, "decode")`.
The factory detaches Code and the declaration; it does no publication, reads or
evaluation. Publish explicitly through `definition.put`. Runtime verifies the
retained source SHA-256 and installed artifact identity.

Both leaves have empty object state and defaults, pure behavior and `effects=[]`.
They declare required cardinality-one `input`, null-schema `run` action and
cardinality-one `value` output. Encode uses the existing generic tagged JSON
schema as input and tagged Text as output; Decode reverses those schemas.
An example Encode input is `{"kind":"json","value":["a/b","0"]}`.

Connect Text -> Decode Pointer -> existing Encode JSON for inspectable token
data. Connect Text -> existing Decode JSON -> Encode Pointer to prepare request
metadata. Preview, publication, wiring and editing create no occurrences and do
not activate attached effect sinks. Submit `execution.submit` to `run` to retain
an occurrence with exact consumed observations, definition/state revisions and
outputs. Upstream edits affect future explicit runs; previous evidence survives.

The following runnable example uses public commands and the installed module's
actual bytes. Run it against an installed wheel, as described in
[development](development.md).

```python
import hashlib
import importlib
from pathlib import Path

from plaina.definitions import text_definition
from plaina.json_pointer import pointer_definition
from plaina.runtime import open_workspace


def demo(workspace):
    counter = 0

    def invoke(runtime, op, args):
        nonlocal counter
        counter += 1
        receipt = runtime.invoke({"id": str(counter), "op": op, "args": args})
        assert receipt["error"] is None, receipt
        return receipt

    with open_workspace(workspace) as runtime:
        root = invoke(runtime, "composition.create", {"name": "Pointer metadata"})["refs"]["composition"]

        def publish(module_name, factory):
            source = Path(importlib.import_module(module_name).__file__)
            file = invoke(runtime, "file.reference", {"owner": root, "path": str(source)})["refs"]["file"]
            capture = invoke(runtime, "source.capture", {"file": file})["refs"]["capture"]
            body = factory({"source": capture, "sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
                            "artifact_sha256": runtime.describe()["artifact_sha256"], "entrypoint": "unused"})
            ref = invoke(runtime, "definition.put", {"body": body})["refs"]["definition"]
            return {"ref": ref, "revision": runtime.inspect(ref)["revision"]}

        text = publish("plaina.text", text_definition)
        decode = publish("plaina.json_pointer", lambda code: pointer_definition(code, "decode"))
        edits = [{"kind": "add", "child": {
            "key": key, "definition": definition, "settings": {}, "initial_state": initial}}
            for key, definition, initial in (("text", text, {"text": "/a~1b/~0key/0/"}),
                                             ("decode", decode, {}))]
        edits.append({"kind": "connect", "binding": {
            "source": {"child": "text", "port": "value"},
            "target": {"child": "decode", "port": "input"}, "order": 0, "read": "current"}})
        nodes = invoke(runtime, "graph.edit", {"composition": root,
            "expected_revision": runtime.inspect(root)["body"]["graph_revision"], "edits": edits})["refs"]
        assert runtime.evaluate({"node": nodes["decode"], "port": "value"})["value"] == {
            "kind": "json", "value": ["a/b", "~key", "0", ""]}
        request = {"id": "retain-pointer", "op": "execution.submit", "args": {
            "target": {"node": nodes["decode"], "port": "run"},
            "expected_definition": decode["revision"], "inputs": {}, "parent": None}}
        receipt = runtime.invoke(request)
        assert receipt["error"] is None
        read = {"kind": "execution_output", "execution": receipt["refs"]["execution"], "port": "value"}
        original = runtime.read(read)
        invoke(runtime, "state.compare_set", {"instance": nodes["text"],
            "expected_revision": runtime.inspect(nodes["text"])["body"]["state_revision"],
            "value": {"text": "/01/~01"}})
        fresh = runtime.invoke({**request, "id": "retain-edited-pointer"})
        assert fresh["error"] is None
        assert runtime.read({**read, "execution": fresh["refs"]["execution"]})["value"] == {
            "kind": "json", "value": ["01", "~1"]}
    with open_workspace(workspace) as runtime:
        assert runtime.read(read) == original
        assert runtime.invoke(request) == receipt
```

Saved-output reads and identical command replay do not reevaluate the codec or
activate consumers. Changed arguments under an old ID give `command_conflict`.
Always use a fresh ID for a deliberate run after editing.

## Select a check from a saved report

For a manifest address such as `/checks/1`, use `path_definition(code)` rather
than Decode Pointer. Publish it with the installed `plaina.json_pointer` capture
as above. This pure leaf has no effects or settings. Its `execute_path` entrypoint
accepts `document` (tagged JSON) and `pointer` (tagged Text). Its `value` output
has the exact tagged array schema required by Select's `path` input.

1. Choose the successful external execution Ref from its receipt. Set the
   [saved JSON reader](saved-outputs.md)'s `request` setting to tagged JSON with
   payload `{"execution":{"workspace":"workspace-id","object":"execution-id"},"port":"out.report"}`.
   Use the actual Ref, not the command ID or the producer instance.
2. Wire the reader's `value` to both `document` and Select's `input`. Connect a
   Text node containing the manifest address to `pointer`, and the resolver's
   `value` to Select's `path`. Use current-value wires throughout.
3. For `{"checks":["parse","sum","retain"],"01":"literal"}`, evaluating Select's
   `value` after reopening returns tagged JSON `"sum"` without submitting work.
   Run the resolver and Select separately to retain `["checks",1]` and `"sum"`
   with the original report Sources. Neither action invokes the external node.

The resolver calls `decode_pointer` once and checks each step. Object members
stay literal strings, so `/01` selects `"literal"`. Arrays require `0` or an
in-bounds ASCII decimal index with no leading zero. Missing members, traversal
through scalars, `/checks/01`, `/checks/-` and out-of-range indices fail with
`invalid_selection`. The empty pointer gives `[]` and selects the entire document.

If an address is invalid, run the resolver itself to retain the admitted failure
with null outputs. Select may instead refuse before admission while resolving
its inputs. Reopen, correct the Text, then submit fresh command IDs. Read the
old execution by its original Ref to inspect the failure; do not rerun the report.

## Check a manifest against a saved job

Publish `checklist_definition(code)` from the same installed module capture.
This pure leaf (`execute_checklist`) takes two generic tagged JSON inputs,
`document` and `pointers`. Its generic JSON `value` is an array with one record
per address, in order, including duplicates. `""` denotes the root even when
the document is null. An empty list returns `[]`.

1. Capture a UTF-8 File containing
   `["/native/status","/native/outputs","/native/outputs/report"]`.
   Set the [capture Text reader](capture-nodes.md)'s `capture` to the tagged
   capture Ref. Connect its `value` to Decode JSON's `input`, then Decode
   JSON's `value` to `pointers`. Editing the File does not change that capture.
2. Set the [saved JSON reader](saved-outputs.md)'s `request` to tagged JSON
   with the original execution Ref and `"port":"evidence"`, not `out.report`.
   Wire its `value` to `document`. Connect the checklist's `value` to
   [Projection](json-projection.md)'s `input` and set `path` to tagged JSON
   `["present"]`. Use current-value wires.
3. Preview Projection. With `native.status` equal to `"accepted"` and
   `native.outputs` equal to null, the result is `[true,true,false]`.
   Run the checklist itself to save these records:

```json
[
  {"pointer":"/native/status","present":true,"path":["native","status"]},
  {"pointer":"/native/outputs","present":true,"path":["native","outputs"]},
  {"pointer":"/native/outputs/report","present":false,"path":null}
]
```

The checklist only walks supplied JSON. It never follows a handle. Array
indices become integers; object keys such as `"0"` remain strings. Where the
single resolver would raise `invalid_selection`, the checklist reports
`present:false` with a null path. A malformed escape such as `/bad~2` or a
non-string instead fails the entire run. Capture a corrected manifest, change
the capture Ref and run with a new command ID; no prefix was saved.

To check for a later result, explicitly inspect the original job with its
provider, then change the saved reader's execution Ref to that inspection's
Ref. If `native.outputs.report` now exists, the same manifest projects to
`[true,true,true]`. Run the checklist again to retain a second result. After
reopening, read `execution_output` with the **first checklist execution Ref**
and port `value` for the original records. Neither preview nor historical
readback invokes or inspects the provider.

## Limits and failure recovery

The checklist accepts up to 128 pointers, each with at most 32 tokens.
The complete tagged request (`{"input": tagged_value}` for a codec, or
`document` and `pointer` or `pointers` together for document checks) is validated
and detached before conversion, including later/unused nested payload data.
The complete tagged output is validated under the same public serialization
`Limits(max_bytes=65536, max_depth=16, max_values=16384)`. JSON punctuation,
envelopes, keys and escaped characters consume budget. Expansion of `~` or `/`
can exceed the output budget even when the input fits. The 32-token limit is
inclusive. Runtime's own limits and persistence validation are unchanged.

Unsupported families, subclasses, cycles, nonfinite numbers, nonstring tokens
(including booleans and integers), malformed payloads and escapes produce
payload-free `invalid_command`. Invalid Unicode produces `invalid_utf8`;
token, byte, depth, value-count or numeric-conversion excess produces `size_limit`.
Errors never return partial or truncated output. Unknown factory operations use
`invalid_declaration`.

Missing or wrong tags refuse before occurrence admission. A well-typed but invalid
payload, such as `/valid/later~2` or tagged JSON `["ok",false]`, retains a failed
occurrence with null outputs. An accepted receipt alone does not mean success:
inspect execution status. Failed-output reads give `execution_unsuccessful`.
Correct the upstream producer and submit a fresh command ID; the failed evidence
remains after close/reopen. Source/artifact mismatches retain Runtime's ordinary
`integrity_error`/`invalid_version` publication refusals.

See [serialization](serialization.md), [node library](node-library.md) and
[Runtime](runtime.md) for the surrounding contracts.
