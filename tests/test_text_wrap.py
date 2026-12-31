"""Literal reflow oracles and installed, retained Runtime workflows."""

from contextlib import closing, contextmanager
from copy import deepcopy
import hashlib
import importlib
from importlib.metadata import distribution
import inspect
import json
import os
from pathlib import Path
import sqlite3
import sys
from textwrap import dedent
from urllib.parse import urlparse
from urllib.request import url2pathname

import pytest

from plaina.api import ApiError
from plaina.definitions import text_definition
from plaina.node_library import node_definition
from plaina.runtime import open_workspace
from plaina.sources import FileStore
from plaina.text_wrap import execute_wrap, wrap_definition, wrap_text
from test_runtime import EMPTY_STATE, JSON, TEXT, add, binding, command, edit, page, put, saved


def tagged(value, kind="text"):
    return {"kind": kind, "value": value}


def observations(text="alpha beta gamma", width=10):
    return {key: {"value": tagged(value, kind), "sources": []}
            for key, value, kind in (("input", text, "text"), ("width", width, "json"))}


def refuse(call, code):
    with pytest.raises(ApiError) as caught:
        call()
    error = caught.value.error
    assert error["code"] == code
    assert error["refs"] == [] and error["evidence"] == []
    assert "private-payload" not in json.dumps(error)


def wire_size(value):
    return len(json.dumps(value, ensure_ascii=False, allow_nan=False,
                           separators=(",", ":")).encode("utf-8"))


@pytest.fixture(scope="module", autouse=True)
def installed_candidate(tmp_path_factory):
    root = Path(__file__).resolve().parents[1]
    installed = distribution("plaina")
    assert installed.read_text("WHEEL") is not None
    wheel_receipt = json.loads(installed.read_text("direct_url.json"))
    wheel = Path(os.environ.get("PLAINA_WRAP_WHEEL") or
                 url2pathname(urlparse(wheel_receipt["url"]).path)).resolve()
    wheel_sha256 = hashlib.sha256(wheel.read_bytes()).hexdigest()
    for name in ("text_wrap", "text", "node_library"):
        module = importlib.import_module("plaina." + name)
        source = Path(module.__file__).resolve()
        assert not source.is_relative_to(root / "src"), "Use the isolated candidate wheel"
        assert source.read_bytes() == (root / "src/plaina" / source.name).read_bytes()
    with open_workspace(tmp_path_factory.mktemp("wrap-artifact") / "workspace") as runtime:
        assert runtime.describe()["artifact_sha256"] == wheel_sha256


@pytest.mark.parametrize("source,width,expected", [
    ("alpha beta gamma", 10, "alpha beta\ngamma"),
    ("abcdef", 2, "ab\ncd\nef"),
    ("alpha\r\nbeta", 10, "alpha beta"),
    ("", 5, ""),
    (" \t\r\n  ", 5, ""),
    (" \u00a0", 10, ""),
    ("\u00a0 ", 10, ""),
    ("\t\u2003\n", 10, ""),
    (" \u3000 ", 10, ""),
    ("\u2002 \u2003", 10, ""),
    ("\r\n\u2028", 10, ""),
    ("alpha\tbeta", 10, "alpha beta"),
    ("alpha   beta", 20, "alpha   beta"),
    ("alpha   beta", 7, "alpha\nbeta"),
    ("abcdef-xyz", 6, "abcdef\n-xyz"),
    ("ab cd-efg", 6, "ab\ncd-efg"),
    ("Hello. world", 30, "Hello. world"),
    ("a\x00b", 1, "a\n\x00\nb"),
    ("e\u0301x", 1, "e\n\u0301\nx"),
    ("\U0001f600\u4e2dx", 2, "\U0001f600\u4e2d\nx"),
    ("x" * 4096 + "y", 4096, "x" * 4096 + "\ny"),
    ("${name} $$", 20, "${name} $$"),
    ("$name", 10, "$name"),
])
def test_explicit_textwrap_vectors(source, width, expected):
    supplied = observations(source, width)
    before = deepcopy(supplied)
    assert wrap_text(source, width) == expected
    assert execute_wrap(None, supplied) == {"value": tagged(expected)}
    assert supplied == before


class StringSubclass(str):
    pass


class IntegerSubclass(int):
    pass


class DictSubclass(dict):
    pass


