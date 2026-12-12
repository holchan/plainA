"""HTML5 decoding through installed bytes, real publication and retained runs."""

from contextlib import closing
from copy import deepcopy
import hashlib
import importlib
import importlib.metadata
import json
from pathlib import Path
import sqlite3
import sys
from urllib.parse import urlsplit
from urllib.request import url2pathname
import zipfile

import pytest

from plaina.api import ApiError
from plaina.definitions import text_definition
from plaina.node_library import node_definition
from plaina.runtime import open_workspace
from plaina.sources import FileStore
from plaina.text_html_escape import html_escape_definition
from plaina.text_html_unescape import execute_unescape, html_unescape_definition, unescape_html_text
from test_runtime import add, binding, command, edit, page, put, saved, submit


ROOT = Path(__file__).resolve().parents[1]
ENCODED = '&lt;script&gt;alert(&quot;x&quot;)&lt;/script&gt; &amp;lt;\r\n\x00\U0001f9ed'
DECODED = '<script>alert("x")</script> &lt;\r\n\x00\U0001f9ed'
REESCAPED = '&lt;script&gt;alert(&quot;x&quot;)&lt;/script&gt; &amp;lt;\r\n\x00\U0001f9ed'


@pytest.fixture(scope="module", autouse=True)
def installed_candidate(tmp_path_factory):
    """Bind source, installed package and runtime artifact to the candidate wheel."""
    distribution = importlib.metadata.distribution("plaina")
    receipt = json.loads(distribution.read_text("direct_url.json"))
    wheel = Path(url2pathname(urlsplit(receipt["url"]).path))
    assert wheel.suffix == ".whl" and wheel.is_file()
    artifact = hashlib.sha256(wheel.read_bytes()).hexdigest()
    assert receipt["archive_info"]["hashes"]["sha256"] == artifact
    installed = Path(importlib.import_module("plaina").__file__).resolve().parent
    assert not installed.is_relative_to(ROOT / "src"), "Use an isolated installed wheel"
    assert not installed.is_relative_to((ROOT / ".venv").resolve()), "Keep the shared cache unchanged"
    assert not installed.is_relative_to(Path(sys.base_prefix).resolve()), "Keep base Python unchanged"
    with zipfile.ZipFile(wheel) as archive:
        for source in (ROOT / "src/plaina").rglob("*.py"):
            relative = source.relative_to(ROOT / "src")
            assert (installed.parent / relative).read_bytes() == source.read_bytes()
            assert archive.read(relative.as_posix()) == source.read_bytes()
    with open_workspace(tmp_path_factory.mktemp("identity") / "workspace") as runtime:
        assert runtime.describe()["artifact_sha256"] == artifact


def tagged(value):
    return {"kind": "text", "value": value}


def observations(value=""):
    return {"input": {"value": tagged(value), "sources": []}}


def rejected(function, argument, code):
    with pytest.raises(ApiError) as caught:
        function(argument)
    error = caught.value.error
    assert error["code"] == code
    assert error["refs"] == error["evidence"] == []
    assert "private-payload" not in json.dumps(error)
    return error


@pytest.mark.parametrize("supplied,expected", [
    ("&lt;b&gt;A&amp;B&#x1F9ED;&lt;/b&gt;", "<b>A&B\U0001f9ed</b>"),
    ("&amp;lt; &unknown;", "&lt; &unknown;"),
    ("&#0; &#xD800; &#128; &#x110000;", "\ufffd \ufffd \u20ac \ufffd"),
    ("&lt &amp &#65 &#x41 &notit;", "< & A A \u00acit;"),
    ("&NotEqualTilde; &nGt;", "\u2242\u0338 \u226b\u20d2"),
    ("", ""),
    (" \r\n\x00\t\u00e9/e\u0301/\U0001f9ed/\ufeff ", " \r\n\x00\t\u00e9/e\u0301/\U0001f9ed/\ufeff "),
    (ENCODED, DECODED),
])
def test_literal_html5_oracles(supplied, expected):
    inputs = observations(supplied)
    before = deepcopy(inputs)
    assert unescape_html_text(supplied) == expected
    assert execute_unescape(None, inputs) == {"value": tagged(expected)}
    assert inputs == before


class StringSubclass(str):
    pass


class DictSubclass(dict):
    pass


class ListSubclass(list):
    pass


@pytest.mark.parametrize("bad,code", [
    (None, "invalid_command"), (False, "invalid_command"), (12, "invalid_command"),
    (b"private-payload", "invalid_command"), ([], "invalid_command"),
    (StringSubclass("private-payload"), "invalid_command"),
    (float("nan"), "invalid_command"), (float("inf"), "invalid_command"),
    ("private-payload\ud800", "invalid_utf8"), ("\udfff", "invalid_utf8"),
], ids=["none", "bool", "integer", "bytes", "list", "subclass", "nan", "infinity",
        "high-surrogate", "low-surrogate"])
