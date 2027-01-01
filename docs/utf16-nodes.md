# Explicit-endian UTF-16 nodes

Use `plaina.utf16_nodes` to interpret supplied protocol octets as Text, or encode
Text for existing [hex](hex-nodes.md) and [base64](base64-nodes.md) ports. These
pure leaves perform no file, provider or publication I/O. The UTF-8 nodes retain
their existing behavior.

`encode_utf16(text, byte_order)` and `decode_utf16(octets, byte_order)` require
exactly `"little"` or `"big"`. There is no default, native byte order or encoding
guess. Text must be a built-in `str` of Unicode scalar values; octets must be a
built-in list of built-in integers from 0 through 255. Booleans, subclasses,
iterators and invalid later members are rejected before bytes conversion.
Callers must not mutate operands during validation; returned values are detached.

Empty Text encodes to `[]`. `"A\U0001f680"` encodes to
`[65,0,61,216,128,222]` in little order and `[0,65,216,61,222,128]` in big order.
No BOM is inserted, removed or interpreted as an endianness switch. For example,
`decode_utf16([255,254,65,0], "little") == "\ufeffA"`. NUL, CRLF, whitespace and
decomposed Unicode remain exact content without normalization or replacement.

## Runnable public composition

Install a candidate wheel, then run this Python example in a fresh directory.
It creates a `protocol` workspace and captures the actual installed module bytes
using public FileStore-backed Runtime commands. The wheel's non-null artifact
identity is required. An editable install cannot establish that pin.

```python
import hashlib
from pathlib import Path
import uuid

from plaina.runtime import open_workspace
from plaina.definitions import text_definition
from plaina.utf16_nodes import utf16_definition
from plaina.hex_nodes import hex_definition
import plaina.utf16_nodes as utf16
import plaina.hex_nodes as hexadecimal
import plaina.text as text_module

workspace_path = Path.cwd() / "protocol"
with open_workspace(workspace_path) as runtime:
    def invoke(operation, arguments, identity=None):
        receipt = runtime.invoke({"id": identity or uuid.uuid4().hex,
                                  "op": operation, "args": arguments})
        assert receipt["error"] is None, receipt
        return receipt

    root = invoke("composition.create", {"name": "Protocol text"})["refs"]["composition"]
    artifact = runtime.describe()["artifact_sha256"]
    assert artifact is not None, "Run from an installed wheel"

    def code(module):
        path = Path(module.__file__).resolve()
        file = invoke("file.reference", {"owner": root, "path": str(path)})["refs"]["file"]
        capture = invoke("source.capture", {"file": file})["refs"]["capture"]
        return {"source": capture, "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
                "artifact_sha256": artifact, "entrypoint": "unused"}

    text_code, utf16_code, hex_code = code(text_module), code(utf16), code(hexadecimal)
    bodies = {
        "text": text_definition(text_code),
        "order": text_definition(text_code),
        "encode": utf16_definition(utf16_code, "encode"),
        "hex": hex_definition(hex_code, "encode"),
        "octets": hex_definition(hex_code, "decode"),
        "decode": utf16_definition(utf16_code, "decode"),
        "consumer": text_definition(text_code, "join"),
    }
    edits = []
    for key, body in bodies.items():
        ref = invoke("definition.put", {"body": body})["refs"]["definition"]
        child = {"key": key, "definition": {"ref": ref,
                 "revision": runtime.inspect(ref)["revision"]}, "settings": {}}
        if key in {"text", "order"}:
            child["initial_state"] = {"text": "little" if key == "order" else "A\U0001f680"}
        edits.append({"kind": "add", "child": child})
    for source, target, port in [
        ("text", "encode", "input"), ("order", "encode", "byte_order"),
        ("encode", "hex", "input"), ("hex", "octets", "input"),
        ("octets", "decode", "input"), ("order", "decode", "byte_order"),
        ("decode", "consumer", "parts"),
    ]:
        edits.append({"kind": "connect", "binding": {
            "source": {"child": source, "port": "value"},
            "target": {"child": target, "port": port}, "order": 0, "read": "current"}})
    refs = invoke("graph.edit", {"composition": root,
        "expected_revision": runtime.inspect(root)["body"]["graph_revision"], "edits": edits})["refs"]
    assert runtime.evaluate({"node": refs["hex"], "port": "value"})["value"] == {
        "kind": "text", "value": "41003dd880de"}
    assert runtime.evaluate({"node": refs["consumer"], "port": "value"})["value"] == {
        "kind": "text", "value": "A\U0001f680"}
    retained = {}
    for key in ("encode", "decode"):
        args = {"target": {"node": refs[key], "port": "run"},
                "expected_definition": runtime.inspect(refs[key])["body"]["definition"]["revision"],
                "inputs": {}, "parent": None}
        receipt = invoke("execution.submit", args, "retain-" + key)
        retained[key] = {"kind": "execution_output", "execution": receipt["refs"]["execution"],
                         "port": "value"}
    assert runtime.read(retained["encode"])["value"] == {
        "kind": "json", "value": [65, 0, 61, 216, 128, 222]}
    assert runtime.read(retained["decode"])["value"] == {"kind": "text", "value": "A\U0001f680"}

with open_workspace(workspace_path) as reopened:
    assert reopened.read(retained["decode"])["value"] == {"kind": "text", "value": "A\U0001f680"}
```

