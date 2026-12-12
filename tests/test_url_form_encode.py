"""Ordered application/x-www-form-urlencoded bodies and retained form leaves."""

from contextlib import contextmanager
import hashlib
import json
import sys
from urllib.parse import parse_qsl

import pytest

from plaina.api import ApiError
from plaina.definitions import text_definition
import plaina.node_library as library
import plaina.text as text_module
import plaina.url_query as form
from plaina.runtime import open_workspace
from test_node_library import add, command, connect, edit, evaluate, json_value, put, submission, text_value
from test_url_query import (
    installed_candidate, observed_boundaries, retained_code, sqlite_rows,
)


PAIRS = [
    ["tag", "a b"], ["tag", "c+d"], ["", ""], ["slash", "a/b"],
    ["unicode", "é"], ["lines", "\r\n"],
]
EXPECTED = "tag=a+b&tag=c%2Bd&=&slash=a%2Fb&unicode=%C3%A9&lines=%0D%0A"


def rejected(code, function, *args):
    with pytest.raises(ApiError) as caught:
        function(*args)
    assert caught.value.error == {
        "code": code, "message": "URL form rejected: " + code,
        "refs": [], "evidence": [],
    }


def test_literal_body_vector_has_independent_parse_and_byte_oracles():
    authored = [list(pair) for pair in PAIRS]
    actual = form.encode_form(authored)
    assert actual == EXPECTED
    assert actual.encode("ascii") == b"tag=a+b&tag=c%2Bd&=&slash=a%2Fb&unicode=%C3%A9&lines=%0D%0A"
    assert [list(pair) for pair in parse_qsl(actual, keep_blank_values=True,
                                             encoding="utf-8", errors="strict")] == PAIRS
    assert authored == PAIRS
    assert form.encode_form([]) == ""


def test_form_preserves_duplicates_empty_pairs_and_literal_escaping():
    pairs = [["", ""], ["tag", "a+b"], ["tag", "%2f"], ["slash", "a/b"],
             ["tilde", "~"], ["space", " "]]
    assert form.encode_form(pairs) == "=&tag=a%2Bb&tag=%252f&slash=a%2Fb&tilde=~&space=+"
    assert [list(pair) for pair in parse_qsl(form.encode_form(pairs),
                                             keep_blank_values=True)] == pairs


def test_form_preserves_unicode_spelling_and_control_bytes():
    pairs = [["x", "\u00e9"], ["x", "e\u0301"], ["x", "\U0001f680"],
             ["%2f", "\x00\t\r\n"], [" padded ", "  "]]
    body = form.encode_form(pairs)
    assert body == "x=%C3%A9&x=e%CC%81&x=%F0%9F%9A%80&%252f=%00%09%0D%0A&+padded+=++"
    assert [list(pair) for pair in parse_qsl(body, keep_blank_values=True,
                                           encoding="utf-8", errors="strict")] == pairs


class ListSubclass(list):
    pass


class StringSubclass(str):
    pass


@pytest.mark.parametrize("pairs", [
    None, False, 0, "", {}, (), iter([]), ListSubclass(),
    [()], [("a", "b")], [ListSubclass(["a", "b"])], [[]], [["a"]],
    [["a", "b", "c"]], [["", ""], ["a", None]], [["a", 0]],
    [[True, "b"]], [["a", []]], [[b"a", "b"]],
    [[StringSubclass("a"), "b"]], [["a", StringSubclass("b")]],
])
def test_strict_shapes_are_rejected_without_coercion(pairs):
    rejected("invalid_command", form.encode_form, pairs)


@pytest.mark.parametrize("member", ["\ud800", "\udfff", "\ud83d\ude80"])
@pytest.mark.parametrize("position", [0, 1])
def test_unpaired_surrogates_in_later_pairs_are_invalid_utf8(member, position):
    row = ["payload", ""]
    row[position] = member
    rejected("invalid_utf8", form.encode_form, [["", ""], row])


def test_pair_count_and_exact_form_output_budget():
    assert form.encode_form([["", ""]] * 1024) == "=&" * 1023 + "="
    rejected("size_limit", form.encode_form, [["", ""]] * 1025)
    # The tagged Text envelope is exactly 26 bytes over the ASCII body.
    assert len(json.dumps({"kind": "text", "value": "=" + "a" * 65509},
                          ensure_ascii=False, separators=(",", ":")).encode()) == 65536
    assert form.encode_form([["", "a" * 65509]]) == "=" + "a" * 65509
    rejected("size_limit", form.encode_form, [["", "a" * 65510]])
    # Form spaces cost one byte, while slash expansion costs three.
    assert form.encode_form([["", " " * 65509]]) == "=" + "+" * 65509
    assert form.encode_form([["", "/" * 21835], ["", "aa"]]) == "=" + "%2F" * 21835 + "&=aa"
    rejected("size_limit", form.encode_form, [["", "/" * 21835], ["", "aaa"]])


