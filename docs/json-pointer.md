# JSON Pointer strings and literal tokens

Use `plaina.json_pointer` to prepare RFC 6901 string representations for request
metadata, or inspect supplied pointer Text as JSON token data. These operations
do no document lookup, URI-fragment decoding or reference resolution.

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

## Limits and failure recovery

The complete combined tagged request (`{"input": tagged_value}`) is validated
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
