"""Ordered application/x-www-form-urlencoded bodies and retained form leaves."""

from contextlib import closing
import hashlib
import json
from pathlib import Path
import sqlite3
from urllib.parse import parse_qsl

import pytest

from plaina.api import ApiError
from plaina.definitions import text_definition
import plaina.node_library as library
import plaina.text as text_module
import plaina.url_query as form
from plaina.runtime import open_workspace
from test_node_library import add, command, connect, edit, evaluate, json_value, put, submission, text_value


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


def _source_code(runtime, module):
    source = Path(module.__file__).read_bytes()
    return {"source": runtime.sources.retain(source),
            "sha256": hashlib.sha256(source).hexdigest(),
            "artifact_sha256": runtime.describe()["artifact_sha256"] or "a" * 64,
            "entrypoint": "unused"}


def _execution_count(runtime):
    with closing(sqlite3.connect(runtime.workspace.database)) as database:
        return database.execute("SELECT count(*) FROM executions").fetchone()[0]


def test_retained_form_composition_previews_without_occurrence_and_reopens(tmp_path):
    workspace = tmp_path / "workspace"
    with open_workspace(workspace) as runtime:
        codes = {name: _source_code(runtime, module) for name, module in
                 (("form", form), ("library", library), ("text", text_module))}
        definitions = {
            "form": put(runtime, form.form_definition(codes["form"])),
            "decode": put(runtime, library.node_definition(codes["library"], "decode_json")),
            "text": put(runtime, text_definition(codes["text"])),
        }
        root = command(runtime, "composition.create", {"name": "Form"})["refs"]["composition"]
        nodes = edit(runtime, root, [
            add("source", definitions["text"], state={"text": json.dumps(PAIRS, ensure_ascii=False)}),
            add("decode", definitions["decode"]), add("form", definitions["form"]),
            connect("source", "decode"), connect("decode", "form"),
        ])
        assert evaluate(runtime, nodes["form"])["value"] == text_value(EXPECTED)
        assert _execution_count(runtime) == 0
        args = submission(runtime, nodes["form"])
        receipt = command(runtime, "execution.submit", args, "form-capture")
        saved_request = {"kind": "execution_output", "execution": receipt["refs"]["execution"],
                         "port": "value"}
        saved = runtime.read(saved_request)
        assert saved["value"] == text_value(EXPECTED)
        assert runtime.inspect(receipt["refs"]["execution"])["body"]["status"] == "succeeded"
    with open_workspace(workspace) as runtime:
        assert runtime.read(saved_request) == saved
        assert command(runtime, "execution.submit", args, "form-capture") == receipt
        assert _execution_count(runtime) == 1


def test_well_tagged_malformed_payload_records_failure_then_fresh_correction(tmp_path):
    with open_workspace(tmp_path) as runtime:
        code = _source_code(runtime, form)
        definition = put(runtime, form.form_definition(code))
        root = command(runtime, "composition.create", {"name": "Failure"})["refs"]["composition"]
        node = edit(runtime, root, [add("form", definition)])["form"]
        bad = submission(runtime, node, {"input": json_value([["name", []]])})
        failed = command(runtime, "execution.submit", bad, "bad-form")
        execution = runtime.inspect(failed["refs"]["execution"])["body"]
        assert execution["status"] == "failed"
        assert execution["outputs"] is None
        assert execution["error"]["code"] == "invalid_command"
        good = submission(runtime, node, {"input": json_value([["name", "a b"]])})
        corrected = command(runtime, "execution.submit", good, "good-form")
        assert runtime.read({"kind": "execution_output", "execution": corrected["refs"]["execution"],
                             "port": "value"})["value"] == text_value("name=a+b")
