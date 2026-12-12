"""Independent formatting oracles and retained reports from an installed wheel."""

from contextlib import closing
from copy import deepcopy
import hashlib
import importlib
import importlib.metadata
import json
import math
from pathlib import Path
import sqlite3
from urllib.parse import unquote, urlparse
from urllib.request import url2pathname
import zipfile

import pytest

from plaina.api import ApiError, validate_record
from plaina.definitions import text_definition
import plaina.json_pretty as pretty
import plaina.node_library as library
from plaina.runtime import open_workspace
from plaina.serialization import Limits, decode_json, encode_json
from plaina.sources import FileStore
import plaina.value_adapters as adapters
from test_runtime import add, binding, command, edit, page, put, saved, submit


ROOT = Path(__file__).resolve().parents[1]
LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=16384)
VALUE = {"b": [1, {"x": "\u00e9"}], "a": False}
EXPECTED = '{\n  "b": [\n    1,\n    {\n      "x": "\u00e9"\n    }\n  ],\n  "a": false\n}'
DOCUMENT = '{"a":false,"b":[1,{"x":"\u00e9"}]}'
REPORT = '{\n  "a": false,\n  "b": [\n    1,\n    {\n      "x": "\u00e9"\n    }\n  ]\n}'


@pytest.fixture(scope="session", autouse=True)
def installed_candidate(tmp_path_factory):
    metadata = importlib.metadata.distribution("plaina")
    receipt = json.loads(metadata.read_text("direct_url.json"))
    wheel = Path(url2pathname(unquote(urlparse(receipt["url"]).path)))
    digest = hashlib.sha256(wheel.read_bytes()).hexdigest()
    assert receipt["archive_info"]["hashes"]["sha256"] == digest
    with zipfile.ZipFile(wheel) as archive:
        for name in ("json_pretty", "serialization", "runtime", "definitions", "text",
                     "api", "node_library", "sources", "value_adapters"):
            module = importlib.import_module("plaina." + name)
            installed = Path(module.__file__).resolve()
            assert not installed.is_relative_to(ROOT / "src"), "Use an independently installed wheel"
            assert installed.read_bytes() == (ROOT / "src/plaina" / (name + ".py")).read_bytes()
            assert installed.read_bytes() == archive.read("plaina/" + name + ".py")
    with open_workspace(tmp_path_factory.mktemp("identity") / "workspace") as runtime:
        assert runtime.describe()["artifact_sha256"] == digest


def tagged(value, kind="json"):
    return {"kind": kind, "value": value}


def observations(value=VALUE, indent=2):
    return {"input": {"value": tagged(value), "sources": []},
            "indent": {"value": tagged(indent), "sources": []}}


def refuses(function, code):
    with pytest.raises(ApiError) as caught:
        function()
    assert caught.value.error == {"code": code, "message": "JSON pretty rejected: " + code,
                                  "refs": [], "evidence": []}


def test_complete_literal_format_and_detached_observation_inputs():
    inputs = observations()
    original = deepcopy(inputs)
    assert pretty.pretty_json(VALUE, 2) == EXPECTED
    assert pretty.execute_pretty(None, inputs) == {"value": tagged(EXPECTED, "text")}
    assert inputs == original
    decoded = decode_json(EXPECTED, limits=LIMITS)
    assert list(decoded) == ["b", "a"]
    assert decoded == VALUE and type(decoded["a"]) is bool
    assert type(decoded["b"][0]) is int


@pytest.mark.parametrize("value,indent,expected", [
    (None, 1, "null"), ({}, 8, "{}"), ([], 1, "[]"),
    ([True, False, None], 1, "[\n true,\n false,\n null\n]"),
    ({"z": [0]}, 8, '{\n        "z": [\n                0\n        ]\n}'),
    ("\u00e9/e\u0301/\U0001f9ed/\u2028/\ufeff", 2, '"\u00e9/e\u0301/\U0001f9ed/\u2028/\ufeff"'),
    ({"$ref": "literal", "": ["/", '"\\\n\r\t\b\f\x00']}, 2,
     '{\n  "$ref": "literal",\n  "": [\n    "/",\n    "\\\"\\\\\\n\\r\\t\\b\\f\\u0000"\n  ]\n}'),
])
def test_scalars_empty_containers_indent_and_required_escapes(value, indent, expected):
    result = pretty.pretty_json(value, indent)
    assert result == expected and not result.endswith("\n")
    assert decode_json(result, limits=LIMITS) == value