def test_input_json_budget_counts_escaping_before_percent_expansion():
    # Compact input is exactly 65536 bytes, but NUL escaping makes one more
    # byte of input exceed the bound even though its form output would fit.
    pairs = [["", "\x00" * 10921 + "a"]]
    assert len(json.dumps(pairs, separators=(",", ":")).encode()) == 65536
    assert form.encode_form(pairs) == "=" + "%00" * 10921 + "a"
    rejected("size_limit", form.encode_form, [["", "\x00" * 10921 + "aa"]])
    rejected("size_limit", form.encode_form, [["", "a" * 65536]])
    rejected("size_limit", form.encode_form, [["", "\U0001f680" * 6000]])


def test_validation_detaches_every_pair_before_urlencode(monkeypatch):
    original = [["", ""], ["name", "value"]]
    seen = []
    real_urlencode = form.urlencode

    def boundary(pairs, **kwargs):
        assert pairs == [("", ""), ("name", "value")]
        assert pairs[1] is not original[1]
        assert kwargs == {"doseq": False, "safe": "", "encoding": "utf-8",
                          "errors": "strict", "quote_via": form.quote_plus}
        original[1][1] = "edited after capture"
        seen.append(pairs)
        return real_urlencode(pairs, **kwargs)

    monkeypatch.setattr(form, "urlencode", boundary)
    assert form.encode_form(original) == "=&name=value"
    assert original == [["", ""], ["name", "edited after capture"]]
    assert seen == [[("", ""), ("name", "value")]]
    seen.clear()
    rejected("invalid_command", form.encode_form, [["", ""], ["later", []]])
    rejected("invalid_utf8", form.encode_form, [["", ""], ["later", "\ud800"]])
    rejected("size_limit", form.encode_form, [["", "/" * 22000]])
    assert seen == []


def test_form_definition_is_compatible_pure_retained_leaf():
    code = {"source": {"object": "capture:1", "revision": "r", "sha256": "x"},
            "sha256": "x", "artifact_sha256": "a", "entrypoint": "unused"}
    original = json.loads(json.dumps(code))
    body = form.form_definition(code)
    assert code == original
    assert body["ports"] == [
        {"id": "input", "direction": "in", "type": {
            "type": "object", "required": ["kind", "value"],
            "additionalProperties": False,
            "properties": {"kind": {"const": "json"}, "value": {}}},
         "cardinality": "one", "mode": "value"},
        {"id": "run", "direction": "in", "type": {"type": "null"},
         "cardinality": "one", "mode": "action"},
        {"id": "value", "direction": "out", "type": {
            "type": "object", "required": ["kind", "value"],
            "additionalProperties": False,
            "properties": {"kind": {"const": "text"}, "value": {"type": "string"}}},
         "cardinality": "one", "mode": "value"},
    ]
    assert body["defaults"] == {}
    assert body["state"] == {"schema": {"type": "object", "additionalProperties": False},
                              "initial": {}}
    assert body["execution"] == {"behavior": "pure", "effects": []}
    assert body["implementation"]["code"]["entrypoint"] == "execute_form"


@pytest.mark.parametrize("inputs", [{}, {"input": None},
                                      {"input": {"value": text_value("x")}},
                                      {"input": {"value": {"kind": "json"}}}])
def test_execute_form_rejects_missing_or_wrong_observations(inputs):
    rejected("invalid_command", form.execute_form, None, inputs)


@contextmanager
def transformation_calls():
    calls = []
    previous = sys.getprofile()

    def profile(frame, event, arg):
        if event == "call" and (frame.f_code.co_filename.startswith("capture:")
                                or frame.f_code.co_name == "encode_form"):
            calls.append(frame.f_code.co_name)

    sys.setprofile(profile)
    try:
        yield calls
    finally:
        sys.setprofile(previous)


