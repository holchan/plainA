# Literal URL components

`plaina.url_component.encode_component(text)` encodes one supplied Python string
as strict UTF-8 with uppercase percent escapes. Only ASCII letters, digits and
`-._~` remain literal. `decode_component(text)` accepts those unreserved
characters and `%HH` triplets in either hex case, then decodes UTF-8 strictly.
It decodes once: `%252F` becomes `%2F`. `%2B` becomes `+`; raw `+` refuses.
Neither helper parses a URL, normalizes Unicode, performs form-query decoding,
or authorizes network transport.

```python
from plaina.url_component import decode_component, encode_component

assert encode_component("a/b +?") == "a%2Fb%20%2B%3F"
assert encode_component("a/b +\u00e9") == "a%2Fb%20%2B%C3%A9"
assert decode_component("a%2fb%20%2B%C3%A9") == "a/b +\u00e9"
assert decode_component("%252F") == "%2F"
```

The supplied acceptance example pairs `?` with `%C3%A9`. Those represent
different characters: `?` encodes as `%3F`, while `%C3%A9` decodes to `\u00e9`.
The examples above follow the strict UTF-8 contract.

Both helpers require built-in strings. Unsupported types/subclasses, cycles and
nonfinite values refuse with sanitized `invalid_command`. Malformed Unicode or
decoded UTF-8 (including `%FF`, `%C0%AF` and surrogate encodings) refuses with
`invalid_utf8`. Raw reserved/non-ASCII decoder input and malformed escapes refuse
with `invalid_selection`. No partial output is returned.

Requests are validated and detached through the public serialization codec with
inclusive `Limits(max_bytes=65536, max_depth=16, max_values=16384)`. A helper's
combined request is `{"input": {"kind": "text", "value": text}}`; retained
entrypoints validate the entire supplied observation map, including unused
source data, before extracting Text. The complete result map
`{"value": {"kind": "text", "value": result}}` uses the same budgets.
JSON punctuation and escaping count. Encoding expansion or decoded control
characters can exceed the result budget even when the request fits; any excess
refuses with `size_limit`. Runtime budgets remain unchanged.

`component_definition(code, "encode")` and `component_definition(code, "decode")`
return detached ordinary definitions for `execute_encode` and `execute_decode`.
Each has a required tagged Text `input`, tagged Text `value`, one null-schema
`run` action, empty state, `behavior="pure"` and `effects=[]`. Text schemas match
the existing node library exactly. Generic JSON output from Decode JSON cannot
wire directly into this Text input; after component decoding, literal JSON text
can feed the existing Decode JSON consumer. This leaf does not implement the
complete form-query decoder.

## Executable workspace and correction example

Run this Python block against an installed wheel from a fresh scratch directory.
It publishes the installed modules' actual source bytes through FileStore,
composes editable Text → component encoder → existing Text join, retains an
explicit run, and corrects a decoder failure without replacing its evidence.
The temporary workspace is removed when the example exits.