def test_invalid_text_has_fixed_payload_free_errors(bad, code):
    expected = {"code": code, "message": "HTML text unescape rejected: " + code,
                "refs": [], "evidence": []}
    assert rejected(unescape_html_text, bad, code) == expected
    assert rejected(lambda x: execute_unescape(None, x), observations(bad), code) == expected


def test_malformed_envelopes_and_provenance_are_rejected():
    for bad in (None, [], {}, DictSubclass(observations()),
                {"input": {"value": tagged("")}},
                {"input": {"value": tagged(""), "sources": ListSubclass()}},
                {"input": {"value": tagged(""), "sources": [{"kind": "capture"}]}},
                {"input": {"value": {"kind": "json", "value": ""}, "sources": []}},
                {"input": {"value": {**tagged(""), "extra": True}, "sources": []}}):
        rejected(lambda x: execute_unescape(None, x), bad, "invalid_command")


def test_complete_map_is_validated_before_decoding(monkeypatch):
    import plaina.text_html_unescape as module

    def unexpected_decode(*args):
        pytest.fail("Decoded before validating the complete observation map")

    monkeypatch.setattr(module.html, "unescape", unexpected_decode)
    cyclic = []
    cyclic.append(cyclic)
    for bad, code in ((b"private-payload", "invalid_command"),
                      (StringSubclass("private-payload"), "invalid_command"),
                      (cyclic, "invalid_command"), ("private-payload\ud800", "invalid_utf8"),
                      ("x" * 65536, "size_limit"), (10 ** 5000, "size_limit")):
        inputs = observations("&lt;")
        inputs["unused"] = bad
        rejected(lambda x: execute_unescape(None, x), inputs, code)
        # The same validation applies inside provenance, not only extra inputs.
        rejected(lambda x: execute_unescape(None, x),
                 {"input": {"value": tagged("&lt;"), "sources": [bad]}}, code)


def test_byte_limits_include_complete_request_and_tagged_output():
    # Compact JSON overheads are 12 (helper), 59 (Observation), 26 (Text tag).
    assert unescape_html_text("a" * 65510) == "a" * 65510
    assert execute_unescape(None, observations("a" * 65477)) == {"value": tagged("a" * 65477)}
    assert unescape_html_text("\x00" * 10918 + "aa") == "\x00" * 10918 + "aa"
    assert unescape_html_text("\U0001f9ed" * 16377 + "aa") == "\U0001f9ed" * 16377 + "aa"
    # HTML5 can expand UTF-8 bytes: five ASCII bytes become six UTF-8 bytes.
    assert unescape_html_text("&nGt;" * 10918 + "aa") == "\u226b\u20d2" * 10918 + "aa"
    for value in ("a" * 65511, "\x00" * 10918 + "aaa",
                  "\U0001f9ed" * 16377 + "aaa", "&nGt;" * 10918 + "aaa", "a" * 65537):
        rejected(unescape_html_text, value, "size_limit")
    rejected(lambda x: execute_unescape(None, x), observations("a" * 65478), "size_limit")
    # Shrinking output cannot excuse an oversized input request.
    rejected(unescape_html_text, "&amp;" * 14000, "size_limit")


def test_depth_value_and_number_limits():
    # At the inclusive codec bound these unknown maps fail shape validation;
    # one extra container or value fails resource admission first.
    for depth, code in ((15, "invalid_command"), (16, "size_limit")):
        nested = None
        for _ in range(depth):
            nested = [nested]
        rejected(lambda x: execute_unescape(None, x), {"unused": nested}, code)
    for members, code in ((16381, "invalid_command"), (16382, "size_limit")):
        rejected(lambda x: execute_unescape(None, x), {"unused": [0] * members}, code)
    # CPython's configured decimal conversion guard also covers numeric refs.
    limit = sys.get_int_max_str_digits()
    assert 0 < limit < 65000, "Numeric-reference test requires the configured CPython digit guard"
    rejected(unescape_html_text, "&#" + "9" * (limit + 1) + ";", "size_limit")