@pytest.mark.parametrize("source,width,code", [
    (None, 1, "invalid_command"), (b"private-payload", 1, "invalid_command"),
    (StringSubclass("private-payload"), 1, "invalid_command"),
    ("private-payload\ud800", 1, "invalid_utf8"),
    ("private-payload", True, "invalid_command"),
    ("private-payload", 1.0, "invalid_command"),
    ("private-payload", IntegerSubclass(1), "invalid_command"),
    ("private-payload", 0, "invalid_command"),
    ("private-payload", -1, "invalid_command"),
    ("private-payload", 4097, "invalid_command"),
], ids=["none", "bytes", "str-subclass", "surrogate", "boolean-width",
        "float-width", "int-subclass", "zero", "negative", "over-maximum"])
def test_helper_rejects_invalid_operands_and_limits(source, width, code):
    refuse(lambda: wrap_text(source, width), code)


def test_helper_rejects_oversize_raw_input():
    refuse(lambda: wrap_text("x" * 65537, 1), "size_limit")


def test_whitespace_only_input_still_validates_complete_request():
    source = "\t\u2003\n"
    refuse(lambda: wrap_text(source, 1.0), "invalid_command")
    refuse(lambda: execute_wrap(None, observations(source, 0)), "invalid_command")
    refuse(lambda: wrap_text("\u2003" * 22000, 1), "size_limit")
    supplied = observations(source, 10)
    supplied["unused"] = "private-payload\ud800"
    refuse(lambda: execute_wrap(None, supplied), "invalid_utf8")
    supplied["unused"] = " " * 65536
    refuse(lambda: execute_wrap(None, supplied), "size_limit")


def test_complete_request_and_result_limits_cover_unused_values_and_escaping():
    cycle = []
    cycle.append(cycle)
    supplied = observations("ok", 1)
    supplied["width"]["sources"] = [cycle]
    refuse(lambda: execute_wrap(None, supplied), "invalid_command")

    supplied = observations("ok", 1)
    supplied["unused"] = {"later": "x" * 65536}
    refuse(lambda: execute_wrap(None, supplied), "size_limit")

    # Raw output is only 18 KB, but its escaped tagged JSON exceeds 64 KiB.
    nul_text = "\x00" * 9500
    assert len(("\n".join("\x00" for _ in range(9500))).encode("utf-8")) < 65536
    refuse(lambda: wrap_text(nul_text, 1), "size_limit")
    refuse(lambda: execute_wrap(None, observations(nul_text, 1)), "size_limit")


def test_complete_request_and_escaped_output_include_exact_limit_boundary():
    base = {"input": {"kind": "text", "value": ""},
            "width": {"kind": "json", "value": 1}}
    exact_input = " " * (65536 - wire_size(base))
    assert wire_size({**base, "input": {"kind": "text", "value": exact_input}}) == 65536
    assert wrap_text(exact_input, 1) == ""
    refuse(lambda: wrap_text(exact_input + " ", 1), "size_limit")

    output_overhead = wire_size({"value": tagged("")})
    count = (65536 - output_overhead + 2) // 3
    source = "x " * (count - 1) + "x"
    expected = "\n".join(["x"] * count)
    assert wire_size({"value": tagged(expected)}) <= 65536
    assert wire_size({"value": tagged("\n".join(["x"] * (count + 1)))}) > 65536
    assert wire_size({"input": {"kind": "text", "value": source},
                      "width": {"kind": "json", "value": 1}}) < 65536
    assert wrap_text(source, 1) == expected
    refuse(lambda: wrap_text("x " * count + "x", 1), "size_limit")


@pytest.mark.parametrize("bad", [
    object(), ("private-payload",), [float("nan")], {1: "private-payload"},
    DictSubclass({"input": "x"}),
], ids=["object", "tuple", "list-nan", "non-string-key", "dict-subclass"])
def test_unused_later_values_are_detached_before_transform(bad):
    supplied = observations("x", 1)
    supplied["unused"] = bad
    refuse(lambda: execute_wrap(None, supplied), "invalid_command")


def test_nested_and_aggregate_values_obey_public_request_limits():
    deep = None
    for _ in range(16):
        deep = [deep]
    supplied = observations("ok", 1)
    supplied["width"]["unused"] = deep
    refuse(lambda: execute_wrap(None, supplied), "size_limit")

    supplied = observations("ok", 1)
    supplied["width"]["unused"] = [0] * 16384
    refuse(lambda: execute_wrap(None, supplied), "size_limit")