```python
from hashlib import sha256
from importlib import import_module
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from plaina.definitions import text_definition
from plaina.runtime import open_workspace
from plaina.url_component import component_definition

def send(runtime, operation, args, identity=None):
    receipt = runtime.invoke({"id": identity or uuid4().hex,
                              "op": operation, "args": args})
    assert receipt["error"] is None, receipt
    return receipt

def publish(runtime, owner, module):
    path = Path(import_module(module).__file__).resolve()
    data = path.read_bytes()
    file = send(runtime, "file.reference", {"owner": owner, "path": str(path)})["refs"]["file"]
    capture = send(runtime, "source.capture", {"file": file})["refs"]["capture"]
    artifact = runtime.describe()["artifact_sha256"]
    assert artifact is not None, "Use an installed wheel"
    return {"source": capture, "sha256": sha256(data).hexdigest(),
            "artifact_sha256": artifact, "entrypoint": "unused"}

def put(runtime, body):
    ref = send(runtime, "definition.put", {"body": body})["refs"]["definition"]
    return {"ref": ref, "revision": runtime.inspect(ref)["revision"]}

def connect(source, target, port="input", order=0):
    return {"kind": "connect", "binding": {
        "source": {"child": source, "port": "value"},
        "target": {"child": target, "port": port}, "order": order, "read": "current"}}

def run_request(runtime, node, identity):
    return {"id": identity, "op": "execution.submit", "args": {
        "target": {"node": node, "port": "run"}, "inputs": {}, "parent": None,
        "expected_definition": runtime.inspect(node)["body"]["definition"]["revision"]}}

def result(runtime, receipt):
    return runtime.read({"kind": "execution_output", "execution": receipt["refs"]["execution"],
                         "port": "value"})

with TemporaryDirectory() as scratch:
    workspace = Path(scratch) / "workspace"
    with open_workspace(workspace) as runtime:
        owner = send(runtime, "composition.create", {"name": "URL preparation"})["refs"]["composition"]
        text_code = publish(runtime, owner, "plaina.text")
        codec_code = publish(runtime, owner, "plaina.url_component")
        producer = put(runtime, text_definition(text_code))
        encoder = put(runtime, component_definition(codec_code, "encode"))
        decoder = put(runtime, component_definition(codec_code, "decode"))
        join = put(runtime, text_definition(text_code, "join"))
        children = [
            ("draft", producer, {"text": "a/b +\u00e9"}),
            ("prefix", producer, {"text": "https://example.invalid/records/"}),
            ("encoded", encoder, {}), ("joined", join, {}),
            ("bad_text", producer, {"text": "%FF"}), ("decoded", decoder, {}),
        ]
        edits = [{"kind": "add", "child": {"key": key, "definition": definition,
                  "settings": {}, "initial_state": state}} for key, definition, state in children]
        edits += [connect("draft", "encoded"), connect("prefix", "joined", "parts", 0),
                  connect("encoded", "joined", "parts", 1), connect("bad_text", "decoded")]
        nodes = send(runtime, "graph.edit", {"composition": owner,
            "expected_revision": runtime.inspect(owner)["body"]["graph_revision"], "edits": edits})["refs"]
        assert runtime.evaluate({"node": nodes["joined"], "port": "value"})["value"] == {
            "kind": "text", "value": "https://example.invalid/records/a%2Fb%20%2B%C3%A9"}
        retained_request = run_request(runtime, nodes["encoded"], "retain-encoded")
        retained = runtime.invoke(retained_request)
        assert result(runtime, retained)["value"]["value"] == "a%2Fb%20%2B%C3%A9"
        failed_request = run_request(runtime, nodes["decoded"], "invalid-bytes")
        failure = runtime.invoke(failed_request)
        evidence = runtime.inspect(failure["refs"]["execution"])["body"]
        assert evidence["status"] == "failed" and evidence["outputs"] is None
        assert evidence["error"]["code"] == "invalid_utf8"
        send(runtime, "state.compare_set", {"instance": nodes["bad_text"],
            "expected_revision": runtime.inspect(nodes["bad_text"])["body"]["state_revision"],
            "value": {"text": "%2B"}})
        corrected = runtime.invoke(run_request(runtime, nodes["decoded"], "corrected-bytes"))
        assert result(runtime, corrected)["value"] == {"kind": "text", "value": "+"}
        assert runtime.inspect(failure["refs"]["execution"])["body"] == evidence
    with open_workspace(workspace) as runtime:
        assert runtime.invoke(retained_request) == retained
        assert runtime.invoke(failed_request) == failure
        assert runtime.inspect(failure["refs"]["execution"])["body"] == evidence
        assert result(runtime, corrected)["value"] == {"kind": "text", "value": "+"}
```

Construction, publication, wiring, state editing and pure preview submit no
occurrence or external effect. An explicit `run` retains consumed observations,
state and definition/code revisions and one result (or a failure without outputs).
Later edits apply to fresh runs. Accepted command replay and saved-output reads
use retained evidence without reevaluation, including after reopen. Reusing an
accepted command ID with changed arguments returns `command_conflict`; use a
fresh command ID for correction. Preparing the joined URL supplies Text only.

## Focused verification

Build a wheel with `python -m pip wheel . --no-deps --no-build-isolation -w <wheel-dir>`
and install it with `python -m pip install --no-deps --target <isolated-target> <wheel>`.
Set `PYTHONPATH` to that target and run from the checkout:

```powershell
python -m pytest tests/test_url_component.py -q
```

Use the configured dependency interpreter for all commands; installation must
target a separate temporary directory, never the shared dependency environment.
Tests verify installed bytes against the candidate, real FileStore/Runtime
commands, inclusive limits and one-over refusals, exact retained observations,
consumer values, code adoption, durable failure correction and replay. The
executable block above is also run by the focused suite.
