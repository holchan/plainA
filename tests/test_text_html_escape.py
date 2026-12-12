"""Literal HTML text preparation through an installed wheel and real persistence."""

from contextlib import closing
from copy import deepcopy
import hashlib
import importlib
import json
from pathlib import Path
import sqlite3

import pytest

from plaina.api import ApiError
from plaina.definitions import text_definition
from plaina.node_library import node_definition
from plaina.runtime import open_workspace
from plaina.sources import FileStore
from plaina.text_html_escape import escape_html_text, execute_escape, html_escape_definition
from test_runtime import add, binding, command, edit, page, put, saved, submit


ROOT = Path(__file__).resolve().parents[1]
LITERAL = '<a title="x">O\'Reilly &amp;</a>'
ESCAPED = '&lt;a title=&quot;x&quot;&gt;O&#x27;Reilly &amp;amp;&lt;/a&gt;'


@pytest.fixture(autouse=True)
def installed_candidate():
    for name in ("text_html_escape", "text", "node_library", "definitions", "runtime", "serialization"):
        module = importlib.import_module("plaina." + name)
        path = Path(module.__file__).resolve()
        assert not path.is_relative_to(ROOT / "src"), "Use an isolated installed wheel on PYTHONPATH"
        assert path.read_bytes() == (ROOT / "src/plaina" / (name + ".py")).read_bytes()


def tagged(value):
    return {"kind": "text", "value": value}


def observations(value=""):
    return {"input": {"value": tagged(value), "sources": []}}


@pytest.mark.parametrize("literal,expected", [
    (LITERAL, ESCAPED), ("&< >\"'", "&amp;&lt; &gt;&quot;&#x27;"),
    ("&amp; &#x27; &#39; &lt;", "&amp;amp; &amp;#x27; &amp;#39; &amp;lt;"),
    ("", ""), ("a\r\nb\rc\n\x00\t", "a\r\nb\rc\n\x00\t"),
    ("\u00e9/e\u0301/\U0001f9ed/\u2028/\ufeff", "\u00e9/e\u0301/\U0001f9ed/\u2028/\ufeff"),
    ("${next} $$ {{x}} %20 /?=", "${next} $$ {{x}} %20 /?="),
    ("<script>alert('x')</script>", "&lt;script&gt;alert(&#x27;x&#x27;)&lt;/script&gt;"),
])
def test_independent_literal_oracles(literal, expected):
    inputs = observations(literal)
    before = deepcopy(inputs)
    assert escape_html_text(literal) == expected
    assert execute_escape(None, inputs) == {"value": tagged(expected)}
    assert inputs == before


class StringSubclass(str):
    pass


class DictSubclass(dict):
    pass


class ListSubclass(list):
    pass


@pytest.mark.parametrize("bad,code", [
    (None, "invalid_command"), (False, "invalid_command"), (12, "invalid_command"),
    (b"private-payload", "invalid_command"), ({}, "invalid_command"), ([], "invalid_command"),
    (StringSubclass("private-payload"), "invalid_command"),
    (float("nan"), "invalid_command"), (float("inf"), "invalid_command"),
    ("private-payload\ud800", "invalid_utf8"), ("\udfff", "invalid_utf8"),
    ("a" * 65537, "size_limit"),
], ids=["none", "bool", "integer", "bytes", "dict", "list", "subclass",
        "nan", "infinity", "high-surrogate", "low-surrogate", "oversize"])
def test_helper_and_leaf_refuse_invalid_text(bad, code):
    for function, argument in ((escape_html_text, bad), (lambda x: execute_escape(None, x), observations(bad))):
        with pytest.raises(ApiError) as caught:
            function(argument)
        assert caught.value.error["code"] == code
        assert "private-payload" not in json.dumps(caught.value.error)


