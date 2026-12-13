"""Literal INI oracles and real installed-source workspace retention."""

from copy import deepcopy
import importlib
import importlib.metadata
import inspect
import json
from pathlib import Path
from textwrap import dedent

import pytest

from plaina.api import ApiError, MAX_BYTES, MAX_DEPTH
from plaina.definitions import text_definition
import plaina.ini_nodes as ini
import plaina.node_library as library
from plaina.runtime import open_workspace
from plaina.sources import FileStore
from test_base64_nodes import (
    add, captured_code, change_state, command, compact, connect, count_evaluations,
    definition_source, edit, evaluate, occurrence_rows, output_request, put, rows,
    sink, submission, tagged,
)
from test_csv_nodes import retained_text_source


LITERAL = "[DEFAULT]\nMode=base\n[build]\nMode=fast\nPath=%(HOME)s\n[other]\nx=01\n"
EXPECTED = {"defaults": {"Mode": "base"}, "sections": [
    {"name": "build", "values": {"Mode": "fast", "Path": "%(HOME)s"}},
    {"name": "other", "values": {"Mode": "base", "x": "01"}}]}


def leaf_input(text, sources=None):
    return {"input": {"value": tagged("text", text), "sources": [] if sources is None else sources}}


def rejects(operation, value, code="invalid_command"):
    with pytest.raises(ApiError) as caught:
        operation(value)
    assert caught.value.error == {"code": code, "message": "INI decoding rejected",
                                  "refs": [], "evidence": []}


def run_leaf(request):
    return ini.execute_decode(None, request)


def test_literal_defaults_overrides_case_and_declaration_order(monkeypatch):
    monkeypatch.setenv("HOME", "must-not-expand")
    assert ini.decode_ini(LITERAL) == EXPECTED
    assert ini.decode_ini("") == {"defaults": {}, "sections": []}
    assert ini.decode_ini("# comment\n ; comment\n") == {"defaults": {}, "sections": []}
    parsed = ini.decode_ini("[z]\nKey=01\nkey=02\n[a]\n[DEFAULT]\nMode=base\n")
    assert parsed == {"defaults": {"Mode": "base"}, "sections": [
        {"name": "z", "values": {"Mode": "base", "Key": "01", "key": "02"}},
        {"name": "a", "values": {"Mode": "base"}}]}
    assert list(parsed["sections"][0]["values"]) == ["Mode", "Key", "key"]
    assert ini.decode_ini("[DEFAULT]\nx=1\n[default]\nx=2\n")["sections"] == [
        {"name": "default", "values": {"x": "2"}}]


def test_whitespace_multiline_comments_and_literal_percent_dollar_unicode():
    supplied = ("[DEFAULT]\n Inherited :  base  \n[build]\r\n"
                " Mode = fast  \r\n Message = first \r\n   second\r\n"
                "   # ignored whole line\r\n\r\n   third  \r\n"
                " Literal = %(HOME)s ${HOME} $HOME 100% # inline ; literal\n"
                " Empty=\n Unicode=e\u0301\U0001f680\x00\n")
    assert ini.decode_ini(supplied) == {"defaults": {"Inherited": "base"}, "sections": [
        {"name": "build", "values": {
            "Inherited": "base", "Mode": "fast", "Message": "first\nsecond\n\nthird",
            "Literal": "%(HOME)s ${HOME} $HOME 100% # inline ; literal",
            "Empty": "", "Unicode": "e\u0301\U0001f680\x00"}}]}


def test_duplicate_later_options_sections_and_malformed_suffix_refuse_whole_document():
    for suffix in ["[build]\ny=2\n", "[later]\nx=1\nx=private-payload\n",
                   "[later]\nvalueless\n", "[later\n", "=private-payload\n"]:
        rejects(ini.decode_ini, "[build]\nx=ok\n" + suffix)
    rejects(ini.decode_ini, "[DEFAULT]\nx=1\nx=private-payload\n")
    rejects(ini.decode_ini, "[DEFAULT]\nx=1\n[DEFAULT]\ny=private-payload\n")
    rejects(ini.decode_ini, "key=private-payload\n[build]\nx=ok")
    assert ini.decode_ini("[__ini_no_defaults__]\nx=1\n")["sections"] == [
        {"name": "__ini_no_defaults__", "values": {"x": "1"}}]


