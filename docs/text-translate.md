# Translate literal characters

Use `plaina.text_translate.translate_text(text, mapping)` to revise individual
characters in supplied Text. Each original Unicode scalar is substituted once.
Inserted text is never scanned again:

```python
from plaina.text_translate import translate_text

assert translate_text("abca", {"a": "b", "b": "X", "c": ""}) == "bXb"
assert translate_text("a\r\n\x00z", {"a": "bb"}) == "bb\r\n\x00z"
assert translate_text("\U0001f9ed/e\u0301", {"\U0001f9ed": "e\u0301", "e": "E"}) == "e\u0301/E\u0301"
assert translate_text("unchanged", {}) == "unchanged"
```

Text and replacement values must be built-in strict-Unicode strings. The mapping
must be a built-in dictionary with at most 256 members. Each key is exactly one
Unicode scalar, including supplementary-plane characters. A replacement may be
empty or contain several code points. Empty keys and combining sequences used
as keys are rejected; combining marks can be individual keys. There is no
normalization, coercion, regex or template interpretation. Unknown characters,
CRLF and NUL remain exact. An empty map still validates the complete request.
This operation substitutes scalars; counted literal substring replacement is a
separate operation.

## Compose and retain a report

`translation_definition(code)` returns a detached ordinary pure Python leaf with
`effects=[]`, empty object state/defaults, required single value inputs `input`
(Text) and `mapping` (generic tagged JSON), one null `run` action and a Text
`value` output. The schemas match Text, Join and Decode JSON exactly. No decoder
schema narrowing or registry changes are needed. `execute_translate(context,
inputs)` consumes public Runtime observations; Runtime owns execution and
provenance.

The focused tests execute this editable graph:

```text
Text("abca") ------------------------------> Translate.input
Text('{"a":"b","b":"X","c":""}') -> Decode JSON -> Translate.mapping
Translate.value ---------------------------> Join.parts (order 0)
Text("end") -------------------------------> Join.parts (order 1)
```

With Join's separator `"|"`, preview returns exactly `"bXb|end"`. The following
public-API example runs with an installed wheel. Use a new scratch workspace:

```python
import hashlib
import importlib
import uuid
from pathlib import Path
from plaina.definitions import text_definition
from plaina.node_library import node_definition
from plaina.runtime import open_workspace
from plaina.text_translate import translation_definition

with open_workspace("translate-workspace") as runtime:
    def command(op, args, identity=None):
        receipt = runtime.invoke({"id": identity or uuid.uuid4().hex, "op": op, "args": args})
        assert receipt["error"] is None, receipt
        return receipt

    root = command("composition.create", {"name": "Report"})["refs"]["composition"]

    def code(name):
        path = Path(importlib.import_module("plaina." + name).__file__).resolve()
        file = command("file.reference", {"owner": root, "path": str(path)})["refs"]["file"]
        capture = command("source.capture", {"file": file})["refs"]["capture"]
        return {"source": capture, "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
                "artifact_sha256": runtime.describe()["artifact_sha256"], "entrypoint": "unused"}

    def publish(body):
        ref = command("definition.put", {"body": body})["refs"]["definition"]
        return {"ref": ref, "revision": runtime.inspect(ref)["revision"]}

    text_code = code("text")
    definitions = {
        "text": publish(text_definition(text_code)),
        "decode": publish(node_definition(code("node_library"), "decode_json")),
        "translate": publish(translation_definition(code("text_translate"))),
        "join": publish(text_definition(text_code, "join")),
    }

    def edit(edits):
        return command("graph.edit", {"composition": root,
            "expected_revision": runtime.inspect(root)["body"]["graph_revision"], "edits": edits})

    def add(key, kind, text=None, settings=None):
        child = {"key": key, "definition": definitions[kind], "settings": settings or {}}
        if text is not None:
            child["initial_state"] = {"text": text}
        return {"kind": "add", "child": child}

    refs = edit([add("source", "text", "abca"),
        add("map", "text", '{"a":"b","b":"X","c":""}'), add("decode", "decode"),
        add("translate", "translate"), add("suffix", "text", "end"),
        add("join", "join", settings={"separator": "|"})])["refs"]

    def wire(source, target, order=0):
        return {"kind": "connect", "binding": {
            "source": {"child": source[0], "port": source[1]},
            "target": {"child": target[0], "port": target[1]}, "order": order, "read": "current"}}

    edit([wire(("source", "value"), ("translate", "input")),
          wire(("map", "value"), ("decode", "input")),
          wire(("decode", "value"), ("translate", "mapping")),
          wire(("translate", "value"), ("join", "parts")),
          wire(("suffix", "value"), ("join", "parts"), 1)])
    assert runtime.evaluate({"node": refs["join"], "port": "value"})["value"] == {
        "kind": "text", "value": "bXb|end"}

    def run(identity):
        return command("execution.submit", {"target": {"node": refs["translate"], "port": "run"},
            "expected_definition": definitions["translate"]["revision"], "inputs": {}, "parent": None}, identity)

    def output(receipt):
        return runtime.read({"kind": "execution_output", "execution": receipt["refs"]["execution"], "port": "value"})

    original = run("original")
    assert output(original)["value"] == {"kind": "text", "value": "bXb"}

    def revise_map(text):
        command("state.compare_set", {"instance": refs["map"],
            "expected_revision": runtime.inspect(refs["map"])["body"]["state_revision"],
            "value": {"text": text}})

    revise_map('{"a":"b","b":"X","c":"","z":42}')
    failed = run("malformed-unused")
    evidence = runtime.inspect(failed["refs"]["execution"])["body"]
    assert evidence["status"] == "failed" and evidence["outputs"] is None
    assert evidence["error"]["code"] == "invalid_command"
    revise_map('{"a":"b","b":"X","c":"","z":"!"}')
    corrected = run("corrected-map")
    retained = output(corrected)
    assert retained["value"] == {"kind": "text", "value": "bXb"}

with open_workspace("translate-workspace") as runtime:
    assert output(corrected) == retained
    assert runtime.inspect(failed["refs"]["execution"])["body"] == evidence
```