def test_retained_entrypoint_rejects_malformed_observations_and_tags():
    malformed = [
        None,
        {"input": {"value": tagged("x")},
         "width": observations()["width"]},
        {"input": observations()["input"],
         "width": {"value": tagged(1, "json"), "sources": "invalid"}},
    ]
    wrong_text = observations()
    wrong_text["input"]["value"] = tagged("x", "json")
    wrong_width = observations()
    wrong_width["width"]["value"] = tagged("1", "text")
    malformed.extend((wrong_text, wrong_width))
    for index, inputs in enumerate(malformed):
        try:
            execute_wrap(None, inputs)
        except ApiError as error:
            assert error.error["code"] == "invalid_command"
        else:
            pytest.fail(f"Malformed observation case {index} was accepted")

    supplied = observations("alpha beta", 5)
    supplied["unused"] = {"value": tagged("validated but unused")}
    assert execute_wrap(None, supplied) == {"value": tagged("alpha\nbeta")}


def code_record():
    return {"source": {"workspace": "w", "object": "capture"},
            "sha256": "a" * 64, "artifact_sha256": "b" * 64,
            "entrypoint": "unused"}


def test_definition_is_detached_pure_and_uses_generic_tag_schemas():
    code = code_record()
    body = wrap_definition(code)
    assert body["ports"] == [
        {"id": "input", "direction": "in", "mode": "value", "cardinality": "one", "type": TEXT},
        {"id": "width", "direction": "in", "mode": "value", "cardinality": "one", "type": JSON},
        {"id": "run", "direction": "in", "mode": "action", "cardinality": "one", "type": {"type": "null"}},
        {"id": "value", "direction": "out", "mode": "value", "cardinality": "one", "type": TEXT},
    ]
    assert body["defaults"] == {} and body["state"] == EMPTY_STATE
    assert body["execution"] == {"behavior": "pure", "effects": []}
    assert body["implementation"]["code"] == {**code, "entrypoint": "execute_wrap"}
    body["ports"][0]["type"].clear()
    body["implementation"]["code"]["source"].clear()
    assert code == code_record()
    assert wrap_definition(code)["ports"][0]["type"] == TEXT


def snapshot(runtime):
    with closing(sqlite3.connect(runtime.workspace.database)) as database:
        tables = database.execute(
            "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name").fetchall()
        return {name: sorted(database.execute('SELECT * FROM "' + name + '"').fetchall(), key=repr)
                for (name,) in tables}


def occurrences(runtime):
    with closing(sqlite3.connect(runtime.workspace.database)) as database:
        return database.execute("SELECT count(*) FROM objects WHERE kind='execution'").fetchone()[0]


def source_code(runtime, owner, module_name):
    assert isinstance(runtime.sources, FileStore)
    artifact = runtime.describe()["artifact_sha256"]
    assert artifact is not None
    source = Path(importlib.import_module(module_name).__file__).resolve()
    candidate = Path(__file__).resolve().parents[1] / "src" / Path(*module_name.split(".")).with_suffix(".py")
    data = source.read_bytes()
    assert source != candidate.resolve() and data == candidate.read_bytes()
    file = command(runtime, "file.reference", {"owner": owner, "path": str(source)})["refs"]["file"]
    capture = command(runtime, "source.capture", {"file": file})["refs"]["capture"]
    assert runtime.read({"kind": "capture", "capture": capture})["value"] == tagged(data.decode("utf-8"))
    return {"source": capture, "sha256": hashlib.sha256(data).hexdigest(),
            "artifact_sha256": artifact, "entrypoint": "unused"}


def request(runtime, node, identity):
    return {"id": identity, "op": "execution.submit", "args": {
        "target": {"node": node, "port": "run"}, "inputs": {}, "parent": None,
        "expected_definition": runtime.inspect(node)["body"]["definition"]["revision"]}}


def set_text(runtime, node, value):
    command(runtime, "state.compare_set", {"instance": node,
        "expected_revision": runtime.inspect(node)["body"]["state_revision"], "value": {"text": value}})
    return runtime.inspect(node)["body"]["state_revision"]


def assert_retained_inputs(runtime, actual, resolved):
    capture = actual["input"]["sources"][-1]["ref"]
    value = resolved["input"]["value"]
    digest = hashlib.sha256(value["value"].encode("utf-8")).hexdigest()
    source = {"kind": "capture", "ref": capture, "revision": digest,
              "sha256": digest, "encoding": "utf-8"}
    assert runtime.read({"kind": "capture", "capture": capture}) == {
        "value": value, "sources": [source]}
    expected = deepcopy(resolved)
    expected["input"]["sources"].append(source)
    assert actual == expected