def test_long_comment_cannot_reserve_a_section_name():
    comment = "# __ini_no_defaults__".ljust(65000, "_")
    supplied = comment + "\n[DEFAULT]\nMode=base\n[__ini_no_defaults__]\n"
    assert ini.decode_ini(supplied) == {"defaults": {"Mode": "base"}, "sections": [
        {"name": "__ini_no_defaults__", "values": {"Mode": "base"}}]}
    rejects(ini.decode_ini, supplied + "[DEFAULT]\nx=1\n")


class StringSubclass(str):
    pass


class DictSubclass(dict):
    pass


class ListSubclass(list):
    pass


class IntSubclass(int):
    pass


def test_strict_text_types_and_complete_malformed_unicode():
    for value in [None, True, 1, 1.5, b"[a]", [], {}, StringSubclass("[a]")]:
        rejects(ini.decode_ini, value)
    for value in ["\ud800", "[a]\nx=private-payload\udfff", "#" * 65536 + "\ud800"]:
        rejects(ini.decode_ini, value, "invalid_utf8")
        rejects(run_leaf, leaf_input(value), "invalid_utf8")


@pytest.mark.parametrize("path, field", [
    ((), "input"), (("input",), "value"), (("input", "value"), "kind"),
])
def test_envelope_keys_are_validated_before_lookup(path, field):
    class RaisingKey(str):
        __hash__ = str.__hash__

        def __eq__(self, other):
            raise ValueError("private-payload")

    request = leaf_input(LITERAL)
    envelope = request
    for name in path:
        envelope = envelope[name]
    envelope["\ud800"] = None
    rejects(run_leaf, request, "invalid_utf8")
    del envelope["\ud800"]
    envelope[RaisingKey(field)] = envelope.pop(field)
    rejects(run_leaf, request)


def test_explicit_section_and_effective_option_limits_include_inherited_copies():
    sections = "".join(f"[s{i}]\n" for i in range(256))
    assert len(ini.decode_ini(sections)["sections"]) == 256
    rejects(ini.decode_ini, sections + "[overflow]\n", "size_limit")
    defaults = "[DEFAULT]\n" + "".join(f"k{i}=v\n" for i in range(4))
    exact = ini.decode_ini(defaults + "".join(f"[s{i}]\n" for i in range(255)))
    assert len(exact["defaults"]) == 4 and len(exact["sections"]) == 255
    assert all(section["values"] == {"k0": "v", "k1": "v", "k2": "v", "k3": "v"}
               for section in exact["sections"])
    rejects(ini.decode_ini, defaults + sections, "size_limit")
    # Overrides replace inherited entries rather than adding duplicate copies.
    overridden = ini.decode_ini(defaults + "".join(f"[s{i}]\nk0=local\n" for i in range(255)))
    assert overridden["sections"][-1]["values"]["k0"] == "local"
    options = "".join(f"k{i}=v\n" for i in range(1024))
    assert len(ini.decode_ini("[DEFAULT]\n" + options)["defaults"]) == 1024
    assert len(ini.decode_ini("[only]\n" + options)["sections"][0]["values"]) == 1024
    for header in ["[DEFAULT]\n", "[only]\n"]:
        rejects(ini.decode_ini, header + options + "overflow=v\n", "size_limit")


def expanded_document(output_bytes):
    """Independent expected JSON; inheritance expands a small supplied document."""
    expected = {"defaults": {"x": "v" * 30000}, "sections": [
        {"name": "s", "values": {"x": "v" * 30000, "y": ""}}]}
    padding = output_bytes - len(compact(expected))
    assert padding >= 0
    expected["sections"][0]["values"]["y"] = "y" * padding
    return "[DEFAULT]\nx=" + "v" * 30000 + "\n[s]\ny=" + "y" * padding, expected


def test_complete_helper_request_and_output_byte_boundaries():
    for unit in ["x", "\U0001f680"]:
        overhead = len(compact({"text": "#"}))
        repeats, remainder = divmod(65536 - overhead, len(unit.encode("utf-8")))
        supplied = "#" + unit * repeats + "x" * remainder
        assert len(compact({"text": supplied})) == 65536
        assert ini.decode_ini(supplied) == {"defaults": {}, "sections": []}
        rejects(ini.decode_ini, supplied + "x", "size_limit")
    for extra in [0, 1]:
        supplied, expected = expanded_document(65536 + extra)
        assert len(compact(expected)) == 65536 + extra
        if extra:
            rejects(ini.decode_ini, supplied, "size_limit")
        else:
            assert ini.decode_ini(supplied) == expected
    # Escaped JSON request bytes count even in text discarded as an INI comment.
    rejects(ini.decode_ini, "#" + "\x00" * 11000, "size_limit")
    assert MAX_BYTES == 1048576 and MAX_DEPTH == 64