def test_exact_integers_floats_booleans_and_zero_signs():
    value = [9007199254740993, 1, 1.0, -0.0, 0.0, 0, False, 1e308]
    expected = "[\n  9007199254740993,\n  1,\n  1.0,\n  -0.0,\n  0.0,\n  0,\n  false,\n  1e+308\n]"
    result = pretty.pretty_json(value, 2)
    assert result == expected
    decoded = decode_json(result, limits=LIMITS)
    assert decoded == value
    assert [type(item) for item in decoded] == [int, int, float, float, float, int, bool, float]
    assert math.copysign(1, decoded[3]) == -1
    assert math.copysign(1, decoded[4]) == 1
    huge = pretty.pretty_json(10**400, 2)
    assert huge == "1" + "0" * 400
    assert decode_json(huge, limits=LIMITS) == 10**400


def test_shared_values_are_formatted_twice_without_mutation_or_reference_resolution():
    shared = {"$ref": "private-payload"}
    value = [shared, shared]
    assert pretty.pretty_json(value, 1) == (
        '[\n {\n  "$ref": "private-payload"\n },\n {\n  "$ref": "private-payload"\n }\n]')
    assert value[0] is value[1] and shared == {"$ref": "private-payload"}


def test_indent_is_required_builtin_integer_in_range():
    class Integer(int):
        pass

    for indent in (True, False, 0, 9, -1, 2.0, "2", None, Integer(2)):
        refuses(lambda: pretty.pretty_json(None, indent), "invalid_command")
        refuses(lambda: pretty.execute_pretty(None, observations(None, indent)), "invalid_command")


def test_whole_request_rejects_invalid_later_values_keys_and_subclasses():
    class Record(dict):
        pass

    class Array(list):
        pass

    class Text(str):
        pass

    class Number(float):
        pass

    class Integer(int):
        pass

    cyclic = []
    cyclic.append(cyclic)
    for value in (b"private-payload", (1,), Record(), Array(), Text("private-payload"), Number(1), Integer(1),
                  float("nan"), float("inf"), float("-inf"), {1: "private-payload"},
                  {Text("private-payload"): 1}, cyclic):
        later = {"first": None, "later": value}
        refuses(lambda: pretty.pretty_json(later, 2), "invalid_command")
        refuses(lambda: pretty.execute_pretty(None, observations(later)), "invalid_command")
    for value in ("private-payload\ud800", {"private-payload\udfff": None}):
        refuses(lambda: pretty.pretty_json(value, 2), "invalid_utf8")
        refuses(lambda: pretty.execute_pretty(None, observations(value)), "invalid_utf8")


def test_leaf_checks_unused_fields_and_provenance_before_formatting():
    for later, code in ((b"private-payload", "invalid_command"),
                        ("private-payload\ud800", "invalid_utf8"),
                        ("x" * 65536, "size_limit")):
        inputs = observations()
        inputs["later"] = later
        refuses(lambda: pretty.execute_pretty(None, inputs), code)
    inputs = observations()
    inputs["input"]["sources"].append(inputs)
    refuses(lambda: pretty.execute_pretty(None, inputs), "invalid_command")
    for inputs in (None, [], {}, {"input": observations()["input"]},
                   {**observations(), "later": None}):
        refuses(lambda: pretty.execute_pretty(None, inputs), "invalid_command")
    for field in ("input", "indent"):
        for observation in ({"value": tagged(1)}, {"value": tagged(1), "sources": {}},
                            {"value": tagged("private-payload", "text"), "sources": []},
                            {"value": {**tagged(1), "extra": True}, "sources": []},
                            {"value": tagged(1), "sources": [{"kind": "capture"}]}):
            inputs = observations()
            inputs[field] = observation
            with pytest.raises(ApiError) as caught:
                pretty.execute_pretty(None, inputs)
            assert caught.value.error["code"] == "invalid_command"
            assert "private-payload" not in json.dumps(caught.value.error)