@contextmanager
def wrap_calls():
    calls = []
    previous = sys.getprofile()

    def profile(frame, event, arg):
        if event == "call" and frame.f_code.co_name == "execute_wrap":
            calls.append(frame.f_code.co_filename)

    sys.setprofile(profile)
    try:
        yield calls
    finally:
        sys.setprofile(previous)


def test_installed_wrap_to_join_and_template_retains_revisions_after_reopen(tmp_path):
    workspace = tmp_path / "workspace"
    with open_workspace(workspace) as runtime:
        owner = page(runtime)
        codes = {name: source_code(runtime, owner, "plaina." + name)
                 for name in ("text", "text_wrap", "node_library")}
        definitions = {
            "text": put(runtime, text_definition(codes["text"])),
            "decode": put(runtime, node_definition(codes["node_library"], "decode_json")),
            "wrap": put(runtime, wrap_definition(codes["text_wrap"])),
            "join": put(runtime, text_definition(codes["text"], "join")),
            "template": put(runtime, text_definition(codes["text"], "template")),
        }
        sink_path = tmp_path / "effectful-sink.txt"
        sink_source = '''from pathlib import Path
def execute(context, inputs):
    path = context.runtime.inspect(context.instance)["body"]["settings"]["sink"]
    Path(path).write_text(inputs["input"]["value"]["value"], encoding="utf-8")
    return {"value": inputs["input"]["value"]}
'''
        sink_file = command(runtime, "file.create", {"owner": owner, "relative_path": "sink.py",
            "content": sink_source, "encoding": "utf-8", "immutable": True})["refs"]["file"]
        sink_capture = command(runtime, "source.capture", {"file": sink_file})["refs"]["capture"]
        sink_code = {"source": sink_capture,
                     "sha256": hashlib.sha256(sink_source.encode("utf-8")).hexdigest(),
                     "artifact_sha256": runtime.describe()["artifact_sha256"],
                     "entrypoint": "execute"}
        sink_text = {"type": "object", "required": ["kind", "value"],
                     "additionalProperties": False,
                     "properties": {"kind": {"const": "text"}, "value": {"type": "string"}}}
        sink_body = {"ports": [
            {"id": "input", "direction": "in", "mode": "value", "cardinality": "one", "type": sink_text},
            {"id": "run", "direction": "in", "mode": "action", "cardinality": "one", "type": {"type": "null"}},
            {"id": "value", "direction": "out", "mode": "value", "cardinality": "one", "type": sink_text}],
            "defaults": {}, "state": EMPTY_STATE,
            "execution": {"behavior": "explicit", "effects": ["local_commit"]},
            "implementation": {"kind": "python", "code": sink_code}}
        definitions["sink"] = put(runtime, sink_body)
        assert occurrences(runtime) == 0
        refs = edit(runtime, owner, [
            add("report", definitions["text"], initial={"text": "alpha beta gamma"}),
            add("width_text", definitions["text"], initial={"text": "10"}),
            add("decode", definitions["decode"]), add("wrap", definitions["wrap"]),
            add("suffix", definitions["text"], initial={"text": " tail"}),
            add("join", definitions["join"], {"separator": ""}),
            add("template", definitions["template"], {"values": tagged({"x": "$y", "y": "expanded"}, "json")}),
            add("sink", definitions["sink"], {"sink": str(sink_path)}),
            add("downstream", definitions["wrap"]),
        ])["refs"]
        edit(runtime, owner, [
            binding(("report", "value"), ("wrap", "input")),
            binding(("width_text", "value"), ("decode", "input")),
            binding(("decode", "value"), ("wrap", "width")),
            binding(("wrap", "value"), ("join", "parts"), 0),
            binding(("suffix", "value"), ("join", "parts"), 1),
            binding(("join", "value"), ("template", "pattern")),
            binding(("wrap", "value"), ("sink", "input")),
            binding(("sink", "value"), ("downstream", "input")),
            binding(("decode", "value"), ("downstream", "width")),
        ])
        report_revision = set_text(runtime, refs["report"], "alpha beta gamma")
        topology = runtime.inspect(owner)["body"]["definition"]
        original_width = runtime.inspect(refs["width_text"])["body"]["state_revision"]
        original_inputs = {
            "input": runtime.evaluate({"node": refs["report"], "port": "value"}),
            "width": runtime.evaluate({"node": refs["decode"], "port": "value"}),
        }
        before_preview = snapshot(runtime)
        with wrap_calls() as calls:
            for _ in range(2):
                blocked = runtime.evaluate({"node": refs["downstream"], "port": "value"})
                assert blocked["error"]["code"] == "activation_required"
            assert runtime.evaluate({"node": refs["wrap"], "port": "value"})["value"] == tagged("alpha beta\ngamma")
            assert runtime.evaluate({"node": refs["template"], "port": "value"})["value"] == tagged("alpha beta\ngamma tail")
        assert len(calls) == 2 and all(path.startswith("capture:") for path in calls)
        assert occurrences(runtime) == 0 and snapshot(runtime) == before_preview
        assert not sink_path.exists()

        first_request = request(runtime, refs["wrap"], "width-ten")
        with wrap_calls() as calls:
            first = runtime.invoke(first_request)
        assert first["error"] is None and len(calls) == 1
        first_output = saved(runtime, first)
        assert first_output["value"] == tagged("alpha beta\ngamma")
        assert not sink_path.exists(), "A value connection must not activate an effectful sink"
        first_evidence = runtime.inspect(first["refs"]["execution"])["body"]
        assert first_evidence["status"] == "succeeded"
        assert first_evidence["definition"] == definitions["wrap"]
        assert_retained_inputs(runtime, first_evidence["inputs"], original_inputs)
        assert {"kind": "state", "ref": refs["width_text"], "revision": original_width} in original_inputs["width"]["sources"]
        assert first_evidence["inputs"]["input"]["value"] == tagged("alpha beta gamma")
        assert first_evidence["inputs"]["width"]["value"] == tagged(10, "json")
        assert {"kind": "state", "ref": refs["report"], "revision": report_revision} in first_evidence["inputs"]["input"]["sources"]
        assert {"kind": "definition", **definitions["wrap"]} in first_output["sources"]
        closure = runtime.inspect(first_evidence["closure"])["body"]
        root_closure = closure["nodes"][owner["object"]]
        assert root_closure["instance"]["definition"] == topology
        assert root_closure["instance"]["children"]["report"] == refs["report"]
        pinned_bindings = root_closure["definition"]["implementation"]["bindings"]
        assert {"source": {"child": "report", "port": "value"},
                "target": {"child": "wrap", "port": "input"},
                "order": 0, "read": "current"} in pinned_bindings
        assert {"source": {"child": "wrap", "port": "value"},
                "target": {"child": "sink", "port": "input"},
                "order": 0, "read": "current"} in pinned_bindings
        assert closure["nodes"][refs["wrap"]["object"]]["definition"]["implementation"]["code"] == {
            **codes["text_wrap"], "entrypoint": "execute_wrap"}
        assert occurrences(runtime) == 1

        width_revision = set_text(runtime, refs["width_text"], "5")
        assert width_revision != original_width
        edited_inputs = {**original_inputs, "width": runtime.evaluate({"node": refs["decode"], "port": "value"})}
        before_second_preview = snapshot(runtime)
        assert runtime.evaluate({"node": refs["template"], "port": "value"})["value"] == tagged("alpha\nbeta\ngamma tail")
        assert snapshot(runtime) == before_second_preview
        second_request = request(runtime, refs["wrap"], "width-five")
        second = runtime.invoke(second_request)
        second_output = saved(runtime, second)
        assert second_output["value"] == tagged("alpha\nbeta\ngamma")
        second_evidence = runtime.inspect(second["refs"]["execution"])["body"]
        assert_retained_inputs(runtime, second_evidence["inputs"], edited_inputs)
        assert second_evidence["inputs"]["width"]["value"] == tagged(5, "json")
        assert {"kind": "state", "ref": refs["width_text"], "revision": width_revision} in second_evidence["inputs"]["width"]["sources"]
        assert saved(runtime, first) == first_output
        assert occurrences(runtime) == 2

        set_text(runtime, refs["report"], "see $x")
        assert runtime.evaluate({"node": refs["wrap"], "port": "value"})["value"] == tagged("see\n$x")
        assert runtime.evaluate({"node": refs["template"], "port": "value"})["value"] == tagged("see\n$y tail")
        assert occurrences(runtime) == 2

        # A JSON number can pass port admission while semantic validation still
        # rejects zero, negative and floating-point widths as failed occurrences.
        for identity, invalid in (("zero-width", 0), ("negative-width", -1), ("float-width", 1.0)):
            failed_request = request(runtime, refs["wrap"], identity)
            failed_request["args"]["inputs"] = {
                "input": tagged("ok"), "width": tagged(invalid, "json")}
            failed = runtime.invoke(failed_request)
            assert failed["error"] is None and failed["disposition"] == "accepted"
            failure = runtime.inspect(failed["refs"]["execution"])["body"]
            assert failure["status"] == "failed" and failure["outputs"] is None
            assert failure["error"]["code"] == "invalid_command"

        assert not sink_path.exists()

    with open_workspace(workspace) as runtime:
        before_replay = snapshot(runtime)
        with wrap_calls() as calls:
            assert runtime.invoke(first_request) == first
            assert runtime.invoke(second_request) == second
            assert saved(runtime, first) == first_output
            assert saved(runtime, second) == second_output
            assert runtime.inspect(first["refs"]["execution"])["body"] == first_evidence
            assert runtime.inspect(second["refs"]["execution"])["body"] == second_evidence
            assert runtime.inspect(first_evidence["closure"])["body"] == closure
        assert calls == [] and snapshot(runtime) == before_replay
        assert occurrences(runtime) == 5


