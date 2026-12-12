# Explicit Unicode case mapping

Use `plaina.text_case.case_text(value, operation)` to prepare literal comparison
or report text. `value` is a built-in string; `operation` is exactly `lower`,
`upper` or `casefold`. The result is a new string using Python's standard-library
Unicode semantics. For example, upper case maps `Straße` to `STRASSE`, casefold
maps it to `strasse`, and lower case maps `İ` to `i\u0307` (two code points).
CRLF, NUL and surrounding whitespace remain literal. Case mapping can expand
characters and is independent of locale. It performs no normalization, trimming,
regex processing or implicit conversion. Unicode normalization remains a
separately explicit operation; `e\u0301` does not become `é` here.

`case_definition(code, operation)` returns a detached ordinary node definition
with required tagged Text `input`, tagged Text `value`, and a null-schema `run`
action. It has empty state, pure behavior and `effects=[]`. The retained source
entrypoints are `execute_lower`, `execute_upper` and `execute_casefold`.
Its Text schema is exactly the existing node library's Text schema. The operation
belongs to the definition; changing the operation means explicitly adopting a
new definition. Code captures and installed artifact identity are verified on
publication. Construction, publication, wiring, editing and preview create no
execution occurrence or external operation.

The entire combined request is validated and detached using public serialization
`Limits(max_bytes=65536, max_depth=16, max_values=16384)` before transformation:
the helper uses `{"value": value, "operation": operation}`, the retained leaf
uses `{"inputs": observations, "operation": operation}`, and the factory uses
`{"code": code, "operation": operation}`. This includes unused fields and later
source data. The complete output port map `{"value":{"kind":"text","value":…}}`
must fit the same inclusive limits. JSON punctuation, escaped controls and UTF-8
bytes count. Unsupported types/subclasses, cycles and nonfinite values are
`invalid_command`; unsupported operations are `invalid_selection`; malformed
Unicode is `invalid_utf8`; byte/depth/value overflow is `size_limit`.
Errors contain no supplied payload. Expansion overflow fails the whole result;
there is no partial or truncated success. Runtime's existing budgets stay intact.

Run this example with the candidate installed as a wheel. It composes editable
Text → lower case → the existing exact prefix predicate. It previews without
submitting, retains one deliberate case result, then corrects an expansion
failure with a fresh command ID while keeping the old failure. The temporary
workspace is reopened to verify both original records.

```python
from hashlib import sha256
from importlib import import_module
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from plaina.definitions import text_definition
from plaina.runtime import open_workspace
from plaina.text_affixes import affix_definition
from plaina.text_case import case_definition


def command(runtime, op, args, identity=None):
    receipt = runtime.invoke({"id": identity or uuid4().hex, "op": op, "args": args})
    assert receipt["error"] is None, receipt
    return receipt["refs"]


def publish(runtime, owner, module_name, factory):
    source = Path(import_module(module_name).__file__).resolve()
    file = command(runtime, "file.reference", {"owner": owner, "path": str(source)})["file"]
    capture = command(runtime, "source.capture", {"file": file})["capture"]
    code = {"source": capture, "sha256": sha256(source.read_bytes()).hexdigest(),
            "artifact_sha256": runtime.describe()["artifact_sha256"], "entrypoint": "unused"}
    ref = command(runtime, "definition.put", {"body": factory(code)})["definition"]
    return {"ref": ref, "revision": runtime.inspect(ref)["revision"]}


def set_text(runtime, node, text):
    command(runtime, "state.compare_set", {"instance": node,
        "expected_revision": runtime.inspect(node)["body"]["state_revision"], "value": {"text": text}})


def run(runtime, node, identity):
    return command(runtime, "execution.submit", {
        "target": {"node": node, "port": "run"}, "inputs": {}, "parent": None,
        "expected_definition": runtime.inspect(node)["body"]["definition"]["revision"]}, identity)["execution"]


with TemporaryDirectory() as directory:
    workspace = Path(directory) / "workspace"
    with open_workspace(workspace) as runtime:
        owner = command(runtime, "composition.create", {"name": "Literal report"})["composition"]
        definitions = {
            "text": publish(runtime, owner, "plaina.text", text_definition),
            "case": publish(runtime, owner, "plaina.text_case", lambda code: case_definition(code, "lower")),
            "prefix": publish(runtime, owner, "plaina.text_affixes", lambda code: affix_definition(code, "starts")),
        }
        edits = [{"kind": "add", "child": {"key": key, "definition": definition,
                  "settings": {"prefix": {"kind": "text", "value": "i\u0307"}} if key == "prefix" else {}}}
                 for key, definition in definitions.items()]
        nodes = command(runtime, "graph.edit", {"composition": owner,
            "expected_revision": runtime.inspect(owner)["body"]["graph_revision"], "edits": edits})
        connections = [{"kind": "connect", "binding": {
            "source": {"child": source, "port": "value"},
            "target": {"child": target, "port": "input"}, "order": 0, "read": "current"}}
            for source, target in (("text", "case"), ("case", "prefix"))]
        command(runtime, "graph.edit", {"composition": owner,
            "expected_revision": runtime.inspect(owner)["body"]["graph_revision"], "edits": connections})
        set_text(runtime, nodes["text"], "\u0130\r\n\x00")
        assert runtime.evaluate({"node": nodes["prefix"], "port": "value"})["value"] == {"kind": "json", "value": True}
        original = run(runtime, nodes["case"], "report-original")
        original_output = runtime.read({"kind": "execution_output", "execution": original, "port": "value"})
        assert original_output["value"] == {"kind": "text", "value": "i\u0307\r\n\x00"}
        set_text(runtime, nodes["text"], "\u0130" * 22000)
        failed = run(runtime, nodes["case"], "report-overflow")
        failure = runtime.inspect(failed)["body"]
        assert failure["status"] == "failed" and failure["error"]["code"] == "size_limit"
        assert failure["outputs"] is None
        set_text(runtime, nodes["text"], "REPORT")
        corrected = run(runtime, nodes["case"], "report-corrected")
        assert runtime.read({"kind": "execution_output", "execution": corrected, "port": "value"})["value"] == {"kind": "text", "value": "report"}
    with open_workspace(workspace) as runtime:
        assert runtime.read({"kind": "execution_output", "execution": original, "port": "value"}) == original_output
        assert runtime.inspect(failed)["body"] == failure
```

Text already supplies the required schema, so no Decode JSON step is needed in
this composition. Decode JSON returns generic tagged JSON, which intentionally
does not wire directly to a Text input; decoding a JSON string does not retag it
as Text. Connect only identical declared schemas. The existing affix predicate
above consumes Text directly.

Accepted command replay returns the original receipt, and saved-output reads
do not reevaluate case mapping. Later state/definition edits govern fresh runs.
A retained failed run has no output; correcting the current input requires a
fresh command ID. Changing the arguments of an accepted ID returns
`command_conflict`. Original successful inputs, outputs, source revisions and
failures remain historical evidence after reopen.

For focused verification, build a wheel and install it in a dedicated temporary
virtual environment with the declared test dependencies. Alternatively, install
with `pip install --no-deps --target <temporary-target> <wheel>` and set
`PYTHONPATH` to that target. Keep the shared dependency environment unchanged.
From the checkout run `python -m pytest tests/test_text_case.py -q` using the
chosen interpreter. The tests require imports from the wheel distribution,
matching installed source bytes and an installed artifact identity. Both a
temporary target and a temporary virtual environment are supported. The tests
exercise the documented example as well as exact limits, retained provenance,
edits, correction and replay.