def test_inclusive_tagged_text_bytes_and_combined_input_budget():
    # Report quotes are themselves escaped inside the complete Text value.
    assert len(b'{"kind":"text","value":"\\\"\\\""}') == 30
    result = pretty.pretty_json("x" * 65506, 2)
    assert result == '"' + "x" * 65506 + '"'
    assert len(encode_json(tagged(result, "text"), limits=LIMITS)) == 65536
    refuses(lambda: pretty.pretty_json("x" * 65507, 2), "size_limit")
    # Both multibyte Unicode and twice-escaped JSON controls count as bytes.
    assert pretty.pretty_json("\U0001f9ed" * 16376 + "aa", 2) == '"' + "\U0001f9ed" * 16376 + 'aa"'
    refuses(lambda: pretty.pretty_json("\U0001f9ed" * 16376 + "aaa", 2), "size_limit")
    assert pretty.pretty_json("\x00" * 9358, 2) == '"' + "\\u0000" * 9358 + '"'
    refuses(lambda: pretty.pretty_json("\x00" * 9359, 2), "size_limit")
    # Unknown later fields are admitted at the exact request limit, then rejected
    # for shape. One more byte fails admission, even though never consumed.
    overhead = len(b'{"unused":""}')
    for length, code in ((65536 - overhead, "invalid_command"),
                         (65537 - overhead, "size_limit")):
        refuses(lambda: pretty.execute_pretty(None, {"unused": "x" * length}), code)
    overhead = len(b'{"input":null,"indent":""}')
    for length, code in ((65536 - overhead, "invalid_command"),
                         (65537 - overhead, "size_limit")):
        indent = "x" * length
        refuses(lambda: pretty.pretty_json(None, indent), code)


def test_inclusive_depth_and_value_admission_cover_the_entire_request():
    nested = None
    for _ in range(15):
        nested = [nested]
    assert decode_json(pretty.pretty_json(nested, 1), limits=LIMITS) == nested
    refuses(lambda: pretty.pretty_json([nested], 1), "size_limit")
    for depth, code in ((15, "invalid_command"), (16, "size_limit")):
        nested = None
        for _ in range(depth):
            nested = [nested]
        refuses(lambda: pretty.execute_pretty(None, {"unused": nested}), code)
    for count, code in ((16381, "invalid_command"), (16382, "size_limit")):
        refuses(lambda: pretty.execute_pretty(None, {"unused": [0] * count}), code)


def test_indentation_expansion_stops_chunk_consumption_before_full_report(monkeypatch):
    value = [0] * 8000
    encode_json({"input": value, "indent": 8}, limits=LIMITS)
    original = json.JSONEncoder.iterencode
    consumed = 0

    def observed(encoder, *args, **kwargs):
        nonlocal consumed
        for chunk in original(encoder, *args, **kwargs):
            if encoder.indent == 8:
                consumed += len(chunk.encode("utf-8"))
            yield chunk

    monkeypatch.setattr(json.JSONEncoder, "iterencode", observed)
    refuses(lambda: pretty.pretty_json(value, 8), "size_limit")
    assert 0 < consumed < 88002  # Independent full report: 8000 nine-character rows + separators.


