"""Supplied TOML boundaries and real installed-source retained compositions."""

from contextlib import closing
from copy import deepcopy
from inspect import getsource
import json
from pathlib import Path
import sqlite3
import sys
from textwrap import dedent
import tomllib

import pytest

from plaina.api import ApiError, MAX_BYTES, MAX_DEPTH
from plaina.definitions import text_definition
import plaina.node_library as library
from plaina.runtime import open_workspace
from plaina.serialization import Limits
import plaina.toml_nodes as codec
from test_csv_nodes import (
    captured_code, database_rows, executions, request, retained_text_source, set_text,
)
from test_runtime import add, binding, command, definition, edit, page, port, put, saved, submit

ROOT = Path(__file__).resolve().parents[1]
ORIGINAL = '# request\n[request]\nname = "Ada"\nretries = 2\nenabled = true\ntags = ["x", "y"]\n'
DOCUMENT = {"request": {"name": "Ada", "retries": 2, "enabled": True, "tags": ["x", "y"]}}


def tagged(kind, value):
    return {"kind": kind, "value": value}


def leaf_input(text, sources=None):
    return {"input": {"value": tagged("text", text), "sources": sources or []}}


def rejects(operation, value, code="invalid_command"):
    with pytest.raises(ApiError) as caught:
        operation(value)
    assert caught.value.error == {"code": code, "message": "TOML decoding rejected",
                                  "refs": [], "evidence": []}