@pytest.mark.parametrize("bad", [
    None, [], {}, {"input": {"value": tagged("")}},
    {"input": {"value": tagged(""), "sources": {}}},
    {"input": {"value": {"kind": "json", "value": ""}, "sources": []}},
    {"input": {"value": {**tagged(""), "extra": True}, "sources": []}},
    DictSubclass(observations()),
    {"input": {"value": tagged(""), "sources": ListSubclass()}},
    {"input": {"value": tagged(""), "sources": [{"kind": "capture"}]}},
])
def test_leaf_refuses_malformed_envelopes(bad):
    with pytest.raises(ApiError) as caught:
        execute_escape(None, bad)
    assert caught.value.error["code"] == "invalid_command"


@pytest.mark.parametrize("bad,code", [
    (b"private-payload", "invalid_command"), (float("nan"), "invalid_command"),
    (StringSubclass("private-payload"), "invalid_command"),
    ("private-payload\ud800", "invalid_utf8"), ("a" * 65536, "size_limit"),
], ids=["bytes", "nan", "subclass", "surrogate", "oversize"])
def test_unused_later_data_is_validated_before_transform(bad, code):
    inputs = observations("&")
    inputs["unused"] = bad
    with pytest.raises(ApiError) as caught:
        execute_escape(None, inputs)
    assert caught.value.error["code"] == code
    assert "private-payload" not in json.dumps(caught.value.error)


def test_cycles_are_sanitized_even_in_unconsumed_data():
    inputs = observations("&")
    inputs["unused"] = inputs
    with pytest.raises(ApiError) as caught:
        execute_escape(None, inputs)
    assert caught.value.error["code"] == "invalid_command"


def test_inclusive_bytes_and_expansion_one_over():
    # Independent compact JSON lengths: helper request 12, tagged result 26,
    # full observation request 59. Tagged results (including JSON escapes) count.
    assert len(b'{"input":{"value":{"kind":"text","value":""},"sources":[]}}') == 59
    assert escape_html_text("a" * 65510) == "a" * 65510
    assert escape_html_text("&" * 13102) == "&amp;" * 13102  # 26 + 65510
    assert escape_html_text("\x00" * 10918 + "aa") == "\x00" * 10918 + "aa"
    assert escape_html_text("\U0001f9ed" * 16377 + "aa") == "\U0001f9ed" * 16377 + "aa"
    assert execute_escape(None, observations("a" * 65477)) == {"value": tagged("a" * 65477)}
    for text in ("a" * 65511, "&" * 13102 + "a", "\x00" * 10918 + "aaa",
                 "\U0001f9ed" * 16377 + "aaa"):
        with pytest.raises(ApiError) as caught:
            escape_html_text(text)
        assert caught.value.error["code"] == "size_limit"
    with pytest.raises(ApiError) as caught:
        execute_escape(None, observations("a" * 65478))
    assert caught.value.error["code"] == "size_limit"


def test_complete_request_depth_and_value_budgets_are_inclusive():
    # These intentionally unknown inputs pass the codec at the inclusive bound,
    # then fail shape validation. One more container/value fails admission first.
    for depth, code in ((15, "invalid_command"), (16, "size_limit")):
        nested = None
        for _ in range(depth):
            nested = [nested]
        with pytest.raises(ApiError) as caught:
            execute_escape(None, {"unused": nested})
        assert caught.value.error["code"] == code
    # Root + key + list = 3 occurrences; all list members count, even unused.
    for members, code in ((16381, "invalid_command"), (16382, "size_limit")):
        with pytest.raises(ApiError) as caught:
            execute_escape(None, {"unused": [0] * members})
        assert caught.value.error["code"] == code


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