def test_factory_matches_existing_text_schema_and_detaches_code():
    code = {"source": {"workspace": "w", "object": "c"}, "sha256": "a" * 64,
            "artifact_sha256": "b" * 64, "entrypoint": "unused"}
    before = deepcopy(code)
    body = html_unescape_definition(code)
    assert code == before
    assert body["implementation"]["code"] == {**code, "entrypoint": "execute_unescape"}
    assert body["execution"] == {"behavior": "pure", "effects": []}
    assert body["defaults"] == {}
    assert body["state"] == {"schema": {"type": "object", "additionalProperties": False}, "initial": {}}
    assert [port["id"] for port in body["ports"]] == ["input", "run", "value"]
    assert body["ports"][1] == {"id": "run", "direction": "in", "mode": "action",
                               "cardinality": "one", "type": {"type": "null"}}
    text_schema = node_definition(code, "decode_json")["ports"][0]["type"]
    assert body["ports"][0]["type"] == body["ports"][-1]["type"] == text_schema
    body["ports"][0]["type"]["properties"]["kind"]["const"] = "changed"
    body["implementation"]["code"]["source"]["object"] = "changed"
    assert code == before
    assert html_unescape_definition(code)["ports"][0]["type"] == text_schema


def publish(runtime, owner, module, *, data=None, name=None):
    assert isinstance(runtime.sources, FileStore)
    data = Path(module.__file__).read_bytes() if data is None else data
    file = command(runtime, "file.create", {"owner": owner,
        "relative_path": name or Path(module.__file__).name,
        "content": data.decode("utf-8"), "encoding": "utf-8", "immutable": True})["refs"]["file"]
    capture = command(runtime, "source.capture", {"file": file})["refs"]["capture"]
    assert runtime.read({"kind": "capture", "capture": capture})["value"] == tagged(data.decode("utf-8"))
    path = runtime.workspace.path / ".plaina/files" / runtime.inspect(file)["body"]["path"]
    assert path.read_bytes() == data
    artifact = runtime.describe()["artifact_sha256"]
    assert artifact is not None
    return {"source": capture, "sha256": hashlib.sha256(data).hexdigest(),
            "artifact_sha256": artifact, "entrypoint": "unused"}


def count(runtime):
    with closing(sqlite3.connect(runtime.workspace.database)) as db:
        return db.execute("SELECT count(*) FROM executions").fetchone()[0]


def request(runtime, node, identity, inputs=None):
    return {"id": identity, "op": "execution.submit", "args": {
        "target": {"node": node, "port": "run"}, "inputs": inputs or {}, "parent": None,
        "expected_definition": runtime.inspect(node)["body"]["definition"]["revision"]}}


def no_evaluation(*args, **kwargs):
    pytest.fail("Replay or retained read reevaluated a leaf")


def test_installed_text_unescape_escape_join_retention(tmp_path, monkeypatch):
    import plaina.text as text_module
    import plaina.text_html_escape as escape_module
    import plaina.text_html_unescape as module

    workspace = tmp_path / "workspace"
    with open_workspace(workspace) as runtime:
        owner = page(runtime)
        text_code = publish(runtime, owner, text_module)
        code = publish(runtime, owner, module)
        leaf_ref = put(runtime, html_unescape_definition(code))
        text_ref = put(runtime, text_definition(text_code))
        refs = edit(runtime, owner, [
            add("text", text_ref, initial={"text": ENCODED}), add("unescape", leaf_ref),
            add("escape", put(runtime, html_escape_definition(publish(runtime, owner, escape_module)))),
            add("join", put(runtime, text_definition(text_code, "join"))),
            binding(("text", "value"), ("unescape", "input")),
            binding(("unescape", "value"), ("escape", "input")),
            binding(("escape", "value"), ("join", "parts"))])["refs"]
        assert count(runtime) == 0
        assert runtime.evaluate({"node": refs["unescape"], "port": "value"})["value"] == tagged(DECODED)
        assert runtime.evaluate({"node": refs["join"], "port": "value"})["value"] == tagged(REESCAPED)
        assert count(runtime) == 0
        first_request = request(runtime, refs["unescape"], "decode-first")
        first = runtime.invoke(first_request)
        assert first["error"] is None
        original = saved(runtime, first)
        execution = runtime.inspect(first["refs"]["execution"])["body"]
        assert execution["status"] == "succeeded"
        assert execution["definition"] == leaf_ref
        assert original["value"] == tagged(DECODED)
        assert execution["inputs"]["input"]["value"] == tagged(ENCODED)
        consumed_sources = execution["inputs"]["input"]["sources"]
        for source in runtime.evaluate({"node": refs["text"], "port": "value"})["sources"]:
            assert source in consumed_sources
        capture, = [source for source in consumed_sources if source["kind"] == "capture"]
        assert runtime.read({"kind": "capture", "capture": capture["ref"]})["value"] == tagged(ENCODED)
        state_revision = runtime.inspect(refs["text"])["body"]["state_revision"]
        assert {"kind": "state", "ref": refs["text"], "revision": state_revision} in original["sources"]
        for definition in (leaf_ref, text_ref):
            assert {"kind": "definition", **definition} in original["sources"]
        assert runtime.inspect(execution["definition"]["ref"])["body"]["implementation"]["code"] == {
            **code, "entrypoint": "execute_unescape"}
        command(runtime, "state.compare_set", {"instance": refs["text"],
            "expected_revision": state_revision, "value": {"text": "&lt;later&gt;"}})
        changed_code = publish(runtime, owner, module,
            data=Path(module.__file__).read_bytes() + b'''
_original_execute = execute_unescape

def execute_unescape(context, inputs):
    result = _original_execute(context, inputs)
    result["value"]["value"] += " [edited]"
    return result
''', name="unescape-revision.py")
        changed_ref = put(runtime, html_unescape_definition(changed_code))
        edit(runtime, owner, [{"kind": "adopt", "child": "unescape", "definition": changed_ref}])
        assert count(runtime) == 1
        assert saved(runtime, first) == original
    with open_workspace(workspace) as runtime:
        with monkeypatch.context() as patch:
            patch.setattr(runtime, "_leaf", no_evaluation)
            assert runtime.invoke(first_request) == first
            assert saved(runtime, first) == original
            assert runtime.inspect(first["refs"]["execution"])["body"] == execution
            assert count(runtime) == 1
        later = submit(runtime, refs["unescape"], "decode-later")
        later_output = saved(runtime, later)
        assert later_output["value"] == tagged("<later> [edited]")
        assert {"kind": "definition", **changed_ref} in later_output["sources"]
        assert {"kind": "definition", **leaf_ref} not in later_output["sources"]
        later_body = runtime.inspect(later["refs"]["execution"])["body"]
        assert later_body["inputs"]["input"]["value"] == tagged("&lt;later&gt;")
        assert runtime.inspect(later_body["definition"]["ref"])["body"]["implementation"]["code"] == {
            **changed_code, "entrypoint": "execute_unescape"}
        assert count(runtime) == 2
        assert saved(runtime, first) == original