def test_factory_matches_existing_generic_json_and_exact_text_schemas():
    code = {"source": {"workspace": "absent", "object": "absent"},
            "sha256": "a" * 64, "artifact_sha256": "b" * 64, "entrypoint": "unused"}
    original = deepcopy(code)
    body = pretty.pretty_definition(code)
    validate_record("Definition", body)
    decode = library.node_definition(code, "decode_json")
    assert body["ports"] == [
        {**decode["ports"][-1], "id": "input", "direction": "in"},
        {**decode["ports"][-1], "id": "indent", "direction": "in"},
        decode["ports"][1], {**decode["ports"][0], "id": "value", "direction": "out"}]
    assert body["defaults"] == {}
    assert body["state"] == {"schema": {"type": "object", "additionalProperties": False}, "initial": {}}
    assert body["execution"] == {"behavior": "pure", "effects": []}
    assert body["implementation"] == {"kind": "python", "code": {**code, "entrypoint": "execute_pretty"}}
    body["ports"][0]["type"]["properties"]["kind"]["const"] = "changed"
    assert body["ports"][1]["type"] == decode["ports"][-1]["type"]
    body["implementation"]["code"]["source"]["object"] = "changed"
    assert code == original


def publish(runtime, module, factory):
    assert isinstance(runtime.sources, FileStore)
    data = Path(module.__file__).read_bytes()
    capture = runtime.sources.retain(data)
    assert runtime.read({"kind": "capture", "capture": capture})["value"] == tagged(data.decode("utf-8"), "text")
    code = {"source": capture, "sha256": hashlib.sha256(data).hexdigest(),
            "artifact_sha256": runtime.describe()["artifact_sha256"], "entrypoint": "unused"}
    body = factory(code)
    return put(runtime, body), body["implementation"]["code"]


def graph(runtime, document=DOCUMENT, indent=2):
    definitions, codes = {}, {}
    text = importlib.import_module("plaina.text")
    factories = {"text": (text, text_definition), "pretty": (pretty, pretty.pretty_definition),
                 "decode": (library, lambda code: library.node_definition(code, "decode_json")),
                 "bridge": (adapters, lambda code: adapters.adapter_definition(code, "text_to_json")),
                 "object": (library, lambda code: library.node_definition(code, "object")),
                 "map": (adapters, lambda code: adapters.adapter_definition(code, "json_to_string_map")),
                 "template": (text, lambda code: text_definition(code, "template"))}
    for name, (module, factory) in factories.items():
        definitions[name], codes[name] = publish(runtime, module, factory)
    root = page(runtime)
    refs = edit(runtime, root, [
        add("text", definitions["text"], initial={"text": document}),
        add("decode", definitions["decode"]),
        add("pretty", definitions["pretty"], {"indent": tagged(indent)}),
        add("bridge", definitions["bridge"]),
        add("object", definitions["object"], {"key": tagged("body", "text")}),
        add("map", definitions["map"]),
        add("template", definitions["template"], {"pattern": tagged("Report:\n${body}", "text")}),
        binding(("text", "value"), ("decode", "input")),
        binding(("decode", "value"), ("pretty", "input")),
        # The ordinary object leaf expects JSON; a tag-only bridge preserves
        # literal report text, including dollar signs, as Template substitution data.
        binding(("pretty", "value"), ("bridge", "input")),
        binding(("bridge", "value"), ("object", "input")),
        binding(("object", "value"), ("map", "input")),
        binding(("map", "value"), ("template", "values")),
    ])["refs"]
    return root, refs, definitions, codes


def execution_rows(runtime):
    with closing(sqlite3.connect(runtime.workspace.database)) as db:
        return {table: db.execute(query).fetchall() for table, query in {
            "executions": "SELECT * FROM executions ORDER BY id",
            "objects": "SELECT * FROM objects WHERE kind='execution' ORDER BY id",
            "revisions": "SELECT * FROM revisions WHERE object_id IN (SELECT id FROM executions) "
                         "ORDER BY object_id, kind, revision"}.items()}