The editable graph is Text -> UTF-16 Encode -> Hex Encode -> Hex Decode ->
UTF-16 Decode -> Join. The separate editable Text node `order` feeds both
`byte_order` ports. Change a Text instance with `state.compare_set`, supplying
its current `state_revision` and the new `{"text": ...}` value. Fresh previews
use the correction; retained execution outputs keep their original values.
Resubmitting an identical accepted command ID, including after reopen, returns
its saved receipt with zero leaf calls and no downstream effects. A new command
ID deliberately retains a new result.

## Definitions and failures

`utf16_definition(code, operation)` accepts exactly `"encode"` or `"decode"`.
It detaches the Code record and selects `execute_encode` or `execute_decode`
without reading, capturing or executing the source. Publish the body through
`definition.put` to validate the real source/artifact pins.

Each definition has empty object state, `effects=[]`, pure behavior, no defaults,
required `input` and `byte_order` value ports, one null-schema `run` action port
and a `value` output; all have cardinality one. Text and integer-octet schemas
match [node_library](node-library.md). `byte_order` accepts tagged Text with the
semantic values `little` and `big`; a different well-tagged string fails inside
the leaf. Missing or wrongly tagged execution overrides fail before admission.
The leaf ABI receives full Observations for both operands, including `sources`,
and returns `{"value": {"kind": ..., "value": ...}}`.

An execution override applies only to that run. For a decoder with packet
`[254,255,0,65,216,61,222,128]`, submitting `byte_order` as tagged Text
`"native"` retains a failed execution with `invalid_command` and no output.
Submit again under a fresh command ID with
`"inputs": {"byte_order": {"kind": "text", "value": "big"}}` to retain
`"\ufeffA\U0001f680"`. Preview still needs its own wired or configured order.

Malformed operands raise payload-free `invalid_command`; malformed character
encodings raise `invalid_utf8` (the existing public error category also used
for UTF-16). Odd octet counts, lone/reversed/truncated surrogate code units and
surrogates in supplied Text fail strictly. Resource excess raises `size_limit`.
Conversion errors always use `UTF-16 conversion rejected`, with empty references
and evidence. Unsupported factory operations and invalid Code use
`invalid_declaration`.

To recover from a malformed packet, wire editable Text directly to Hex Decode
and feed its octets to UTF-16 Decode with `byte_order="little"`. Enter `00d8`
to supply `[0,216]`, a lone high surrogate. Preview reports `invalid_utf8` and
persists nothing. Explicit Run accepts an occurrence that fails with
`outputs=null`. Reading its output returns `execution_unsuccessful`.
Change the Text to `3dd880de` and preview again. The new octets
`[61,216,128,222]` decode to `"\U0001f680"`. Submit with a fresh command ID to
retain that result. After reopen, each execution still identifies the Text
revision it consumed. Replaying the failed command preserves its original
octets, error and null output.

## Inclusive resource limits

Supplied and emitted raw octets are limited to 16384. Text's UTF-8 byte count
must fit 65536 before UTF-16 encoding, and its exact UTF-16 size is checked before
allocating encoded output. These checks inspect the entire supplied operand;
invalid later octets are rejected before calling `bytes()`.

Public JSON codecs validate and detach complete combined helper payloads, full
leaf requests (both Observations and all provenance), tagged helper results and
complete leaf result maps with
`Limits(max_bytes=65536, max_depth=16, max_values=32768)`. JSON syntax and escapes
count toward these budgets; raw count alone does not guarantee admission.
For example, encoding `"\uffff" * 8187 + "\n"` produces a complete leaf result
of exactly 65536 compact JSON bytes. Replacing the newline with `d` exceeds that
result budget by one byte, although the helper's smaller tagged result fits.
Runtime's existing budgets are unchanged.

## Installed candidate verification

From the checkout, use the configured Python environment and a fresh scratch
directory for each candidate.

```powershell
$python = '.venv/Scripts/python.exe'
$scratch = Join-Path $env:TEMP ([guid]::NewGuid().ToString('N'))
& $python -B tests/test_utf16_nodes.py $scratch
if ($LASTEXITCODE) { throw 'Candidate wheel installation failed' }
$env:PYTHONPATH = Join-Path $scratch 'target'
$env:TEMP = Join-Path $scratch 'temporary'
$env:TMP = $env:TEMP
& $python -B -m pytest tests/test_utf16_nodes.py -q -p no:cacheprovider -W error
```

The script copies candidate source, builds a wheel and installs only into the
scratch target. `provenance.json` records wheel and module SHA-256 identities.
The suite checks installed source-byte equality, wheel artifact identity, real
FileStore capture/readback, Runtime persistence, effects, retained revisions,
correction and reopen, and executes the public composition above.