def test_installed_mixed_whitespace_retains_original_input_after_edit_and_reopen(tmp_path):
    workspace = tmp_path / "workspace"
    supplied = observations("\t\u2003\n", 10)
    with open_workspace(workspace) as runtime:
        owner = page(runtime)
        leaf = put(runtime, wrap_definition(source_code(runtime, owner, "plaina.text_wrap")))
        node = edit(runtime, owner, [add("wrap", leaf)])["refs"]["wrap"]
        original = request(runtime, node, "mixed-whitespace")
        original["args"]["inputs"] = {key: item["value"] for key, item in supplied.items()}
        first = runtime.invoke(original)
        assert first["error"] is None
        first_output = saved(runtime, first)
        assert first_output["value"] == tagged("")
        evidence = runtime.inspect(first["refs"]["execution"])["body"]
        assert evidence["status"] == "succeeded"
        assert evidence["definition"] == leaf
        assert_retained_inputs(runtime, evidence["inputs"], supplied)

        edit(runtime, owner, [{"kind": "settings", "child": "wrap", "settings": {
            "input": tagged("alpha beta gamma"), "width": tagged(5, "json")}}])
        assert saved(runtime, first) == first_output
        fresh = runtime.invoke(request(runtime, node, "nonblank-report"))
        assert fresh["error"] is None
        assert saved(runtime, fresh)["value"] == tagged("alpha\nbeta\ngamma")

    with open_workspace(workspace) as runtime:
        before = snapshot(runtime)
        with wrap_calls() as calls:
            assert runtime.invoke(original) == first
            assert saved(runtime, first) == first_output
            assert runtime.inspect(first["refs"]["execution"])["body"] == evidence
            assert saved(runtime, fresh)["value"] == tagged("alpha\nbeta\ngamma")
        assert calls == [] and snapshot(runtime) == before
        assert occurrences(runtime) == 2