def compact(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def test_complete_literal_document_and_toml_families():
    assert codec.decode_toml(ORIGINAL) == DOCUMENT
    assert codec.decode_toml("") == codec.decode_toml("# private-payload\n\n") == {}
    supplied = '''literal = '${HOME}/~' # no lookup
unicode = "e\\u0301🧭"
big = 9007199254740993
hex = 0xDEAD_BEEF
float = 1.25
mixed = [true, 3, "x", {a = ["second", "first"]}]
[[items]]
name = "one"
[[items]]
name = "two"
[last]
"dotted.key" = "kept"
'''
    assert codec.decode_toml(supplied) == {
        "literal": "${HOME}/~", "unicode": "e\u0301🧭", "big": 9007199254740993,
        "hex": 3735928559, "float": 1.25,
        "mixed": [True, 3, "x", {"a": ["second", "first"]}],
        "items": [{"name": "one"}, {"name": "two"}], "last": {"dotted.key": "kept"}}
    assert codec.decode_toml("s = '''line one\nline two'''\n") == {"s": "line one\nline two"}


def test_malformed_later_members_and_non_json_native_values_refuse_whole_document():
    for suffix in ('[later]\nsecret = "private-payload',
                   '[later]\nx = 1\nx = 2', '[request]\nx = 1',
                   '[later]\nx = 1979-05-27', '[later]\nx = 07:32:00',
                   '[later]\nx = 1979-05-27T07:32:00',
                   '[later]\nx = [{nested = [1979-05-27T07:32:00Z]}]',
                   '[later]\nx = [1, nan]', '[later]\nx = {bad = -inf}',
                   '[later]\nx = 1e9999'):
        rejects(codec.decode_toml, ORIGINAL + suffix)


def test_exact_builtin_input_and_unicode_refusals():
    class TextSubclass(str):
        pass

    for value in (None, True, 1, 1.5, b"x=1", bytearray(b"x=1"), [], {},
                  iter(["x=1"]), TextSubclass("x=1")):
        rejects(codec.decode_toml, value)
    for value in ('x="\ud800"', "#" + "x" * 65536 + "\udfff"):
        rejects(codec.decode_toml, value, "invalid_utf8")
        rejects(lambda v: codec.execute_decode(None, leaf_input(v)), value, "invalid_utf8")
    rejects(lambda v: codec.execute_decode(None, leaf_input(v)), TextSubclass("x=1"))


def test_complete_tagged_helper_request_and_output_byte_boundaries(monkeypatch):
    calls = []
    real_loads = tomllib.loads

    def observed(text):
        calls.append(True)
        return real_loads(text)

    monkeypatch.setattr(tomllib, "loads", observed)
    for fill in ("x", "é"):
        overhead = len(compact(tagged("text", "#")))
        count, remainder = divmod(65536 - overhead, len(fill.encode("utf-8")))
        exact = "#" + fill * count + "x" * remainder
        assert len(compact(tagged("text", exact))) == 65536
        assert codec.decode_toml(exact) == {}
        count_calls = len(calls)
        rejects(codec.decode_toml, exact + "x", "size_limit")
        assert len(calls) == count_calls  # Refused before parsing.
    # Literal tabs expand in JSON; both complete envelopes count.
    overhead = len(compact(tagged("json", {"x": ""})))
    count, remainder = divmod(65536 - overhead, 2)
    value = '\t' * count + "x" * remainder
    exact = "x='" + value + "'"
    expected = {"x": value}
    assert len(compact(tagged("json", expected))) == 65536
    assert len(compact(tagged("text", exact))) < 65536
    assert codec.decode_toml(exact) == expected
    rejects(codec.decode_toml, exact[:-1] + "x'", "size_limit")
    # Raw byte excess is refused before tomllib as well as envelope excess.
    count_calls = len(calls)
    rejects(codec.decode_toml, "#" + "x" * 65536, "size_limit")
    assert len(calls) == count_calls


def test_complete_leaf_output_byte_boundary_independent_of_input_budget():
    # Dotted keys expand to nested JSON objects, making output larger than input.
    document = ""
    for _ in range(10):
        document = {"a": document}
    overhead = len(compact({"value": tagged("json", document)}))
    value = "x" * (65536 - overhead)
    expected = value
    for _ in range(10):
        expected = {"a": expected}
    supplied = ".".join(["a"] * 10) + "='" + value + "'"
    assert len(compact(leaf_input(supplied + "x"))) < 65536
    assert len(compact({"value": tagged("json", expected)})) == 65536
    assert codec.execute_decode(None, leaf_input(supplied)) == {"value": tagged("json", expected)}
    rejects(lambda s: codec.execute_decode(None, leaf_input(s)), supplied[:-1] + "x'", "size_limit")


def test_complete_helper_and_leaf_depth_and_value_boundaries():
    # The tagged root and document consume two container levels.
    for operation, arrays in ((codec.decode_toml, 14),
                              (lambda s: codec.execute_decode(None, leaf_input(s)), 13)):
        exact = "x=" + "[" * arrays + "0" + "]" * arrays
        operation(exact)
        rejects(operation, "x=[" + "[" * arrays + "0" + "]" * arrays + "]", "size_limit")
    # Keys count as values. Tagged document/key/array consume seven occurrences.
    for operation, count in ((codec.decode_toml, 16377),
                             (lambda s: codec.execute_decode(None, leaf_input(s)), 16375)):
        supplied = "x=[" + ",".join(["0"] * count) + "]"
        result = operation(supplied)
        document = result if operation is codec.decode_toml else result["value"]["value"]
        assert document == {"x": [0] * count}
        rejects(operation, supplied[:-1] + ",0]", "size_limit")


def test_parser_resource_failures_are_sanitized_and_globals_unchanged(monkeypatch):
    before = (sys.getrecursionlimit(), sys.get_int_max_str_digits(), MAX_BYTES, MAX_DEPTH, Limits())
    for failure in (RecursionError, MemoryError, ValueError):
        def broken(text):
            raise failure("private-payload")
        with monkeypatch.context() as patch:
            patch.setattr(tomllib, "loads", broken)
            rejects(codec.decode_toml, ORIGINAL, "size_limit")
    rejects(codec.decode_toml, "x=" + "[" * 2000 + "0" + "]" * 2000, "size_limit")
    assert before == (sys.getrecursionlimit(), sys.get_int_max_str_digits(), MAX_BYTES, MAX_DEPTH, Limits())


def test_complete_observations_and_all_sources_are_validated_and_detached():
    source = {"kind": "state", "ref": {"workspace": "w", "object": "o"}, "revision": "s1"}
    supplied = leaf_input(ORIGINAL, [source])
    before = deepcopy(supplied)
    output = codec.execute_decode(None, supplied)
    assert output == {"value": tagged("json", DOCUMENT)} and supplied == before
    output["value"]["value"]["request"]["tags"].append("caller mutation")
    assert codec.execute_decode(None, supplied) == {"value": tagged("json", DOCUMENT)}
    for invalid in ({}, {"input": tagged("text", ORIGINAL)},
                    {**supplied, "extra": None}, leaf_input(ORIGINAL, [source, {**source, "bad": 1}]),
                    leaf_input(ORIGINAL, [source, {**source, "revision": None}]),
                    {"input": {"value": tagged("json", ORIGINAL), "sources": []}},
                    {"input": {**supplied["input"], "extra": None}}):
        rejects(lambda value: codec.execute_decode(None, value), invalid)
    # The full inherited source list, not just Text, consumes byte/value budgets.
    empty = leaf_input("#", [source])
    source["revision"] = "x" * (65536 - len(compact(empty)) + 2)
    assert len(compact(leaf_input("#", [source]))) == 65536
    assert codec.execute_decode(None, leaf_input("#", [source])) == {"value": tagged("json", {})}
    source["revision"] += "x"
    rejects(lambda v: codec.execute_decode(None, v), leaf_input("#", [source]), "size_limit")
    many = [{"kind": "state", "ref": {"workspace": "w", "object": "o"}, "revision": "s"}] * 1200
    assert len(compact(leaf_input("", many))) > 65536
    rejects(lambda v: codec.execute_decode(None, v), leaf_input("", many), "size_limit")


def test_declaration_contract_and_complete_code_validation():
    code = {"source": {"workspace": "unread", "object": "unread"}, "sha256": "a" * 64,
            "artifact_sha256": "b" * 64, "entrypoint": "unused"}
    original = deepcopy(code)
    body = codec.toml_definition(code)
    assert code == original
    assert body["implementation"]["code"] == {**code, "entrypoint": "execute_decode"}
    assert body["defaults"] == {}
    assert body["state"] == {"schema": {"type": "object", "additionalProperties": False}, "initial": {}}
    assert body["execution"] == {"behavior": "pure", "effects": []}
    assert [(p["id"], p["direction"], p["cardinality"], p["mode"]) for p in body["ports"]] == [
        ("input", "in", "one", "value"), ("run", "in", "one", "action"), ("value", "out", "one", "value")]
    assert body["ports"][1]["type"] == {"type": "null"}
    assert body["ports"][0]["type"] == text_definition(code)["ports"][0]["type"]
    assert body["ports"][2]["type"] == library.node_definition(code, "select")["ports"][0]["type"]
    body["implementation"]["code"]["source"].clear()
    body["ports"][0]["type"].clear()
    assert codec.toml_definition(code)["implementation"]["code"]["source"] == original["source"]
    for invalid in ({}, {**code, "extra": True}, {**code, "sha256": "bad"},
                    {**code, "source": {**code["source"], "extra": True}}):
        rejects(codec.toml_definition, invalid, "invalid_declaration")


def composition(runtime, sink, value):
    root = page(runtime)
    codes = {name: captured_code(runtime, root, "plaina." + name)
             for name in ("toml_nodes", "text", "node_library")}
    declarations = {"toml": put(runtime, codec.toml_definition(codes["toml_nodes"])),
                    "text": put(runtime, text_definition(codes["text"]))}
    declarations.update({op: put(runtime, library.node_definition(codes["node_library"], op))
                         for op in ("select", "encode_json")})
    sink_definition = definition(runtime, runtime.sources, '''from pathlib import Path
def execute(context, inputs):
    path = context.runtime.inspect(context.instance)["body"]["settings"]["sink"]
    with Path(path).open("ab") as stream:
        stream.write(inputs["input"]["value"]["value"].encode("utf-8"))
    return {"value": inputs["input"]}
''', [port("run", "in", action=True), port("input", "in"), port("value")],
        behavior="explicit", effects=["local_commit"])
    assert executions(runtime) == 0 and sink.read_bytes() == b"unchanged"
    refs = edit(runtime, root, [add("text", declarations["text"], initial={"text": "draft"}),
        add("toml", declarations["toml"]), add("select", declarations["select"],
        {"path": tagged("json", ["request", "name"])}), add("encode", declarations["encode_json"]),
        add("sink", sink_definition, {"sink": str(sink)})])["refs"]
    assert executions(runtime) == 0 and sink.read_bytes() == b"unchanged"
    edit(runtime, root, [binding(("text", "value"), ("toml", "input")),
        binding(("toml", "value"), ("select", "input")), binding(("select", "value"), ("encode", "input")),
        binding(("encode", "value"), ("sink", "input"))])
    assert runtime.inspect(root)["body"]["graph"]["actions"] == []
    assert executions(runtime) == 0 and sink.read_bytes() == b"unchanged"
    set_text(runtime, refs["text"], value)
    assert executions(runtime) == 0 and sink.read_bytes() == b"unchanged"
    return refs, declarations, codes


def forbid_evaluation(monkeypatch, runtime):
    def unexpected(code):
        pytest.fail("Receipt replay must not evaluate a leaf")
    monkeypatch.setattr(runtime, "_leaf", unexpected)


def test_installed_editable_composition_retains_complete_document_and_reopens(tmp_path, monkeypatch):
    workspace, sink = tmp_path / "workspace", tmp_path / "sink.bin"
    sink.write_bytes(b"unchanged")
    with open_workspace(workspace) as runtime:
        refs, declarations, codes = composition(runtime, sink, ORIGINAL)
        before = database_rows(runtime)
        for _ in range(3):
            assert runtime.evaluate({"node": refs["toml"], "port": "value"})["value"] == tagged("json", DOCUMENT)
            assert runtime.evaluate({"node": refs["encode"], "port": "value"})["value"] == tagged("text", '"Ada"')
        assert database_rows(runtime) == before and executions(runtime) == 0
        original_request = request(runtime, refs["toml"], "retain-original")
        receipt = runtime.invoke(original_request)
        assert receipt["disposition"] == "accepted" and receipt["error"] is None
        evidence = runtime.inspect(receipt["refs"]["execution"])["body"]
        assert evidence["status"] == "succeeded" and evidence["error"] is None
        sources = [{"kind": "state", "ref": refs["text"],
                    "revision": runtime.inspect(refs["text"])["body"]["state_revision"]},
                   {"kind": "definition", **declarations["text"]},
                   retained_text_source(runtime, evidence["inputs"]["input"], ORIGINAL)]
        assert evidence["inputs"] == {"input": {"value": tagged("text", ORIGINAL), "sources": sources}}
        assert evidence["definition"] == declarations["toml"]
        closure = runtime.inspect(evidence["closure"])["body"]["nodes"]
        assert closure[refs["toml"]["object"]]["definition"]["implementation"]["code"] == {
            **codes["toml_nodes"], "entrypoint": "execute_decode"}
        with closing(sqlite3.connect(runtime.workspace.database)) as db:
            retained = db.execute("SELECT source FROM code WHERE sha256=? AND artifact=?",
                (codes["toml_nodes"]["sha256"], codes["toml_nodes"]["artifact_sha256"])).fetchone()[0]
        assert retained == Path(codec.__file__).read_bytes()
        original = saved(runtime, receipt)
        assert original == {"value": tagged("json", DOCUMENT), "sources": sources + [
            {"kind": "definition", **declarations["toml"]}]}
        set_text(runtime, refs["text"], ORIGINAL.replace('"Ada"', '"Lin"'))
        before = database_rows(runtime)
        assert runtime.evaluate({"node": refs["encode"], "port": "value"})["value"] == tagged("text", '"Lin"')
        assert database_rows(runtime) == before and saved(runtime, receipt) == original
        forbid_evaluation(monkeypatch, runtime)
        assert runtime.invoke(original_request) == receipt and database_rows(runtime) == before
        assert executions(runtime) == 1 and sink.read_bytes() == b"unchanged"
    with open_workspace(workspace) as runtime:
        forbid_evaluation(monkeypatch, runtime)
        before = database_rows(runtime)
        assert saved(runtime, receipt) == original
        assert runtime.inspect(receipt["refs"]["execution"])["body"] == evidence
        assert runtime.invoke(original_request) == receipt and database_rows(runtime) == before
        assert executions(runtime) == 1 and sink.read_bytes() == b"unchanged"


def test_failed_later_assignment_corrected_with_fresh_command_preserves_failure(tmp_path, monkeypatch):
    workspace, sink = tmp_path / "workspace", tmp_path / "sink.bin"
    sink.write_bytes(b"unchanged")
    malformed = ORIGINAL + '[later]\nprivate = "private-payload"\nbroken = '
    with open_workspace(workspace) as runtime:
        refs, _, _ = composition(runtime, sink, malformed)
        before = database_rows(runtime)
        assert runtime.evaluate({"node": refs["toml"], "port": "value"})["error"] == {
            "code": "invalid_command", "message": "TOML decoding rejected", "refs": [], "evidence": []}
        assert database_rows(runtime) == before and executions(runtime) == 0
        failed_request = request(runtime, refs["toml"], "retain-failed")
        failed = runtime.invoke(failed_request)
        assert failed["disposition"] == "accepted" and failed["error"] is None
        evidence = runtime.inspect(failed["refs"]["execution"])["body"]
        assert evidence["status"] == "failed" and evidence["outputs"] is None
        assert evidence["inputs"]["input"]["value"] == tagged("text", malformed)
        assert evidence["error"] == {"code": "invalid_command", "message": "TOML decoding rejected", "refs": [], "evidence": []}
        assert saved(runtime, failed)["error"]["code"] == "execution_unsuccessful"
        set_text(runtime, refs["text"], ORIGINAL)
        corrected = submit(runtime, refs["toml"], "corrected-fresh-id")
        assert saved(runtime, corrected)["value"] == tagged("json", DOCUMENT)
    with open_workspace(workspace) as runtime:
        forbid_evaluation(monkeypatch, runtime)
        before = database_rows(runtime)
        assert runtime.inspect(failed["refs"]["execution"])["body"] == evidence
        assert saved(runtime, failed)["error"]["code"] == "execution_unsuccessful"
        assert saved(runtime, corrected)["value"] == tagged("json", DOCUMENT)
        assert runtime.invoke(failed_request) == failed and database_rows(runtime) == before
        assert executions(runtime) == 2 and sink.read_bytes() == b"unchanged"


def test_missing_and_wrong_tag_inputs_are_refused_before_admission(tmp_path):
    with open_workspace(tmp_path / "workspace") as runtime:
        root = page(runtime)
        leaf = put(runtime, codec.toml_definition(captured_code(runtime, root, "plaina.toml_nodes")))
        node = edit(runtime, root, [add("toml", leaf)])["refs"]["toml"]
        for identity, inputs, code in (("missing", {}, "missing_port"),
                                       ("wrong-tag", {"input": tagged("json", ORIGINAL)}, "invalid_command")):
            result = runtime.invoke(request(runtime, node, identity, inputs))
            assert result["disposition"] == "rejected" and result["error"]["code"] == code
            assert result["refs"] == {} and executions(runtime) == 0


def _documented_example():
    from plaina.toml_nodes import decode_toml

    configuration = '# request\n[request]\nname = "Ada"\nretries = 2\nenabled = true\ntags = ["x", "y"]\n'
    assert decode_toml(configuration) == {
        "request": {"name": "Ada", "retries": 2, "enabled": True, "tags": ["x", "y"]}}
    assert decode_toml('# only a comment\n') == {}
    assert decode_toml("path = '${HOME}/~'\n") == {"path": "${HOME}/~"}


def test_documented_example():
    guide = ROOT / "docs/toml-nodes.md"
    block = guide.read_text(encoding="utf-8").split("```python\n", 1)[1]
    example, closing_fence, _ = block.partition("```")
    assert closing_fence
    assert example == dedent(getsource(_documented_example).split("\n", 1)[1])
    _documented_example()
