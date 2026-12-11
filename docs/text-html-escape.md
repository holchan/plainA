# Escape literal HTML report text

`plaina.text_html_escape.escape_html_text(text)` replaces exactly `&`, `<`, `>`,
double quote and apostrophe with `&amp;`, `&lt;`, `&gt;`, `&quot;` and `&#x27;`.
Each input character is visited once. Existing entities remain literal input:

```python
from plaina.text_html_escape import escape_html_text
assert escape_html_text('<a title="x">O\'Reilly &amp;</a>') == (
    '&lt;a title=&quot;x&quot;&gt;O&#x27;Reilly &amp;amp;&lt;/a&gt;')
```

Other Unicode scalar values and line endings are preserved exactly. This operation
does not unescape, parse, render, template or trust HTML. It supplies escaped text
for an HTML report body; it makes no URL, JavaScript or CSS safety guarantee.
Custom Python remains trusted code.

## Node and limits

`html_escape_definition(code)` returns a detached definition with required Text
`input`, null action `run`, and Text output `value`. It uses the existing
`node_library` Text schema, empty state, `behavior="pure"` and `effects=[]`.
`execute_escape(context, inputs)` consumes the ordinary Runtime Observation map.
Publication verifies the source capture, digest and installed wheel artifact.
Construction, publication, wiring, edits and preview create no occurrence.
Explicit `execution.submit` retains one result or a failure with no outputs.

The public strict serialization codec validates and detaches the whole combined
request before transformation, including unused fields and observation sources.
Limits are inclusive: 65,536 compact JSON UTF-8 bytes, 16 container levels and
16,384 value occurrences (including dictionary keys). For the helper the request
is `{"input": text}`; for the entrypoint it is the complete Observation map.
The complete tagged Text result must fit the same limits before return.
Runtime's own admission and retained-output budgets also apply unchanged.

Only built-in strings containing Unicode scalars are accepted. Unsupported
types/subclasses, cycles, nonfinite numbers and malformed envelopes produce
sanitized `invalid_command`; malformed Unicode produces `invalid_utf8` and
exceeded budgets produce `size_limit`. Expansion never yields partial or
truncated success. A helper ASCII result can contain at most 65,510 bytes after
the 26-byte Text tag overhead; provenance reduces the entrypoint input allowance.

## Executable composition and correction

Run this example with an installed wheel from a writable scratch directory.
It publishes the installed source bytes using FileStore commands, wires editable
Text → Escape → existing Join, and passes the retained escaped text to the
existing Template report body. Template substitutions are interpreted once.
Decode JSON is unnecessary for literal Text; Escape does not accept JSON tags
or implicitly convert JSON values to text.

```python
import hashlib
import importlib
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from plaina.definitions import text_definition
from plaina.runtime import open_workspace
from plaina.text_html_escape import html_escape_definition

def text(value):
    return {"kind": "text", "value": value}

with TemporaryDirectory() as directory, open_workspace(Path(directory) / "workspace") as runtime:
    def command(op, args, identity=None):
        receipt = runtime.invoke({"id": identity or uuid4().hex, "op": op, "args": args})
        assert receipt["error"] is None, receipt
        return receipt

    owner = command("composition.create", {"name": "Report"})["refs"]["composition"]

    def publish(name):
        module = importlib.import_module("plaina." + name)
        data = Path(module.__file__).read_bytes()
        file = command("file.create", {"owner": owner, "relative_path": name + ".py",
            "content": data.decode("utf-8"), "encoding": "utf-8", "immutable": True})["refs"]["file"]
        capture = command("source.capture", {"file": file})["refs"]["capture"]
        artifact = runtime.describe()["artifact_sha256"]
        assert artifact is not None, "Use an installed wheel"
        return {"source": capture, "sha256": hashlib.sha256(data).hexdigest(),
                "artifact_sha256": artifact, "entrypoint": "unused"}

    def put(body):
        ref = command("definition.put", {"body": body})["refs"]["definition"]
        return {"ref": ref, "revision": runtime.inspect(ref)["revision"]}

    def add(key, definition, settings=None, state=None):
        child = {"key": key, "definition": definition, "settings": settings or {}}
        if state is not None:
            child["initial_state"] = state
        return {"kind": "add", "child": child}

    def connect(source, target, port):
        return {"kind": "connect", "binding": {"source": {"child": source, "port": "value"},
            "target": {"child": target, "port": port}, "order": 0, "read": "current"}}

    text_code = publish("text")
    escape_ref = put(html_escape_definition(publish("text_html_escape")))
    refs = command("graph.edit", {"composition": owner,
        "expected_revision": runtime.inspect(owner)["body"]["graph_revision"], "edits": [
            add("draft", put(text_definition(text_code)), state={"text": "<b>${next}&amp;</b>"}),
            add("escape", escape_ref), add("join", put(text_definition(text_code, "join"))),
            add("report", put(text_definition(text_code, "template")),
                {"pattern": text("<p>${body}</p>")}),
            add("check", escape_ref),
            connect("draft", "escape", "input"), connect("escape", "join", "parts")
        ]})["refs"]

    expected = "&lt;b&gt;${next}&amp;amp;&lt;/b&gt;"
    assert runtime.evaluate({"node": refs["join"], "port": "value"})["value"] == text(expected)

    def play(key, identity, inputs=None):
        return command("execution.submit", {"target": {"node": refs[key], "port": "run"},
            "expected_definition": runtime.inspect(refs[key])["body"]["definition"]["revision"],
            "inputs": inputs or {}, "parent": None}, identity)

    def output(receipt):
        return runtime.read({"kind": "execution_output", "execution": receipt["refs"]["execution"],
                             "port": "value"})

    escaped = play("escape", "escape-once")
    retained = output(escaped)
    report = play("report", "report-once", {"values": {"kind": "json", "value": {
        "body": retained["value"]["value"], "next": "must stay literal"}}})
    assert output(report)["value"] == text("<p>" + expected + "</p>")

    failed = play("check", "oversize", {"input": text("&" * 14000)})
    failure = runtime.inspect(failed["refs"]["execution"])["body"]
    assert failure["status"] == "failed" and failure["error"]["code"] == "size_limit"
    assert failure["outputs"] is None
    corrected = play("check", "corrected", {"input": text("<&>")})
    assert output(corrected)["value"] == text("&lt;&amp;&gt;")
    assert runtime.inspect(failed["refs"]["execution"])["body"] == failure
    assert play("escape", "escape-once") == escaped
    assert output(escaped) == retained
```

Correction uses a fresh command ID. Reusing an accepted ID with different inputs
returns `command_conflict`; replaying its original request returns its original
receipt. Later draft or definition edits affect fresh runs. Saved-output reads
and accepted replay do not reevaluate leaves; reopening preserves original
success and failure evidence.

For focused verification, install the candidate wheel into an owned temporary
target (never the shared dependency environment), set `PYTHONPATH` to that target,
then run `python -m pytest tests/test_text_html_escape.py -q` from the checkout.
The suite checks installed source equality, real FileStore publication, exact
observations, code/definition/state revisions, replay and reopen.