def test_complete_retained_request_sources_and_output_budgets():
    source = {"kind": "capture", "ref": {"workspace": "w", "object": "o"},
              "revision": "r", "selection": {"start": 0, "end": 1}}
    request = leaf_input("[s]\nx=1", [source])
    source["revision"] += "r" * (65536 - len(compact(request)))
    assert len(compact(request)) == 65536
    assert run_leaf(request)["value"]["value"] == {
        "defaults": {}, "sections": [{"name": "s", "values": {"x": "1"}}]}
    source["revision"] += "r"
    rejects(run_leaf, request, "size_limit")
    wrapper = len(compact({"value": tagged("json", {})})) - len(compact({}))
    for extra in [0, 1]:
        supplied, expected = expanded_document(65536 - wrapper + extra)
        assert len(compact({"value": tagged("json", expected)})) == 65536 + extra
        assert ini.decode_ini(supplied) == expected
        if extra:
            rejects(run_leaf, leaf_input(supplied), "size_limit")
        else:
            assert run_leaf(leaf_input(supplied)) == {"value": tagged("json", expected)}
    rejects(run_leaf, leaf_input("", [source] * 3000), "size_limit")
    rejects(run_leaf, leaf_input("", [""] * 32768), "size_limit")
    nested = []
    for _ in range(16):
        nested = [nested]
    rejects(run_leaf, leaf_input("", [nested]), "size_limit")


def test_complete_observation_validation_and_detachment():
    source = {"kind": "capture", "ref": {"workspace": "w", "object": "o"},
              "revision": "r", "selection": {"start": 0, "end": 1}}
    for change in [{"revision": False}, {"kind": "private-payload"},
                   {"selection": {"start": True, "end": 1}},
                   {"selection": {"start": 0, "end": IntSubclass(1)}},
                   {"ref": {"workspace": "w", "object": "o", "extra": 0}}]:
        rejects(run_leaf, leaf_input(LITERAL, [source, {**source, **change}]))
    rejects(run_leaf, leaf_input(LITERAL, [{**source, "revision": "\ud800"}]), "invalid_utf8")
    cyclic = []
    cyclic.append(cyclic)
    for request in [None, [], {}, {"input": {}}, {"input": tagged("text", LITERAL)},
                    {**leaf_input(LITERAL), "run": None},
                    {"input": {"value": tagged("json", LITERAL), "sources": []}},
                    leaf_input(LITERAL, [{}]), leaf_input(LITERAL, cyclic),
                    leaf_input(LITERAL, ListSubclass([])), DictSubclass(leaf_input(LITERAL)),
                    {"input": DictSubclass(leaf_input(LITERAL)["input"])},
                    {"input": {"value": DictSubclass(tagged("text", LITERAL)), "sources": []}},
                    leaf_input(LITERAL, [DictSubclass(source)])]:
        rejects(run_leaf, request)
    supplied = leaf_input(LITERAL, [source])
    before = deepcopy(supplied)
    result = run_leaf(supplied)
    assert supplied == before and result == {"value": tagged("json", EXPECTED)}
    result["value"]["value"]["defaults"]["Mode"] = "edited"
    assert result["value"]["value"]["sections"][1]["values"]["Mode"] == "base"
    supplied["input"]["value"]["value"] = ""
    assert run_leaf(before) == {"value": tagged("json", EXPECTED)}


def test_declaration_uses_existing_schemas_is_detached_and_reads_no_source(monkeypatch):
    code = {"source": {"workspace": "not-opened", "object": "not-read"},
            "sha256": "a" * 64, "artifact_sha256": "b" * 64, "entrypoint": "unused"}
    original = deepcopy(code)

    def forbidden(*args, **kwargs):
        pytest.fail("Declaration read source")

    with monkeypatch.context() as guard:
        guard.setattr(Path, "read_bytes", forbidden)
        body = ini.ini_definition(code)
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
    clean = deepcopy(body)
    body["implementation"]["code"]["source"]["object"] = "edit"
    body["ports"][0]["type"]["properties"].clear()
    assert ini.ini_definition(code) == clean and code == original


