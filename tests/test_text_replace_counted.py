"""First-N literal replacement through installed code, files and real Runtime."""

from contextlib import contextmanager
from copy import deepcopy
import hashlib
import json
import sys
import tracemalloc

import pytest

from plaina.api import ApiError, validate_record
from plaina.definitions import text_definition
from plaina.node_library import node_definition
from plaina.runtime import open_workspace
from plaina.text_range import range_definition
from plaina.text_replace import (
    counted_replacement_definition, execute_replace_counted, replace_counted,
    replace_text, replacement_definition,
)
from test_runtime import add, binding, command, edit, page, port, put, saved
from test_text_replace import (
    assert_input_capture, assert_only_refusal_recorded, execution_rows,
    installed_candidate, request, retain_module, rows, set_text, tagged,
)


def supplied(value="aba", old="a", new="aa", count=1):
    return {key: {"value": {"kind": "json" if key == "count" else "text", "value": item},
                  "sources": []}
            for key, item in zip(("input", "old", "new", "count"), (value, old, new, count))}


@pytest.mark.parametrize("value,old,new,count,expected", [
    ("aaaaa", "aa", "b", 1, "baaa"),
    ("aaaaa", "aa", "b", 2, "bba"),
    ("aba", "a", "aa", 1, "aaba"),
    ("a::b::c", "::", "|", 1, "a|b::c"),
    ("aba", "a", "aa", 0, "aba"),
    ("banana", "an", "", 1, "bana"),
    ("a\r\nb\nc\r\n", "\r\n", "|", 1, "a|b\nc\r\n"),
    ("a\x00b\x00", "\x00", "\r\n", 1, "a\r\nb\x00"),
    ("e\u0301/\u00e9/\U0001f9ed/e\u0301", "e\u0301", "\U0001fa90", 1,
     "\U0001fa90/\u00e9/\U0001f9ed/e\u0301"),
    (".* $1 {{x}} .*", ".*", "$${x}\\1", 1, "$${x}\\1 $1 {{x}} .*"),
    ("  \r\n\U0001f9ed\x00", "absent", "", 1024, "  \r\n\U0001f9ed\x00"),
    ("", "x", "new", 1, ""),
])
def test_original_nonoverlapping_literal_oracles(value, old, new, count, expected):
    observations = supplied(value, old, new, count)
    original = deepcopy(observations)
    assert replace_counted(value, old, new, count) == expected
    result = execute_replace_counted(None, observations)
    assert result == {"value": tagged(expected)}
    assert observations == original
    result["value"]["value"] = "returned edit"
    assert execute_replace_counted(None, original) == {"value": tagged(expected)}


class StringSubclass(str):
    pass


class IntegerSubclass(int):
    pass


@pytest.mark.parametrize("index,bad,category", [
    (0, StringSubclass("private-payload"), "invalid_command"),
    (1, "", "invalid_command"),
    (2, b"private-payload", "invalid_command"),
    (3, False, "invalid_command"),
    (3, IntegerSubclass(1), "invalid_command"),
    (3, 1.0, "invalid_command"),
    (3, -1, "invalid_command"),
    (3, 1025, "size_limit"),
    pytest.param(3, 1 << 100000, "size_limit", id="huge-count"),
])
def test_invalid_argument_categories(index, bad, category):
    arguments = ["private-payload", "needle", "replacement", 0]
    arguments[index] = bad
    for invoke in (lambda: replace_counted(*arguments),
                   lambda: execute_replace_counted(None, supplied(*arguments))):
        with pytest.raises(ApiError) as caught:
            invoke()
        assert caught.value.error["code"] == category
        assert caught.value.error["refs"] == caught.value.error["evidence"] == []
        assert "private-payload" not in str(caught.value)


def test_every_text_argument_is_validated_even_for_zero_or_absent_matches():
    for initial in (["private-payload", "needle", "new", 0], ["", "needle", "new", 1]):
        for index in range(3):
            for bad, category in ((None, "invalid_command"), ("\ud800", "invalid_utf8"),
                                  ("\udfff", "invalid_utf8"), ("x" * 65537, "size_limit")):
                arguments = list(initial)
                arguments[index] = bad
                with pytest.raises(ApiError) as caught:
                    replace_counted(*arguments)
                assert caught.value.error["code"] == category
                assert "private-payload" not in str(caught.value)