def test_detached_factory_and_exact_existing_schemas():
    code = {"source": {"workspace": "w", "object": "c"}, "sha256": "a" * 64,
            "artifact_sha256": "b" * 64, "entrypoint": "unused"}
    original = deepcopy(code)
    body = html_escape_definition(code)
    assert code == original
    assert body["execution"] == {"behavior": "pure", "effects": []}
    assert body["defaults"] == {}
    assert body["state"] == {"schema": {"type": "object", "additionalProperties": False}, "initial": {}}
    assert [p["id"] for p in body["ports"]] == ["input", "run", "value"]
    assert body["ports"][1] == {"id": "run", "direction": "in", "mode": "action",
                                "cardinality": "one", "type": {"type": "null"}}
    text_schema = node_definition(code, "decode_json")["ports"][0]["type"]
    assert body["ports"][0]["type"] == body["ports"][-1]["type"] == text_schema
    body["ports"][0]["type"]["properties"]["kind"]["const"] = "changed"
    body["implementation"]["code"]["source"]["object"] = "changed"
    assert html_escape_definition(code)["ports"][0]["type"] == text_schema
    assert code == original


def test_installed_text_escape_join_and_template_retention(tmp_path, monkeypatch):
    import plaina.text as text_module
    import plaina.text_html_escape as escape_module
    workspace = tmp_path / "workspace"
    with open_workspace(workspace) as runtime:
        owner = page(runtime)
        text_code = publish(runtime, owner, text_module)
        escape_code = publish(runtime, owner, escape_module)
        leaf_body = html_escape_definition(escape_code)
        leaf_ref = put(runtime, leaf_body)
        text_ref = put(runtime, text_definition(text_code))
        template_ref = put(runtime, text_definition(text_code, "template"))
        join_ref = put(runtime, text_definition(text_code, "join"))
        refs = edit(runtime, owner, [
            add("text", text_ref, initial={"text": LITERAL + " ${next}"}),
            add("escape", leaf_ref), add("join", join_ref),
            add("report", template_ref, {"pattern": tagged("<p>${body}</p>")}),
            binding(("text", "value"), ("escape", "input")),
            binding(("escape", "value"), ("join", "parts"))])["refs"]
        assert count(runtime) == 0
        expected = ESCAPED + " ${next}"
        assert runtime.evaluate({"node": refs["join"], "port": "value"})["value"] == tagged(expected)
        assert count(runtime) == 0
        first_request = request(runtime, refs["escape"], "escape-first")
        first = runtime.invoke(first_request)
        assert first["error"] is None
        original = saved(runtime, first)
        execution = runtime.inspect(first["refs"]["execution"])["body"]
        assert execution["status"] == "succeeded"
        assert count(runtime) == 1
        assert original["value"] == tagged(expected)
        assert execution["inputs"]["input"]["value"] == tagged(LITERAL + " ${next}")
        for source in runtime.evaluate({"node": refs["text"], "port": "value"})["sources"]:
            assert source in execution["inputs"]["input"]["sources"]
        input_captures = [source for source in execution["inputs"]["input"]["sources"]
                          if source["kind"] == "capture"]
        assert len(input_captures) == 1
        assert runtime.read({"kind": "capture", "capture": input_captures[0]["ref"]})["value"] == tagged(
            LITERAL + " ${next}")
        state_revision = runtime.inspect(refs["text"])["body"]["state_revision"]
        assert {"kind": "state", "ref": refs["text"], "revision": state_revision} in original["sources"]
        for definition in (leaf_ref, text_ref):
            assert {"kind": "definition", **definition} in original["sources"]
        assert runtime.inspect(execution["definition"]["ref"])["body"]["implementation"]["code"] == {
            **escape_code, "entrypoint": "execute_escape"}
        # Compose the retained escaped value into the existing Template, once.
        report = submit(runtime, refs["report"], "report-first", {
            "values": {"kind": "json", "value": {"body": original["value"]["value"], "next": "wrong"}}})
        assert saved(runtime, report)["value"] == tagged("<p>" + ESCAPED + " ${next}</p>")
        command(runtime, "state.compare_set", {"instance": refs["text"],
            "expected_revision": state_revision, "value": {"text": "<later>"}})
        # Adopt a newly retained code/definition revision through an ordinary edit.
        changed_code = publish(runtime, owner, escape_module,
            data=Path(escape_module.__file__).read_bytes() + b'''
_original_execute = execute_escape
def execute_escape(context, inputs):
    result = _original_execute(context, inputs)
    result["value"]["value"] += " [edited]"
    return result
''', name="escape-revision.py")
        changed_ref = put(runtime, html_escape_definition(changed_code))
        edit(runtime, owner, [{"kind": "adopt", "child": "escape", "definition": changed_ref}])
        assert count(runtime) == 2
        later = submit(runtime, refs["escape"], "escape-later")
        later_saved = saved(runtime, later)
        assert later_saved["value"] == tagged("&lt;later&gt; [edited]")
        assert {"kind": "definition", **changed_ref} in later_saved["sources"]
        assert {"kind": "definition", **leaf_ref} not in later_saved["sources"]
        later_body = runtime.inspect(later["refs"]["execution"])["body"]
        assert later_body["inputs"]["input"]["value"] == tagged("<later>")
        assert runtime.inspect(later_body["definition"]["ref"])["body"]["implementation"]["code"] == {
            **changed_code, "entrypoint": "execute_escape"}
        assert saved(runtime, first) == original
    with open_workspace(workspace) as runtime:
        def unexpected_evaluation(*args, **kwargs):
            pytest.fail("Replay or retained read reevaluated a leaf")
        monkeypatch.setattr(runtime, "_leaf", unexpected_evaluation)
        assert runtime.invoke(first_request) == first
        assert saved(runtime, first) == original
        assert saved(runtime, later) == later_saved
        assert saved(runtime, report)["value"] == tagged("<p>" + ESCAPED + " ${next}</p>")
        assert count(runtime) == 3