Publishing captures pins the actual installed module bytes and artifact digest.
Construction, placement, wiring, producer edits and repeated preview create no
occurrences or connected effects. An explicit Run retains the exact inputs,
ordered consumed sources, state/definition revisions, code closure and literal
output. To retain Join's report, explicitly run Join. A connected effectful sink
requires its own explicit action; Translate and preview never activate it.

## Limits and recovery

The complete combined tagged request is
`{"input":{"kind":"text","value":text},"mapping":{"kind":"json","value":mapping}}`.
It and the complete tagged result `{"kind":"text","value":result}` use public
strict serialization with `Limits(max_bytes=65536,max_depth=16,max_values=16384)`.
All supplied operands, including unused/later members, are validated before
substitution. Raw UTF-8 expansion and escaped result-envelope bytes are checked
before allocating output, including every repeated insertion. For example,
`translate_text("aa", {"a": "x" * 32755})` fills exactly 65536 tagged-result
bytes; adding one character to the replacement fails. NUL consumes six escaped
JSON bytes. Runtime Observation/provenance budgets remain unchanged.

Wrong types, subclasses, cycles, nonfinite values, invalid keys and nonstring
replacements use payload-free `invalid_command`; invalid Unicode uses
`invalid_utf8`, including unused mapping keys/values. Excess members or
serialization/expansion budgets use `size_limit`. JSON-shaped references remain
ordinary supplied data and are never dereferenced. There is no selection operand
in this operation.

Missing/wrongly tagged inputs are refused at Runtime admission with no occurrence.
A schema-valid malformed map, such as the unused `"z":42` above, instead creates
an admitted failed occurrence with null output. Correct the producer with
`state.compare_set`, then submit a fresh command ID. Saved successes and failures
stay unchanged across actual close/reopen. Replaying an exact accepted command
or reading saved output never evaluates producers or repeats effects. Reusing a
command ID with changed arguments yields `command_conflict`.

## Focused verification

Build the candidate wheel from an owned scratch copy with the configured Python
interpreter and `setuptools.build_meta.build_wheel`. Install it with
`pip install --no-index --no-deps --no-compile --target <task-owned-target> <wheel>`.
Keep scratch files under `C:/tmp/`; never install into the shared dependency cache.
Set `PYTHONPATH` to that target and run from the checkout:

```powershell
C:/wt/.venvs/f6b544f6baafc7423dd9/Scripts/python.exe -B -m pytest tests/test_text_translate.py -q -p no:cacheprovider
```

The suite also builds and installs an exact candidate wheel in its own temporary
target. It compares installed bytes and artifact hashes, exercises literal and
inclusive/one-over boundaries, real FileStore captures, database reopen,
correction, pin refusal and a connected file-writing sentinel. Full installed
product qualification belongs to the configured integration checks.