def test_retained_form_composition_previews_without_occurrence_and_reopens(
        tmp_path, installed_candidate):
    workspace = tmp_path / "workspace"
    sink_path = tmp_path / "untouched.txt"
    sink_path.write_bytes(b"untouched\x00\r\n")
    with open_workspace(workspace) as runtime, observed_boundaries([sink_path]) as effects:
        assert runtime.describe()["artifact_sha256"] == installed_candidate
        before = sqlite_rows(runtime, executions_only=True)
        codes = {name: retained_code(runtime, module) for name, module in
                 (("form", form), ("library", library), ("text", text_module))}
        definitions = {
            "form": put(runtime, form.form_definition(codes["form"])),
            "decode": put(runtime, library.node_definition(codes["library"], "decode_json")),
            "text": put(runtime, text_definition(codes["text"])),
            "consumer": put(runtime, text_definition(codes["text"], "join")),
        }
        sink_source = b'''from pathlib import Path
def execute(context, inputs):
    path = context.runtime.inspect(context.instance)["body"]["settings"]["path"]
    with Path(path).open("ab") as stream:
        stream.write(inputs["input"]["value"]["value"].encode("utf-8"))
    return {"value": inputs["input"]}
'''
        sink = form.form_definition(codes["form"])
        sink["ports"][0]["type"] = sink["ports"][-1]["type"]
        sink["execution"] = {"behavior": "explicit", "effects": ["local_commit"]}
        sink["implementation"]["code"].update(source=runtime.sources.retain(sink_source),
            sha256=hashlib.sha256(sink_source).hexdigest(), entrypoint="execute")
        definitions["sink"] = put(runtime, sink)
        root = command(runtime, "composition.create", {"name": "Form"})["refs"]["composition"]
        nodes = edit(runtime, root, [
            add("source", definitions["text"], state={"text": json.dumps(PAIRS, ensure_ascii=False)}),
            add("decode", definitions["decode"]), add("form", definitions["form"]),
            add("consumer", definitions["consumer"]),
            add("sink", definitions["sink"], {"path": str(sink_path)}),
            connect("source", "decode"), connect("decode", "form"),
            connect("form", "consumer", "parts"), connect("form", "sink"),
        ])
        assert sqlite_rows(runtime, executions_only=True) == before
        before = sqlite_rows(runtime)
        assert evaluate(runtime, nodes["form"])["value"] == text_value(EXPECTED)
        assert evaluate(runtime, nodes["consumer"])["value"] == text_value(EXPECTED)
        assert sqlite_rows(runtime) == before
        original_state = runtime.inspect(nodes["source"])["body"]["state_revision"]
        consumed = {"value": json_value(PAIRS), "sources": [
            {"kind": "state", "ref": nodes["source"], "revision": original_state},
            {"kind": "definition", **definitions["text"]},
            {"kind": "definition", **definitions["decode"]},
        ]}
        args = submission(runtime, nodes["form"])
        with transformation_calls() as calls:
            receipt = command(runtime, "execution.submit", args, "form-capture")
        assert "encode_form" in calls
        saved_request = {"kind": "execution_output", "execution": receipt["refs"]["execution"],
                         "port": "value"}
        saved = runtime.read(saved_request)
        assert saved == {"value": text_value(EXPECTED), "sources": [
            *consumed["sources"], {"kind": "definition", **definitions["form"]}]}
        execution = runtime.inspect(receipt["refs"]["execution"])["body"]
        assert execution["status"] == "succeeded"
        assert execution["definition"] == definitions["form"]
        assert execution["inputs"] == {"input": consumed}
        assert execution["outputs"] == {"value": saved}
        closure = runtime.inspect(execution["closure"])["body"]
        for name, node_name in (("form", "form"), ("decode", "decode"), ("text", "source")):
            body = closure["nodes"][nodes[node_name]["object"]]["definition"]
            assert body == runtime.inspect(definitions[name]["ref"])["body"]
            assert body["implementation"]["code"]["source"] == codes[
                "library" if name == "decode" else name]["source"]
        assert len(sqlite_rows(runtime, executions_only=True)["executions"]) == 1
        # Editing affects only fresh resolution; the original capture stays pinned.
        before = sqlite_rows(runtime, executions_only=True)
        command(runtime, "state.compare_set", {"instance": nodes["source"],
            "expected_revision": original_state, "value": {"text": '[["fresh","a+b"]]'}})
        assert evaluate(runtime, nodes["form"])["value"] == text_value("fresh=a%2Bb")
        assert sqlite_rows(runtime, executions_only=True) == before
        fresh = command(runtime, "execution.submit", submission(runtime, nodes["form"]), "fresh-form")
        fresh_request = {**saved_request, "execution": fresh["refs"]["execution"]}
        assert runtime.read(fresh_request)["value"] == text_value("fresh=a%2Bb")
        fresh_execution = runtime.inspect(fresh["refs"]["execution"])["body"]
        assert fresh_execution["inputs"]["input"]["value"] == json_value([["fresh", "a+b"]])
        fresh_state = runtime.inspect(nodes["source"])["body"]["state_revision"]
        assert fresh_state != original_state
        assert fresh_execution["inputs"]["input"]["sources"][0] == {
            "kind": "state", "ref": nodes["source"], "revision": fresh_state}
        before = sqlite_rows(runtime)
        with transformation_calls() as calls:
            assert runtime.read(saved_request) == saved
            assert command(runtime, "execution.submit", args, "form-capture") == receipt
            assert runtime.inspect(receipt["refs"]["execution"])["body"] == execution
        assert calls == []
        assert sqlite_rows(runtime) == before
        assert effects == []
    with open_workspace(workspace) as runtime, observed_boundaries([sink_path]) as effects:
        with transformation_calls() as calls:
            assert runtime.read(saved_request) == saved
            assert runtime.read(fresh_request)["value"] == text_value("fresh=a%2Bb")
            assert command(runtime, "execution.submit", args, "form-capture") == receipt
            assert runtime.inspect(receipt["refs"]["execution"])["body"] == execution
        assert calls == []
        assert effects == []
        assert sqlite_rows(runtime) == before
        assert len(sqlite_rows(runtime, executions_only=True)["executions"]) == 2
    assert sink_path.read_bytes() == b"untouched\x00\r\n"