def test_installed_report_graph_retains_consumed_revisions_after_edit_reopen_and_replay(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    with open_workspace(workspace) as runtime:
        root, refs, definitions, codes = graph(runtime)
        assert not execution_rows(runtime)["executions"]
        baseline = execution_rows(runtime)
        assert runtime.evaluate({"node": refs["pretty"], "port": "value"})["value"] == tagged(REPORT, "text")
        assert runtime.evaluate({"node": refs["template"], "port": "value"})["value"] == tagged("Report:\n" + REPORT, "text")
        assert execution_rows(runtime) == baseline
        receipt = submit(runtime, refs["template"], "original")
        original = runtime.inspect(receipt["refs"]["execution"])["body"]
        output = saved(runtime, receipt)
        assert original["status"] == "succeeded" and original["definition"] == definitions["template"]
        assert original["outputs"]["value"] == output
        assert output["value"] == tagged("Report:\n" + REPORT, "text")
        assert decode_json(output["value"]["value"].removeprefix("Report:\n"), limits=LIMITS) == VALUE
        state_revision = runtime.inspect(refs["text"])["body"]["state_revision"]
        sources = [{"kind": "state", "ref": refs["text"], "revision": state_revision}] + [
            {"kind": "definition", **definitions[name]}
            for name in ("text", "decode", "pretty", "bridge", "object", "map")]
        assert original["inputs"]["values"] == {"value": tagged({"body": REPORT}), "sources": sources}
        assert original["inputs"]["pattern"]["value"] == tagged("Report:\n${body}", "text")
        pattern_source, = original["inputs"]["pattern"]["sources"]
        pattern_hash = hashlib.sha256(b"Report:\n${body}").hexdigest()
        assert pattern_source == {"kind": "capture", "ref": pattern_source["ref"],
                                  "revision": pattern_hash, "sha256": pattern_hash, "encoding": "utf-8"}
        assert runtime.read({"kind": "capture", "capture": pattern_source["ref"]})["value"] == tagged("Report:\n${body}", "text")
        assert output["sources"] == [pattern_source] + sources + [{"kind": "definition", **definitions["template"]}]
        # A deliberate Pretty occurrence independently records both resolved operands.
        pretty_receipt = submit(runtime, refs["pretty"], "pretty-original")
        pretty_original = runtime.inspect(pretty_receipt["refs"]["execution"])["body"]
        assert pretty_original["inputs"]["input"] == {"value": tagged(VALUE), "sources": sources[:3]}
        assert pretty_original["inputs"]["indent"] == {"value": tagged(2), "sources": []}
        assert saved(runtime, pretty_receipt)["value"] == tagged(REPORT, "text")
        baseline = execution_rows(runtime)
        command(runtime, "state.compare_set", {"instance": refs["text"], "expected_revision": state_revision,
            "value": {"text": '{"literal":"${next}","n":9007199254740993,"zero":-0.0}'}})
        new_report = '{\n  "literal": "${next}",\n  "n": 9007199254740993,\n  "zero": -0.0\n}'
        assert runtime.evaluate({"node": refs["template"], "port": "value"})["value"] == tagged("Report:\n" + new_report, "text")
        assert execution_rows(runtime) == baseline
        fresh = submit(runtime, refs["template"], "fresh")
        new_output = saved(runtime, fresh)
        assert new_output["value"] == tagged("Report:\n" + new_report, "text")
        decoded = decode_json(new_report, limits=LIMITS)
        assert type(decoded["n"]) is int and decoded["n"] == 9007199254740993
        assert type(decoded["zero"]) is float and math.copysign(1, decoded["zero"]) == -1
        assert sources[0] not in new_output["sources"]
        assert runtime.inspect(receipt["refs"]["execution"])["body"] == original
        assert len(execution_rows(runtime)["executions"]) == 3
        baseline = execution_rows(runtime)
    with open_workspace(workspace) as runtime:
        def unexpected(*args, **kwargs):
            pytest.fail("A historical read or exact replay evaluated a leaf")

        monkeypatch.setattr(runtime, "_leaf", unexpected)
        assert saved(runtime, receipt) == output
        assert saved(runtime, fresh) == new_output
        assert saved(runtime, pretty_receipt)["value"] == tagged(REPORT, "text")
        assert runtime.inspect(receipt["refs"]["execution"])["body"] == original
        assert runtime.inspect(pretty_receipt["refs"]["execution"])["body"] == pretty_original
        assert submit(runtime, refs["template"], "original") == receipt
        assert submit(runtime, refs["template"], "fresh") == fresh
        assert submit(runtime, refs["pretty"], "pretty-original") == pretty_receipt
        assert execution_rows(runtime) == baseline
        for name, code in codes.items():
            source = runtime.read({"kind": "capture", "capture": code["source"]})["value"]["value"].encode("utf-8")
            assert hashlib.sha256(source).hexdigest() == code["sha256"]
            assert code["artifact_sha256"] == runtime.describe()["artifact_sha256"]
            body = runtime.inspect(definitions[name]["ref"])["body"]
            assert body["implementation"]["code"] == code


def test_output_expansion_retains_failed_null_occurrence_and_fresh_correction(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    with open_workspace(workspace) as runtime:
        # This fits complete observation admission (including provenance) but
        # indentation exceeds the complete tagged Text output budget.
        document = "[" + ",".join(["0"] * 8000) + "]"
        root, refs, _, _ = graph(runtime, document, 8)
        encode_json(observations([0] * 8000, 8), limits=LIMITS)
        assert runtime.evaluate({"node": refs["pretty"], "port": "value"})["error"]["code"] == "size_limit"
        assert not execution_rows(runtime)["executions"]
        receipt = submit(runtime, refs["pretty"], "too-large")
        failed = runtime.inspect(receipt["refs"]["execution"])["body"]
        assert receipt["disposition"] == "accepted"
        assert failed["status"] == "failed" and failed["outputs"] is None
        assert failed["error"] == {"code": "size_limit", "message": "JSON pretty rejected: size_limit",
                                   "refs": [], "evidence": []}
        assert failed["inputs"]["input"]["value"] == tagged([0] * 8000)
        assert failed["inputs"]["indent"]["value"] == tagged(8)
        assert saved(runtime, receipt)["error"]["code"] == "execution_unsuccessful"
        command(runtime, "state.compare_set", {"instance": refs["text"],
            "expected_revision": runtime.inspect(refs["text"])["body"]["state_revision"],
            "value": {"text": DOCUMENT}})
        edit(runtime, root, [{"kind": "settings", "child": "pretty", "settings": {"indent": tagged(2)}}])
        baseline = execution_rows(runtime)
        assert runtime.evaluate({"node": refs["pretty"], "port": "value"})["value"] == tagged(REPORT, "text")
        assert execution_rows(runtime) == baseline
        assert submit(runtime, refs["pretty"], "too-large") == receipt
        fresh = submit(runtime, refs["pretty"], "corrected")
        assert runtime.inspect(fresh["refs"]["execution"])["body"]["status"] == "succeeded"
        assert saved(runtime, fresh)["value"] == tagged(REPORT, "text")
        assert runtime.inspect(receipt["refs"]["execution"])["body"] == failed
        assert len(execution_rows(runtime)["executions"]) == 2
        baseline = execution_rows(runtime)
    with open_workspace(workspace) as runtime:
        monkeypatch.setattr(runtime, "_leaf", lambda *args: pytest.fail("Replay evaluated a leaf"))
        assert submit(runtime, refs["pretty"], "too-large") == receipt
        assert submit(runtime, refs["pretty"], "corrected") == fresh
        assert saved(runtime, receipt)["error"]["code"] == "execution_unsuccessful"
        assert saved(runtime, fresh)["value"] == tagged(REPORT, "text")
        assert runtime.inspect(receipt["refs"]["execution"])["body"] == failed
        assert execution_rows(runtime) == baseline


def test_documented_workflow(tmp_path):
    guide = ROOT / "docs/json-pretty.md"
    example = guide.read_text(encoding="utf-8").split("```python\n", 1)[1].split("```", 1)[0]
    namespace = {}
    exec(compile(example, str(guide), "exec"), namespace)
    namespace["prepare_report"](tmp_path / "documented-workspace")