def test_installed_escaped_output_failure_and_fresh_width_correction_survive_reopen(tmp_path):
    workspace = tmp_path / "workspace"
    with open_workspace(workspace) as runtime:
        owner = page(runtime)
        codes = {name: source_code(runtime, owner, "plaina." + name)
                 for name in ("text", "text_wrap", "node_library")}
        definitions = {
            "text": put(runtime, text_definition(codes["text"])),
            "decode": put(runtime, node_definition(codes["node_library"], "decode_json")),
            "wrap": put(runtime, wrap_definition(codes["text_wrap"])),
        }
        refs = edit(runtime, owner, [
            add("report", definitions["text"], initial={"text": "\x00" * 9500}),
            add("width_text", definitions["text"], initial={"text": "1"}),
            add("decode", definitions["decode"]), add("wrap", definitions["wrap"]),
        ])["refs"]
        edit(runtime, owner, [
            binding(("report", "value"), ("wrap", "input")),
            binding(("width_text", "value"), ("decode", "input")),
            binding(("decode", "value"), ("wrap", "width")),
        ])
        failed_request = request(runtime, refs["wrap"], "escaped-overflow")
        with wrap_calls() as calls:
            failed = runtime.invoke(failed_request)
        assert len(calls) == 1 and failed["error"] is None
        failure = runtime.inspect(failed["refs"]["execution"])["body"]
        assert failure["status"] == "failed" and failure["outputs"] is None
        assert failure["error"]["code"] == "size_limit"
        assert failure["inputs"]["width"]["value"] == tagged(1, "json")

        width_revision = set_text(runtime, refs["width_text"], "4")
        corrected_request = request(runtime, refs["wrap"], "escaped-corrected")
        corrected = runtime.invoke(corrected_request)
        corrected_output = saved(runtime, corrected)
        expected = "\x00\x00\x00\x00\n" * 2374 + "\x00\x00\x00\x00"
        assert corrected_output["value"] == tagged(expected)
        assert {"kind": "state", "ref": refs["width_text"], "revision": width_revision} in corrected_output["sources"]
        assert saved(runtime, failed)["error"]["code"] == "execution_unsuccessful"
        assert runtime.invoke(failed_request) == failed
        assert occurrences(runtime) == 2

    with open_workspace(workspace) as runtime:
        before = snapshot(runtime)
        with wrap_calls() as calls:
            assert runtime.invoke(failed_request) == failed
            assert runtime.invoke(corrected_request) == corrected
            assert runtime.inspect(failed["refs"]["execution"])["body"] == failure
            assert saved(runtime, corrected) == corrected_output
        assert calls == [] and snapshot(runtime) == before
        assert occurrences(runtime) == 2