def test_well_tagged_malformed_payload_records_failure_then_fresh_correction(
        tmp_path, installed_candidate):
    with open_workspace(tmp_path) as runtime:
        code = retained_code(runtime, form)
        definition = put(runtime, form.form_definition(code))
        root = command(runtime, "composition.create", {"name": "Failure"})["refs"]["composition"]
        node = edit(runtime, root, [add("form", definition)])["form"]
        bad = submission(runtime, node, {"input": json_value([["name", []]])})
        failed = command(runtime, "execution.submit", bad, "bad-form")
        execution = runtime.inspect(failed["refs"]["execution"])["body"]
        assert execution["status"] == "failed"
        assert execution["outputs"] is None
        assert execution["inputs"]["input"]["value"] == json_value([["name", []]])
        assert execution["error"] == {"code": "invalid_command",
            "message": "URL form rejected: invalid_command", "refs": [], "evidence": []}
        failed_request = {"kind": "execution_output", "execution": failed["refs"]["execution"],
                          "port": "value"}
        assert runtime.read(failed_request)["error"]["code"] == "execution_unsuccessful"
        good = submission(runtime, node, {"input": json_value([["name", "a b"]])})
        conflict = runtime.invoke({"id": "bad-form", "op": "execution.submit", "args": good})
        assert conflict["error"]["code"] == "command_conflict"
        corrected = command(runtime, "execution.submit", good, "good-form")
        corrected_request = {**failed_request, "execution": corrected["refs"]["execution"]}
        assert runtime.read(corrected_request)["value"] == text_value("name=a+b")
        assert runtime.inspect(failed["refs"]["execution"])["body"] == execution
        before = sqlite_rows(runtime)
    with open_workspace(tmp_path) as runtime, transformation_calls() as calls:
        assert command(runtime, "execution.submit", bad, "bad-form") == failed
        assert runtime.read(failed_request)["error"]["code"] == "execution_unsuccessful"
        assert runtime.read(corrected_request)["value"] == text_value("name=a+b")
        assert runtime.inspect(failed["refs"]["execution"])["body"] == execution
        assert sqlite_rows(runtime) == before
        assert calls == []


def test_form_does_not_bypass_enclosing_runtime_evaluation_budget(tmp_path, installed_candidate):
    with open_workspace(tmp_path) as runtime:
        definitions = {
            "text": put(runtime, text_definition(retained_code(runtime, text_module))),
            "decode": put(runtime, library.node_definition(retained_code(runtime, library), "decode_json")),
            "form": put(runtime, form.form_definition(retained_code(runtime, form))),
            "join": put(runtime, text_definition(retained_code(runtime, text_module), "join")),
        }
        root = command(runtime, "composition.create", {"name": "Bounded"})["refs"]["composition"]
        edits = [add("source", definitions["text"], state={"text": json.dumps([["", "a" * 65000]])}),
                 add("decode", definitions["decode"]), add("form", definitions["form"]),
                 connect("source", "decode"), connect("decode", "form")]
        previous = "form"
        for index in range(16):
            name = "join" + str(index)
            edits.extend([add(name, definitions["join"]), connect(previous, name, "parts")])
            previous = name
        nodes = edit(runtime, root, edits)
        assert evaluate(runtime, nodes["form"])["value"] == text_value("=" + "a" * 65000)
        before = sqlite_rows(runtime, executions_only=True)
        result = runtime.evaluate({"node": nodes[previous], "port": "value"})
        assert result["error"]["code"] == "size_limit"
        refused = runtime.invoke({"id": "over-budget", "op": "execution.submit",
                                  "args": submission(runtime, nodes[previous])})
        assert refused["disposition"] == "rejected"
        assert refused["error"]["code"] == "size_limit"
        assert sqlite_rows(runtime, executions_only=True) == before