def test_installed_ini_composition_retains_revisions_failures_correction_and_reopen(tmp_path, monkeypatch):
    workspace, sentinel = tmp_path / "workspace", tmp_path / "effect"
    sentinel.write_bytes(b"unchanged")
    retained = []
    with open_workspace(workspace) as runtime:
        assert isinstance(runtime.sources, FileStore)
        root = command(runtime, "composition.create", {"name": "Supplied INI"})["refs"]["composition"]
        codes = {"ini": captured_code(runtime, root, ini),
                 "text": captured_code(runtime, root, importlib.import_module("plaina.text")),
                 "library": captured_code(runtime, root, library)}
        distribution = importlib.metadata.distribution("plaina")
        origin = json.loads(distribution.read_text("direct_url.json"))
        assert codes["ini"]["artifact_sha256"] == origin["archive_info"]["hashes"]["sha256"]
        # Compare the real installed source capture to the exact installed module.
        assert runtime.read({"kind": "capture", "capture": codes["ini"]["source"]})["value"] == tagged(
            "text", Path(ini.__file__).read_bytes().decode("utf-8"))
        definitions = {"text": put(runtime, text_definition(codes["text"])),
                       "ini": put(runtime, ini.ini_definition(codes["ini"])),
                       "select": put(runtime, library.node_definition(codes["library"], "select")),
                       "encode": put(runtime, library.node_definition(codes["library"], "encode_json")),
                       "sink": sink(runtime, root, codes["ini"], sentinel)}
        assert occurrence_rows(runtime) == [] and sentinel.read_bytes() == b"unchanged"
        nodes = edit(runtime, root, [add(key, definition,
            {"path": tagged("json", ["sections", 0, "values", "Mode"])} if key == "select" else
            {"path": str(sentinel)} if key == "sink" else None,
            {"text": "draft"} if key == "text" else None)
            for key, definition in definitions.items()])
        assert occurrence_rows(runtime) == []
        edit(runtime, root, [connect("text", "ini"), connect("ini", "select"),
                            connect("select", "encode"), connect("encode", "sink")])
        assert occurrence_rows(runtime) == []
        change_state(runtime, nodes["text"], {"text": LITERAL})
        calls = count_evaluations(monkeypatch, runtime)
        before = rows(runtime)
        assert evaluate(runtime, nodes["ini"])["value"] == tagged("json", EXPECTED)
        assert evaluate(runtime, nodes["select"])["value"] == tagged("json", "fast")
        assert evaluate(runtime, nodes["encode"])["value"] == tagged("text", '"fast"')
        assert rows(runtime) == before and occurrence_rows(runtime) == []
        assert sentinel.read_bytes() == b"unchanged"
        for key in ["ini", "select", "encode"]:
            args = submission(runtime, nodes[key])
            receipt = command(runtime, "execution.submit", args, "original-" + key)
            evidence = runtime.inspect(receipt["refs"]["execution"])["body"]
            assert evidence["status"] == "succeeded" and evidence["definition"] == definitions[key]
            output = runtime.read(output_request(receipt))
            expected = EXPECTED if key == "ini" else "fast" if key == "select" else '"fast"'
            assert output["value"] == tagged("text" if key == "encode" else "json", expected)
            retained.append(({"id": "original-" + key, "op": "execution.submit", "args": args},
                             receipt, evidence, output))
            if key == "ini":
                sources = [{"kind": "state", "ref": nodes["text"],
                            "revision": runtime.inspect(nodes["text"])["body"]["state_revision"]},
                           definition_source(definitions["text"]),
                           retained_text_source(runtime, evidence["inputs"]["input"], LITERAL)]
                assert evidence["inputs"] == {"input": {"value": tagged("text", LITERAL), "sources": sources}}
                assert output == {"value": tagged("json", EXPECTED),
                                  "sources": sources + [definition_source(definitions["ini"])]}
                assert runtime.inspect(definitions["ini"]["ref"])["body"]["implementation"]["code"] == {
                    **codes["ini"], "entrypoint": "execute_decode"}
                original_revision = sources[0]["revision"]
        bad = "[build]\nMode=ok\nMode=private-payload\n"
        change_state(runtime, nodes["text"], {"text": bad})
        bad_revision = runtime.inspect(nodes["text"])["body"]["state_revision"]
        before = rows(runtime)
        assert evaluate(runtime, nodes["ini"])["error"]["code"] == "invalid_command"
        assert rows(runtime) == before
        args = submission(runtime, nodes["ini"])
        failed = command(runtime, "execution.submit", args, "bad-document")
        failure = runtime.inspect(failed["refs"]["execution"])["body"]
        assert failure["status"] == "failed" and failure["outputs"] is None
        assert failure["error"] == {"code": "invalid_command", "message": "INI decoding rejected",
                                    "refs": [], "evidence": []}
        assert failure["inputs"]["input"]["value"] == tagged("text", bad)
        assert failure["inputs"]["input"]["sources"] == [
            {"kind": "state", "ref": nodes["text"], "revision": bad_revision},
            definition_source(definitions["text"]),
            retained_text_source(runtime, failure["inputs"]["input"], bad)]
        assert runtime.read(output_request(failed))["error"]["code"] == "execution_unsuccessful"
        failed_request = {"id": "bad-document", "op": "execution.submit", "args": args}
        corrected_text = "[build]\nMode=corrected\n"
        change_state(runtime, nodes["text"], {"text": corrected_text})
        corrected_revision = runtime.inspect(nodes["text"])["body"]["state_revision"]
        before, count = rows(runtime), len(calls)
        assert runtime.invoke(failed_request) == failed
        for request, receipt, evidence, output in retained:
            assert runtime.invoke(request) == receipt
            assert runtime.inspect(receipt["refs"]["execution"])["body"] == evidence
            assert runtime.read(output_request(receipt)) == output
        assert rows(runtime) == before and len(calls) == count
        corrected_args = submission(runtime, nodes["ini"])
        corrected = command(runtime, "execution.submit", corrected_args, "corrected")
        correction = runtime.inspect(corrected["refs"]["execution"])["body"]
        assert correction["status"] == "succeeded"
        assert correction["inputs"]["input"]["sources"][0]["revision"] != original_revision
        assert correction["inputs"]["input"] == {"value": tagged("text", corrected_text), "sources": [
            {"kind": "state", "ref": nodes["text"], "revision": corrected_revision},
            definition_source(definitions["text"]),
            retained_text_source(runtime, correction["inputs"]["input"], corrected_text)]}
        corrected_output = runtime.read(output_request(corrected))
        assert corrected_output["value"] == tagged("json", {"defaults": {}, "sections": [
            {"name": "build", "values": {"Mode": "corrected"}}]})
        assert len(occurrence_rows(runtime)) == 5 and sentinel.read_bytes() == b"unchanged"
    with open_workspace(workspace) as runtime:
        calls = count_evaluations(monkeypatch, runtime)
        before = rows(runtime)
        for request, receipt, evidence, output in retained:
            assert runtime.inspect(receipt["refs"]["execution"])["body"] == evidence
            assert runtime.read(output_request(receipt)) == output
            assert runtime.invoke(request) == receipt
        assert runtime.inspect(failed["refs"]["execution"])["body"] == failure
        assert runtime.invoke(failed_request) == failed
        assert runtime.read(output_request(failed))["error"]["code"] == "execution_unsuccessful"
        assert runtime.read(output_request(corrected)) == corrected_output
        assert runtime.inspect(corrected["refs"]["execution"])["body"] == correction
        assert runtime.invoke({"id": "corrected", "op": "execution.submit", "args": corrected_args}) == corrected
        assert calls == [] and rows(runtime) == before
        assert len(occurrence_rows(runtime)) == 5 and sentinel.read_bytes() == b"unchanged"


def documented_example():
    from plaina.ini_nodes import decode_ini

    supplied = "[DEFAULT]\nMode=base\n[build]\nMode=fast\nPath=%(HOME)s\n[other]\nx=01\n"
    assert decode_ini(supplied) == {
        "defaults": {"Mode": "base"},
        "sections": [
            {"name": "build", "values": {"Mode": "fast", "Path": "%(HOME)s"}},
            {"name": "other", "values": {"Mode": "base", "x": "01"}},
        ],
    }
    assert decode_ini("") == {"defaults": {}, "sections": []}


def test_documented_example():
    guide = Path(__file__).resolve().parents[1] / "docs/ini-nodes.md"
    example, = guide.read_text(encoding="utf-8").split("```python\n")[1:]
    body = inspect.getsource(documented_example).split("\n", 1)[1]
    assert example.split("```", 1)[0] == dedent(body)
    documented_example()