def test_admitted_combined_observation_overflow_retains_failure_after_correction(tmp_path):
    workspace = tmp_path / "workspace"
    with open_workspace(workspace) as runtime:
        owner = page(runtime)
        leaf = put(runtime, wrap_definition(source_code(runtime, owner, "plaina.text_wrap")))
        node = edit(runtime, owner, [add("wrap", leaf)])["refs"]["wrap"]
        supplied = observations("z" + " " * 65139, 10)
        oversized = request(runtime, node, "combined-overflow")
        oversized["args"]["inputs"] = {key: item["value"] for key, item in supplied.items()}
        assert wire_size(oversized["args"]["inputs"]) <= 65536
        failed = runtime.invoke(oversized)
        assert failed["disposition"] == "accepted" and failed["error"] is None
        failure = runtime.inspect(failed["refs"]["execution"])["body"]
        assert_retained_inputs(runtime, failure["inputs"], supplied)
        assert all(wire_size(item) <= 65536 for item in failure["inputs"].values())
        assert wire_size(failure["inputs"]) > 65536
        assert failure["outputs"] is None
        assert failure["status"] == "failed" and failure["error"]["code"] == "size_limit"

        corrected = request(runtime, node, "shorter-report")
        corrected["args"]["inputs"] = {"input": tagged("z"), "width": tagged(10, "json")}
        success = runtime.invoke(corrected)
        assert success["error"] is None and saved(runtime, success)["value"] == tagged("z")

    with open_workspace(workspace) as runtime:
        with wrap_calls() as calls:
            assert runtime.invoke(oversized) == failed
            assert runtime.inspect(failed["refs"]["execution"])["body"] == failure
            assert saved(runtime, success)["value"] == tagged("z")
        assert calls == [] and occurrences(runtime) == 2


def literal_example():
    from plaina.text_wrap import wrap_text

    assert wrap_text("alpha beta gamma", 10) == "alpha beta\ngamma"
    assert wrap_text("abcdef", 2) == "ab\ncd\nef"
    assert wrap_text("alpha\r\nbeta", 10) == "alpha beta"