def wire(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def test_exact_combined_request_and_one_over_even_without_changes():
    for count in (0, 1, 1024):
        request = {"input": "", "old": "x", "new": "", "count": count}
        value = "a" * (65536 - len(wire(request)))
        assert len(wire({**request, "input": value})) == 65536
        assert replace_counted(value, "x", "", count) == value
        with pytest.raises(ApiError) as caught:
            replace_counted(value + "a", "x", "", count)
        assert caught.value.error["code"] == "size_limit"
    # Later unused text still contributes its escaped size to the complete request.
    with pytest.raises(ApiError) as caught:
        replace_counted("absent", "needle", "\x00" * 11000, 0)
    assert caught.value.error["code"] == "size_limit"


def test_actual_counts_and_exact_utf8_and_escaped_result_limits():
    assert replace_counted("a" * 2000, "a", "b", 1024) == "b" * 1024 + "a" * 976
    assert replace_counted("a" * 2000, "a", "", 1) == "a" * 1999
    assert replace_counted("a" * 2000, "a", "", 0) == "a" * 2000
    for new in ("b" * 32755, "\x00" * 5459 + "x", "\U0001f9ed" * 8188 + "xxx"):
        expected = new + new
        assert len(wire(tagged(expected))) == 65536
        assert replace_counted("aa", "a", new, 2) == expected
        with pytest.raises(ApiError) as caught:
            replace_counted("aab", "a", new, 2)
        assert caught.value.error["code"] == "size_limit"
    # This expansion exceeds both raw UTF-8 and the tagged-result limits.
    with pytest.raises(ApiError) as caught:
        replace_counted("aa", "a", "b" * 32769, 2)
    assert caught.value.error["code"] == "size_limit"
    # Existing all-match compatibility keeps its independent actual-count limit.
    assert replace_text("aaaaa", "aa", "b") == "bba"
    with pytest.raises(ApiError) as caught:
        replace_text("a" * 1025, "a", "b")
    assert caught.value.error["code"] == "size_limit"


def test_expansion_is_preflighted_before_allocating_output():
    tracemalloc.start()
    try:
        with pytest.raises(ApiError) as caught:
            replace_counted("a" * 1024, "a", "z" * 60000, 1024)
        assert caught.value.error["code"] == "size_limit"
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert peak < 2_000_000  # An unchecked expansion allocates over 61 MB.


@pytest.mark.parametrize("change", [
    lambda x: x.pop("count"),
    lambda x: x.update(extra={}),
    lambda x: x["new"].pop("sources"),
    lambda x: x["old"].update(extra=True),
    lambda x: x["input"].update(sources=()),
    lambda x: x["new"]["value"].update(kind="json"),
    lambda x: x["count"]["value"].update(kind="text"),
    lambda x: x["count"]["value"].update(extra=True),
    lambda x: x["input"].update(sources=[{"kind": "state", "ref": {}, "revision": "s0"}]),
    lambda x: x["input"].update(sources=[{"kind": "invented", "ref": {
        "workspace": "w", "object": "o"}, "revision": "s0"}]),
])
def test_complete_public_observations_are_required(change):
    observations = supplied(count=0)
    change(observations)
    original = deepcopy(observations)
    with pytest.raises(ApiError) as caught:
        execute_replace_counted(None, observations)
    assert caught.value.error["code"] == "invalid_command"
    assert observations == original


def test_factory_keeps_exact_existing_schemas_and_detaches_code():
    code = {"source": {"workspace": "w", "object": "capture"}, "sha256": "a" * 64,
            "artifact_sha256": "b" * 64, "entrypoint": "unused"}
    original = deepcopy(code)
    count_port = next(p for p in range_definition(code)["ports"] if p["id"] == "count")
    body = counted_replacement_definition(code)
    expected = replacement_definition(code)
    expected["ports"].insert(3, count_port)
    expected["implementation"]["code"]["entrypoint"] = "execute_replace_counted"
    assert body == expected
    validate_record("Definition", body)
    body["ports"][0]["type"].clear()
    body["implementation"]["code"]["source"].clear()
    body["state"]["initial"]["edited"] = True
    assert code == original
    assert counted_replacement_definition(code) == expected


@contextmanager
def leaf_calls():
    """Count real retained leaf/producer calls without replacing execution."""
    calls, previous = [], sys.getprofile()

    def profile(frame, event, arg):
        if event == "call" and frame.f_code.co_filename.startswith("capture:"):
            calls.append(frame.f_code.co_name)

    sys.setprofile(profile)
    try:
        yield calls
    finally:
        sys.setprofile(previous)


def graph(runtime, sink):
    root = page(runtime)
    codes = {name: retain_module(runtime, root, name) for name in ("text", "text_replace", "node_library")}
    encode = node_definition(codes["node_library"], "encode_text")
    byte_schema = next(p["type"] for p in encode["ports"] if p["id"] == "value")
    source = '''from pathlib import Path
def execute(context, inputs):
    path = context.runtime.inspect(context.instance)["body"]["settings"]["path"]
    with Path(path).open("ab") as stream:
        stream.write(bytes(inputs["input"]["value"]["value"]))
    return {"value": inputs["input"]}
'''
    file = command(runtime, "file.create", {"owner": root, "relative_path": "sink.py",
        "content": source, "encoding": "utf-8", "immutable": True})["refs"]["file"]
    capture = command(runtime, "source.capture", {"file": file})["refs"]["capture"]
    sink_body = {"ports": [port("input", "in", schema=byte_schema), port("value", schema=byte_schema),
                           port("run", "in", action=True)], "defaults": {},
        "state": {"schema": {"type": "object", "additionalProperties": False}, "initial": {}},
        "execution": {"behavior": "explicit", "effects": ["local_commit"]},
        "implementation": {"kind": "python", "code": {"source": capture,
            "sha256": hashlib.sha256(source.encode("utf-8")).hexdigest(),
            "artifact_sha256": runtime.describe()["artifact_sha256"], "entrypoint": "execute"}}}
    defs = {"text": put(runtime, text_definition(codes["text"])),
            "replace": put(runtime, counted_replacement_definition(codes["text_replace"])),
            "encode": put(runtime, encode), "sink": put(runtime, sink_body)}
    assert execution_rows(runtime) == [] and sink.read_bytes() == b"sentinel|"
    refs = edit(runtime, root, [add("source", defs["text"], initial={"text": "id={{x}}; next={{x}}"}),
        add("old", defs["text"], initial={"text": "{{x}}"}),
        add("new", defs["text"], initial={"text": "Ada"}),
        add("replace", defs["replace"], {"count": {"kind": "json", "value": 1}}),
        add("encode", defs["encode"]), add("sink", defs["sink"], {"path": str(sink)})])["refs"]
    assert execution_rows(runtime) == [] and sink.read_bytes() == b"sentinel|"
    edit(runtime, root, [binding(("source", "value"), ("replace", "input")),
        binding(("old", "value"), ("replace", "old")), binding(("new", "value"), ("replace", "new")),
        binding(("replace", "value"), ("encode", "input")), binding(("encode", "value"), ("sink", "input"))])
    assert execution_rows(runtime) == [] and sink.read_bytes() == b"sentinel|"
    return root, refs, defs, codes


def test_editable_first_n_capture_failure_correction_reopen_and_replay(tmp_path):
    workspace, sink = tmp_path / "workspace", tmp_path / "sink.bin"
    sink.write_bytes(b"sentinel|")
    expected, octets = "id=Ada; next={{x}}", b"id=Ada; next={{x}}"
    with open_workspace(workspace) as runtime:
        with leaf_calls() as construction_calls:
            root, refs, defs, codes = graph(runtime, sink)
            # Even a state edit is not an occurrence.
            set_text(runtime, refs["source"], "id={{x}}; next={{x}}")
        assert construction_calls == []
        source_revision = runtime.inspect(refs["source"])["body"]["state_revision"]
        topology = runtime.inspect(root)["body"]["graph"]
        assert topology["actions"] == []
        before = rows(runtime)
        assert runtime.evaluate({"node": refs["replace"], "port": "value"})["value"] == tagged(expected)
        assert runtime.evaluate({"node": refs["encode"], "port": "value"})["value"] == {
            "kind": "json", "value": list(octets)}
        assert runtime.evaluate({"node": refs["sink"], "port": "value"})["error"]["code"] == "activation_required"
        assert rows(runtime) == before and execution_rows(runtime) == []
        original_command = request(runtime, refs["replace"], "first-one")
        with leaf_calls() as calls:
            first = runtime.invoke(original_command)
        assert first["disposition"] == "accepted" and first["error"] is None
        assert calls.count("execute_replace_counted") == 1
        original = saved(runtime, first)
        assert original["value"] == tagged(expected)
        assert original["value"]["value"].encode("utf-8") == octets
        evidence = runtime.inspect(first["refs"]["execution"])["body"]
        assert evidence["status"] == "succeeded" and evidence["definition"] == defs["replace"]
        assert len(execution_rows(runtime)) == 1
        for key, producer, value in (("input", "source", "id={{x}}; next={{x}}"),
                                     ("old", "old", "{{x}}"), ("new", "new", "Ada")):
            observation = evidence["inputs"][key]
            revision = source_revision if key == "input" else "s0"
            assert observation["value"] == tagged(value)
            assert observation["sources"][:2] == [
                {"kind": "state", "ref": refs[producer], "revision": revision},
                {"kind": "definition", **defs["text"]}]
            assert len(observation["sources"]) == 3
            assert_input_capture(runtime, observation, value)
        assert evidence["inputs"]["count"] == {"value": {"kind": "json", "value": 1}, "sources": []}
        closure = runtime.inspect(evidence["closure"])["body"]
        assert closure["nodes"][root["object"]]["definition"]["implementation"] == topology
        for module, node, entry in (("text", "source", "plaina.text:text"),
                                    ("text_replace", "replace", "execute_replace_counted"),
                                    ("node_library", "encode", "execute_encode_text")):
            pinned = closure["nodes"][refs[node]["object"]]["definition"]["implementation"]["code"]
            assert pinned == {**codes[module], "entrypoint": entry}
            assert runtime.inspect(defs["text" if node == "source" else node]["ref"])["body"]["implementation"]["code"] == pinned
        edit(runtime, root, [{"kind": "settings", "child": "replace", "settings": {
            "count": {"kind": "json", "value": 2}}}])
        before = rows(runtime)
        assert runtime.evaluate({"node": refs["encode"], "port": "value"})["value"] == {
            "kind": "json", "value": list(b"id=Ada; next=Ada")}
        assert rows(runtime) == before and len(execution_rows(runtime)) == 1
        second = runtime.invoke(request(runtime, refs["replace"], "first-two"))
        assert saved(runtime, second)["value"] == tagged("id=Ada; next=Ada")
        assert saved(runtime, first) == original
        assert runtime.inspect(first["refs"]["execution"])["body"] == evidence
        assert runtime.inspect(evidence["closure"])["body"] == closure
        # A schema-valid empty needle fails after admission; correct its producer.
        set_text(runtime, refs["old"], "")
        before = rows(runtime)
        assert runtime.evaluate({"node": refs["replace"], "port": "value"})["error"]["code"] == "invalid_command"
        assert rows(runtime) == before and len(execution_rows(runtime)) == 2
        failed_command = request(runtime, refs["replace"], "empty-needle")
        failed = runtime.invoke(failed_command)
        assert failed["disposition"] == "accepted" and failed["error"] is None
        failure = runtime.inspect(failed["refs"]["execution"])["body"]
        assert failure["status"] == "failed" and failure["outputs"] is None
        assert failure["error"]["code"] == "invalid_command"
        assert failure["inputs"]["old"]["value"] == tagged("")
        assert_input_capture(runtime, failure["inputs"]["old"], "")
        set_text(runtime, refs["old"], "{{x}}")
        recovered = runtime.invoke(request(runtime, refs["replace"], "corrected"))
        assert saved(runtime, recovered)["value"] == tagged("id=Ada; next=Ada")
        assert runtime.inspect(failed["refs"]["execution"])["body"] == failure
        assert sink.read_bytes() == b"sentinel|" and len(execution_rows(runtime)) == 4
    with open_workspace(workspace) as runtime:
        before = rows(runtime)
        with leaf_calls() as calls:
            assert saved(runtime, first) == original
            assert runtime.inspect(first["refs"]["execution"])["body"] == evidence
            assert runtime.inspect(evidence["closure"])["body"] == closure
            assert runtime.inspect(failed["refs"]["execution"])["body"] == failure
            assert saved(runtime, failed)["error"]["code"] == "execution_unsuccessful"
            assert saved(runtime, recovered)["value"] == tagged("id=Ada; next=Ada")
            assert runtime.invoke(original_command) == first
            assert runtime.invoke(failed_command) == failed
            changed = deepcopy(original_command)
            changed["args"]["inputs"] = {"count": {"kind": "json", "value": 0}}
            assert runtime.invoke(changed)["error"]["code"] == "command_conflict"
        assert calls == [] and rows(runtime) == before
        assert len(execution_rows(runtime)) == 4 and sink.read_bytes() == b"sentinel|"


@pytest.mark.parametrize("inputs,error", [
    ({}, "missing_port"),
    ({k: o["value"] for k, o in supplied().items() if k != "count"}, "missing_port"),
    ({**{k: o["value"] for k, o in supplied().items()}, "count": tagged("1")}, "invalid_command"),
    ({**{k: o["value"] for k, o in supplied().items()}, "new": {"kind": "json", "value": "private"}}, "invalid_command"),
])
def test_missing_and_wrong_tags_refuse_before_activation(tmp_path, inputs, error):
    with open_workspace(tmp_path / "workspace") as runtime:
        root = page(runtime)
        declaration = put(runtime, counted_replacement_definition(retain_module(runtime, root, "text_replace")))
        node = edit(runtime, root, [add("replace", declaration)])["refs"]["replace"]
        before = rows(runtime)
        submitted = request(runtime, node, "refused", inputs)
        with leaf_calls() as calls:
            receipt = runtime.invoke(submitted)
        assert receipt["disposition"] == "rejected" and receipt["error"]["code"] == error
        assert calls == [] and execution_rows(runtime) == []
        assert "private" not in json.dumps(receipt)
        assert_only_refusal_recorded(runtime, before, submitted, receipt)