def test_admitted_expansion_failure_fresh_correction_and_reopen(tmp_path, monkeypatch):
    import plaina.text_html_unescape as module

    workspace = tmp_path / "workspace"
    with open_workspace(workspace) as runtime:
        owner = page(runtime)
        definition = put(runtime, html_unescape_definition(publish(runtime, owner, module)))
        node = edit(runtime, owner, [add("unescape", definition)])["refs"]["unescape"]
        failed_request = request(runtime, node, "too-large", {"input": tagged("&nGt;" * 11000)})
        failed = runtime.invoke(failed_request)
        assert failed["error"] is None and failed["disposition"] == "accepted"
        failure = runtime.inspect(failed["refs"]["execution"])["body"]
        assert failure["status"] == "failed"
        assert failure["error"]["code"] == "size_limit"
        assert failure["outputs"] is None
        assert "&nGt;" not in json.dumps(failure["error"])
        assert failure["inputs"]["input"]["value"] == tagged("&nGt;" * 11000)
        capture, = failure["inputs"]["input"]["sources"]
        assert capture["kind"] == "capture"
        assert runtime.read({"kind": "capture", "capture": capture["ref"]})["value"] == tagged("&nGt;" * 11000)
        assert saved(runtime, failed)["error"]["code"] == "execution_unsuccessful"
        conflict = runtime.invoke(request(runtime, node, "too-large", {"input": tagged("&lt;ok&gt;")}))
        assert conflict["error"]["code"] == "command_conflict"
        corrected_request = request(runtime, node, "corrected", {"input": tagged("&lt;ok&gt;")})
        corrected = runtime.invoke(corrected_request)
        assert corrected["error"] is None
        output = saved(runtime, corrected)
        assert output["value"] == tagged("<ok>")
        assert runtime.inspect(failed["refs"]["execution"])["body"] == failure
        assert count(runtime) == 2
    with open_workspace(workspace) as runtime:
        monkeypatch.setattr(runtime, "_leaf", no_evaluation)
        assert runtime.invoke(failed_request) == failed
        assert runtime.invoke(corrected_request) == corrected
        assert runtime.inspect(failed["refs"]["execution"])["body"] == failure
        assert saved(runtime, failed)["error"]["code"] == "execution_unsuccessful"
        assert saved(runtime, corrected) == output
        assert count(runtime) == 2


def test_executable_user_documentation():
    document = (ROOT / "docs/text-html-unescape.md").read_text(encoding="utf-8")
    blocks = [part.split("```", 1)[0] for part in document.split("```python\n")[1:]]
    assert blocks, "User documentation must contain executable examples"
    for block in blocks:
        exec(compile(block, "docs/text-html-unescape.md", "exec"), {})