def test_expansion_failure_correction_and_reopen(tmp_path, monkeypatch):
    import plaina.text_html_escape as module
    workspace = tmp_path / "workspace"
    with open_workspace(workspace) as runtime:
        owner = page(runtime)
        ref = put(runtime, html_escape_definition(publish(runtime, owner, module)))
        node = edit(runtime, owner, [add("escape", ref)])["refs"]["escape"]
        failed_request = request(runtime, node, "too-large", {"input": tagged("&" * 14000)})
        failed = runtime.invoke(failed_request)
        assert failed["error"] is None and failed["disposition"] == "accepted"
        failure = runtime.inspect(failed["refs"]["execution"])["body"]
        assert failure["status"] == "failed"
        assert failure["error"]["code"] == "size_limit"
        assert failure["outputs"] is None
        assert "&amp;" not in json.dumps(failure["error"])
        assert failure["inputs"]["input"]["value"] == tagged("&" * 14000)
        capture, = failure["inputs"]["input"]["sources"]
        assert capture["kind"] == "capture"
        assert runtime.read({"kind": "capture", "capture": capture["ref"]})["value"] == tagged("&" * 14000)
        conflict = runtime.invoke(request(runtime, node, "too-large", {"input": tagged("<&>")}))
        assert conflict["error"]["code"] == "command_conflict"
        corrected_request = request(runtime, node, "corrected", {"input": tagged("<&>")})
        corrected = runtime.invoke(corrected_request)
        assert corrected["error"] is None
        output = saved(runtime, corrected)
        assert output["value"] == tagged("&lt;&amp;&gt;")
        assert runtime.inspect(failed["refs"]["execution"])["body"] == failure
        assert count(runtime) == 2
    with open_workspace(workspace) as runtime:
        def unexpected_evaluation(*args, **kwargs):
            pytest.fail("Replay or retained read reevaluated a leaf")
        monkeypatch.setattr(runtime, "_leaf", unexpected_evaluation)
        assert runtime.invoke(failed_request) == failed
        assert runtime.invoke(corrected_request) == corrected
        assert runtime.inspect(failed["refs"]["execution"])["body"] == failure
        assert saved(runtime, corrected) == output
        assert count(runtime) == 2
