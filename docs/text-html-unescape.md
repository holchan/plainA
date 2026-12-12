# Decode HTML character references into literal Text

`plaina.text_html_unescape.unescape_html_text(text)` calls the Python standard
library's `html.unescape` once, using its HTML5 named and numeric character
reference rules. It returns ordinary literal Text, including any decoded markup.
It does not parse or render HTML, execute markup, trim whitespace, normalize
Unicode, or repeatedly decode its output.

```python
from plaina.text_html_unescape import unescape_html_text

assert unescape_html_text('&lt;b&gt;A&amp;B&#x1F9ED;&lt;/b&gt;') == '<b>A&B🧭</b>'
assert unescape_html_text('&amp;lt;') == '&lt;'
assert unescape_html_text('&unknown;') == '&unknown;'
assert unescape_html_text('&#0; &#xD800; &#128;') == '\ufffd \ufffd \u20ac'
assert unescape_html_text('&lt &amp &#65 &#x41 &notit;') == '< & A A ¬it;'
assert unescape_html_text(' \r\n\x00🧭e\u0301 ') == ' \r\n\x00🧭e\u0301 '
```

Semicolons are optional wherever `html.unescape` accepts them. Named references
are case-sensitive; a recognized prefix can decode inside an otherwise unknown
name (as with `&notit;` above). HTML5 invalid numeric references may be replaced
or removed: zero, surrogate and out-of-range references become U+FFFD, and the
legacy reference `&#128;` becomes U+20AC. A literal NUL, CRLF or supplementary
character unrelated to a reference is preserved exactly. The declared Python
runtime supplies these rules. This operation does not sanitize HTML for display;
decoded hostile markup is still Text. Custom Python remains trusted code.

## Node boundary and limits

`html_unescape_definition(code)` returns a detached definition using retained
Code, the existing exact Text schemas, required `input`, Text output `value`, one
null action `run`, empty defaults and state, pure behavior and `effects=[]`.
`execute_unescape(context, inputs)` accepts the ordinary Runtime Observation map.
Publication verifies the captured source and digest against the installed artifact.
No new executor, implicit conversion or special rendering path is involved.

The public serialization codec validates and detaches the complete input map,
including unused entries and provenance, before decoding. The inclusive limits
are `Limits(max_bytes=65536, max_depth=16, max_values=16384)`: compact JSON UTF-8
bytes, container levels and value occurrences (including dictionary keys).
The helper request is `{"input": text}`; the entrypoint request is the full
Observation map. The complete tagged result `{"kind":"text","value":...}`
must independently fit the same limits. Runtime admission and retention budgets
also apply. No partial or truncated output is returned.

Only built-in strings containing Unicode scalars are accepted. Invalid types,
subclasses, cycles, nonfinite numbers and malformed envelopes yield
`invalid_command`; surrogate Text yields `invalid_utf8`; byte, depth, value or
number limits yield `size_limit`. CPython's configured decimal integer conversion
guard applies to exceptionally long decimal references as well. Errors contain
fixed messages without supplied payloads. Correct the input and submit with a
fresh command ID. Failure after admission retains consumed inputs and a failed
execution with null outputs.

## Executable retained composition

Run this example with an installed candidate wheel. It publishes its actual
installed bytes through FileStore and wires Text → Unescape → existing Escape →
Join. Preview, wiring and state edits create no occurrences. Only explicit Play
records a run; replay and saved-output reads do not evaluate the graph again.

```python
import hashlib
import importlib
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from plaina.definitions import text_definition
from plaina.runtime import open_workspace
from plaina.text_html_escape import html_escape_definition
from plaina.text_html_unescape import html_unescape_definition

def text(value):
    return {"kind": "text", "value": value}

with TemporaryDirectory() as directory:
    workspace = Path(directory) / "workspace"
    with open_workspace(workspace) as runtime:
        def command(op, args):
            result = runtime.invoke({"id": uuid4().hex, "op": op, "args": args})
            assert result["error"] is None, result
            return result

        owner = command("composition.create", {"name": "Report"})["refs"]["composition"]

        def publish(name):
            data = Path(importlib.import_module("plaina." + name).__file__).read_bytes()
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

        code = publish("text")
        definitions = {
            "draft": put(text_definition(code)),
            "unescape": put(html_unescape_definition(publish("text_html_unescape"))),
            "escape": put(html_escape_definition(publish("text_html_escape"))),
            "join": put(text_definition(code, "join")),
        }
        edits = [{"kind": "add", "child": {"key": key, "definition": definition,
            "settings": {}, **({"initial_state": {"text": "&lt;b&gt;A&amp;B&lt;/b&gt;"}}
                              if key == "draft" else {})}}
                 for key, definition in definitions.items()]
        for source, target, port in (("draft", "unescape", "input"),
                                     ("unescape", "escape", "input"),
                                     ("escape", "join", "parts")):
            edits.append({"kind": "connect", "binding": {
                "source": {"child": source, "port": "value"},
                "target": {"child": target, "port": port}, "order": 0, "read": "current"}})
        refs = command("graph.edit", {"composition": owner,
            "expected_revision": runtime.inspect(owner)["body"]["graph_revision"],
            "edits": edits})["refs"]
        assert runtime.evaluate({"node": refs["unescape"], "port": "value"})["value"] == text('<b>A&B</b>')
        assert runtime.evaluate({"node": refs["join"], "port": "value"})["value"] == text('&lt;b&gt;A&amp;B&lt;/b&gt;')
        request = {"id": "decode-once", "op": "execution.submit", "args": {
            "target": {"node": refs["unescape"], "port": "run"}, "inputs": {}, "parent": None,
            "expected_definition": definitions["unescape"]["revision"]}}
        receipt = runtime.invoke(request)
        assert receipt["error"] is None
        read = {"kind": "execution_output", "execution": receipt["refs"]["execution"], "port": "value"}
        original = runtime.read(read)
        assert original["value"] == text('<b>A&B</b>')
        command("state.compare_set", {"instance": refs["draft"],
            "expected_revision": runtime.inspect(refs["draft"])["body"]["state_revision"],
            "value": {"text": "&lt;later&gt;"}})
    with open_workspace(workspace) as runtime:
        assert runtime.invoke(request) == receipt
        assert runtime.read(read) == original
        fresh = {**request, "id": "decode-new-revision"}
        result = runtime.invoke(fresh)
        assert result["error"] is None
        assert runtime.read({**read, "execution": result["refs"]["execution"]})["value"] == text('<later>')
```

Saved observations preserve the exact consumed Text, instance state, definition
and code revisions. Later edits affect fresh work. A failed accepted command
also replays its original receipt; changing its inputs under the same ID yields
`command_conflict`. Use a fresh ID for a deliberate correction.

For focused verification, build a wheel in owned scratch space, install it into
an owned isolated target using `pip install --no-index --no-deps --target TARGET
WHEEL`, and set `PYTHONPATH` to that target. From the checkout run
`python -m pytest tests/test_text_html_unescape.py -q`. The suite checks candidate
wheel/installed/source byte equality, publication, composition, resource failure,
correction, exact replay, actual reopen and the Python examples above. Never
install into the shared dependency cache.