def composition_example():
    import hashlib
    import importlib
    from pathlib import Path
    from tempfile import TemporaryDirectory
    from uuid import uuid4

    from plaina.definitions import text_definition
    from plaina.node_library import node_definition
    from plaina.runtime import open_workspace
    from plaina.text_wrap import wrap_definition


    def command(runtime, operation, args, identity=None):
        receipt = runtime.invoke({"id": identity or uuid4().hex, "op": operation, "args": args})
        assert receipt["error"] is None, receipt
        return receipt["refs"]


    def publish(runtime, owner, module_name):
        source = Path(importlib.import_module(module_name).__file__).resolve()
        file = command(runtime, "file.reference", {"owner": owner, "path": str(source)})["file"]
        capture = command(runtime, "source.capture", {"file": file})["capture"]
        return {"source": capture, "sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
                "artifact_sha256": runtime.describe()["artifact_sha256"], "entrypoint": "unused"}


    def edit(runtime, owner, changes):
        return command(runtime, "graph.edit", {"composition": owner,
            "expected_revision": runtime.inspect(owner)["body"]["graph_revision"], "edits": changes})


    def put(runtime, body):
        ref = command(runtime, "definition.put", {"body": body})["definition"]
        return {"ref": ref, "revision": runtime.inspect(ref)["revision"]}


    def child(key, definition, settings=None, initial=None):
        item = {"key": key, "definition": definition, "settings": settings or {}}
        if initial is not None:
            item["initial_state"] = initial
        return {"kind": "add", "child": item}


    def connect(source, target, port, order=0):
        return {"kind": "connect", "binding": {
            "source": {"child": source, "port": "value"},
            "target": {"child": target, "port": port}, "order": order, "read": "current"}}


    def output(runtime, receipt):
        return runtime.read({"kind": "execution_output",
            "execution": receipt["execution"], "port": "value"})


    with TemporaryDirectory() as directory:
        workspace = Path(directory) / "workspace"
        with open_workspace(workspace) as runtime:
            owner = command(runtime, "composition.create", {"name": "Wrapped report"})["composition"]
            text_code = publish(runtime, owner, "plaina.text")
            library_code = publish(runtime, owner, "plaina.node_library")
            wrap_code = publish(runtime, owner, "plaina.text_wrap")
            definitions = {
                "text": put(runtime, text_definition(text_code)),
                "decode": put(runtime, node_definition(library_code, "decode_json")),
                "wrap": put(runtime, wrap_definition(wrap_code)),
                "join": put(runtime, text_definition(text_code, "join")),
                "template": put(runtime, text_definition(text_code, "template")),
            }
            refs = edit(runtime, owner, [
                child("report", definitions["text"], initial={"text": "alpha beta gamma"}),
                child("width_text", definitions["text"], initial={"text": "10"}),
                child("decode", definitions["decode"]), child("wrap", definitions["wrap"]),
                child("suffix", definitions["text"], initial={"text": " tail"}),
                child("join", definitions["join"], {"separator": ""}),
                child("template", definitions["template"], {"values": {"kind": "json", "value": {}}}),
            ])
            edit(runtime, owner, [
                connect("report", "wrap", "input"),
                connect("width_text", "decode", "input"),
                connect("decode", "wrap", "width"),
                connect("wrap", "join", "parts"),
                connect("suffix", "join", "parts", 1),
                connect("join", "template", "pattern"),
            ])

            preview = runtime.evaluate({"node": refs["template"], "port": "value"})
            assert preview["value"] == {"kind": "text", "value": "alpha beta\ngamma tail"}

            def run(identity):
                return command(runtime, "execution.submit", {
                    "target": {"node": refs["wrap"], "port": "run"}, "inputs": {}, "parent": None,
                    "expected_definition": runtime.inspect(refs["wrap"])["body"]["definition"]["revision"]},
                    identity)["execution"]

            first = run("first-width")
            first_output = output(runtime, {"execution": first})
            assert first_output["value"] == {"kind": "text", "value": "alpha beta\ngamma"}
            state = runtime.inspect(refs["width_text"])["body"]
            command(runtime, "state.compare_set", {"instance": refs["width_text"],
                "expected_revision": state["state_revision"], "value": {"text": "5"}})
            second = run("second-width")
            assert output(runtime, {"execution": second})["value"] == {
                "kind": "text", "value": "alpha\nbeta\ngamma"}

        with open_workspace(workspace) as runtime:
            assert output(runtime, {"execution": first})["value"] == {
                "kind": "text", "value": "alpha beta\ngamma"}
            assert output(runtime, {"execution": second})["value"] == {
                "kind": "text", "value": "alpha\nbeta\ngamma"}


def test_documented_example_runs_with_the_candidate_wheel():
    document = Path(__file__).resolve().parents[1] / "docs" / "text-wrap.md"
    examples = document.read_text(encoding="utf-8").split("```python\n")[1:]
    assert examples, "The guide must include executable Python examples"
    for block, example in zip(examples, (literal_example, composition_example), strict=True):
        source, fence, _ = block.partition("```")
        assert fence, "Unclosed Python example"
        assert source == dedent(inspect.getsource(example).split("\n", 1)[1])
        example()
