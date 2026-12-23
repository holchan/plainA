"""Literal removal through installed leaves, real captures and durable Runtime."""

from contextlib import contextmanager
from copy import deepcopy
import hashlib
import importlib
from importlib.metadata import distribution
import json
import os
from pathlib import Path
import sys
from urllib.parse import urlsplit
from urllib.request import url2pathname
from zipfile import ZipFile

import pytest

from plaina.api import ApiError, MAX_BYTES, MAX_DEPTH
from plaina.definitions import LIMITS as RUNTIME_LIMITS, text_definition
from plaina.runtime import open_workspace
from plaina.serialization import Limits, encode_json
from plaina.text_remove_affix import (
    execute_prefix, execute_suffix, removal_definition, remove_prefix, remove_suffix,
)
from test_runtime import add, binding, definition, edit, page, port, put, saved, submit
from test_text_replace import (
    assert_only_refusal_recorded, execution_rows, request, retain_module, rows, run_python, set_text, tagged,
)

ROOT = Path(__file__).resolve().parents[1]
LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=16384)
OPERATIONS = [("prefix", remove_prefix, execute_prefix), ("suffix", remove_suffix, execute_suffix)]


def check_installation(workspace):
    package = distribution("plaina")
    receipt = json.loads(package.read_text("direct_url.json"))
    location = urlsplit(receipt["url"])
    assert location.scheme == "file" and location.netloc in ("", "localhost")
    wheel = Path(url2pathname(location.path)).resolve()
    assert wheel.suffix == ".whl" and not wheel.is_relative_to(ROOT)
    artifact = hashlib.sha256(wheel.read_bytes()).hexdigest()
    assert receipt["archive_info"]["hashes"]["sha256"] == artifact
    with open_workspace(workspace) as runtime:
        assert runtime.describe()["artifact_sha256"] == artifact
    with ZipFile(wheel) as archive:
        for name in ("text_remove_affix", "text", "definitions", "runtime", "serialization"):
            member = f"plaina/{name}.py"
            installed = Path(importlib.import_module("plaina." + name).__file__).resolve()
            assert not installed.is_relative_to(ROOT)
            assert installed == Path(package.locate_file(member)).resolve()
            assert installed.read_bytes() == archive.read(member) == (ROOT / "src" / member).read_bytes()


@pytest.fixture(scope="module", autouse=True)
def installed_candidate(tmp_path_factory):
    """Keep source-mode pytest isolated from the wheel used for retained work."""
    scratch = tmp_path_factory.mktemp("removal")
    if not Path(importlib.import_module("plaina").__file__).resolve().is_relative_to(ROOT / "src"):
        check_installation(scratch / "identity")
        return None
    assert not scratch.is_relative_to(ROOT)
    build = scratch / "build"
    run_python([str(ROOT / "tests/test_base32_nodes.py"), str(build)], scratch)
    return build / "target"


def observations(operation, value, affix):
    return {key: {"value": tagged(item), "sources": []}
            for key, item in (("input", value), (operation, affix))}


def assert_error(call, code):
    with pytest.raises(ApiError) as caught:
        call()
    assert caught.value.error == {
        "code": code,
        "message": ("Text affix removal requires built-in strings and tagged Text inputs"
                    if code == "invalid_command" else "Text affix removal rejected: " + code),
        "refs": [], "evidence": []}


def test_one_literal_removal_preserves_all_other_characters():
    prefix_cases = [
        ("pre:pre:x", "pre:", "pre:x"), ("abacus", "abc", "abacus"),
        ("abc", "abc", ""), ("abc", "abcd", "abc"), ("ABC", "abc", "ABC"),
        ("", "x", ""), ("", "", ""), ("x", "", "x"),
        ("cafe\u0301", "caf\u00e9", "cafe\u0301"),
        ("e\u0301e\u0301", "e\u0301", "e\u0301"),
        (".*[x].*", ".*", "[x].*"), ("abc", "^a", "abc"),
        ("\x00\r\n\U0001f9ed\r\ne\u0301\x00\n\r", "\x00\r\n", "\U0001f9ed\r\ne\u0301\x00\n\r"),
        ("\U0001f9ed\U0001f9edx", "\U0001f9ed", "\U0001f9edx"),
    ]
    suffix_cases = [
        ("x.log.log", ".log", "x.log"), ("report.txt", "xt", "report.t"),
        ("abc", "abc", ""), ("abc", "abcd", "abc"), ("ABC", "abc", "ABC"),
        ("", "x", ""), ("", "", ""), ("x", "", "x"),
        ("cafe\u0301", "\u00e9", "cafe\u0301"),
        ("e\u0301e\u0301", "e\u0301", "e\u0301"),
        (".*[x].*", ".*", ".*[x]"), ("abc", "c$", "abc"),
        ("\x00\r\n\U0001f9ed\r\ne\u0301\x00\n\r", "\x00\n\r", "\x00\r\n\U0001f9ed\r\ne\u0301"),
        ("x\U0001f9ed\U0001f9ed", "\U0001f9ed", "x\U0001f9ed"),
    ]
    for (operation, helper, execute), cases in zip(OPERATIONS, (prefix_cases, suffix_cases)):
        for value, affix, expected in cases:
            assert helper(value, affix) == expected
            result = execute(None, observations(operation, value, affix))
            assert result == {"value": tagged(expected)}
            assert result["value"]["value"].encode("utf-8") == expected.encode("utf-8")


class StringSubclass(str):
    pass


class Coercible:
    def __str__(self):
        raise AssertionError("Coercion must never run")


@pytest.mark.parametrize("operation,helper,execute", OPERATIONS)
def test_entire_request_validated_before_matching(operation, helper, execute):
    for bad in (None, False, 7, b"private", [], {}, StringSubclass("private"), Coercible()):
        for value, affix in ((bad, ""), ("", bad)):
            assert_error(lambda: helper(value, affix), "invalid_command")
            assert_error(lambda: execute(None, observations(operation, value, affix)), "invalid_command")
    # Invalid data may be removed entirely or may never match; neither bypasses validation.
    for value, affix in (("private\ud800", "private\ud800"), ("\udfff", ""),
                         ("", "private\ud800"), ("no match", "private\udfff")):
        assert_error(lambda: helper(value, affix), "invalid_utf8")
        assert_error(lambda: execute(None, observations(operation, value, affix)), "invalid_utf8")


def wire(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


@pytest.mark.parametrize("operation,helper,execute", OPERATIONS)
def test_exact_tagged_request_byte_boundary_and_complete_output(operation, helper, execute):
    overhead = len(wire({"input": tagged(""), operation: tagged("")}))
    assert overhead == 72
    # Independent stdlib measurement includes multibyte scalars and JSON escaping.
    for body in ("a" * (65536 - overhead),
                 "\x00" * 1000 + "\U0001f9ed" * 1000 + "a" * (65536 - overhead - 10000)):
        supplied = observations(operation, body, "")
        original = deepcopy(supplied)
        assert len(wire({key: item["value"] for key, item in supplied.items()})) == 65536
        result = execute(None, supplied)
        assert result == {"value": tagged(body)} and supplied == original
        assert len(wire(result["value"])) == 65490
        assert encode_json(result["value"], limits=LIMITS) == wire(tagged(body))
        assert len(encode_json(result, limits=LIMITS)) == 65500
        result["value"]["value"] = "caller edit"
        supplied[operation]["value"]["value"] = "caller edit"
        assert execute(None, original) == {"value": tagged(body)}
        over = {"input": tagged(body + "a"), operation: tagged("")}
        assert len(wire(over)) == 65537
        assert_error(lambda: helper(body + "a", ""), "size_limit")
    # Validate the combined operands even if removal would return empty Text.
    for value, affix in (("x" * 33000, "x" * 33000), ("", "x" * 65536),
                         ("a" * 65511, "")):
        assert_error(lambda: helper(value, affix), "size_limit")
    # Removal cannot grow escaped bytes; a fitting tagged request is always larger
    # than its tagged result. Output-only overflow is therefore unreachable.
    assert MAX_BYTES == 1048576 and MAX_DEPTH == 64
    assert RUNTIME_LIMITS == {"iterations": 2, "descendants": 8, "depth": 4,
        "retained_bytes": 1048576, "deadline_ms": 30000}


@pytest.mark.parametrize("operation,helper,execute", OPERATIONS)
def test_leaf_envelopes_and_declarations_are_detached(operation, helper, execute):
    changes = [lambda x: x.pop(operation), lambda x: x.update(extra={}),
        lambda x: x[operation].pop("sources"), lambda x: x[operation].update(sources=()),
        lambda x: x[operation]["value"].update(kind="json"),
        lambda x: x[operation]["value"].update(extra=True),
        lambda x: x[operation]["value"].update(kind=StringSubclass("text"))]
    for change in changes:
        supplied = observations(operation, "private", "")
        change(supplied)
        before = deepcopy(supplied)
        assert_error(lambda: execute(None, supplied), "invalid_command")
        assert supplied == before
    assert_error(lambda: execute(None, None), "invalid_command")
    code = {"source": {"workspace": "absent", "object": "no-source-access"},
            "sha256": "a" * 64, "artifact_sha256": "b" * 64, "entrypoint": "unused"}
    original = deepcopy(code)
    declaration = removal_definition(code, operation)
    assert declaration == {
        "ports": [port("input", "in"), port(operation, "in"),
                  port("run", "in", action=True), port("value")],
        "defaults": {},
        "state": {"schema": {"type": "object", "additionalProperties": False}, "initial": {}},
        "execution": {"behavior": "pure", "effects": []},
        "implementation": {"kind": "python", "code": {**code, "entrypoint": "execute_" + operation}}}
    pristine = deepcopy(declaration)
    declaration["implementation"]["code"]["source"].clear()
    declaration["ports"][0]["type"].clear()
    declaration["state"]["initial"]["edit"] = True
    assert code == original and removal_definition(code, operation) == pristine
    for bad in ("starts", "ends", "both", "Prefix", "", None, [], StringSubclass("prefix")):
        with pytest.raises(ApiError) as caught:
            removal_definition(code, bad)
        assert caught.value.error["code"] == "invalid_declaration"


@contextmanager
def captured_calls():
    """Observe retained code calls without replacing leaves, persistence or validation."""
    calls = []
    previous = sys.getprofile()

    def profile(frame, event, arg):
        if event == "call" and frame.f_code.co_filename.startswith("capture:"):
            calls.append(frame.f_code.co_name)

    sys.setprofile(profile)
    try:
        yield calls
    finally:
        sys.setprofile(previous)


def sink_definition(runtime, root):
    return definition(runtime, runtime.sources, '''from pathlib import Path
def execute(context, inputs):
    path = context.runtime.inspect(context.instance)["body"]["settings"]["path"]
    with Path(path).open("ab") as stream:
        stream.write(inputs["input"]["value"]["value"].encode("utf-8"))
    return {"value": inputs["input"]}
''', [port("input", "in"), port("value"), port("run", "in", action=True)],
        behavior="explicit", effects=["local_commit"])


def assert_consumed(runtime, observation, value, sources):
    capture, = observation["sources"][len(sources):]
    assert observation == {"value": tagged(value), "sources": sources + [capture]}
    digest = hashlib.sha256(value.encode("utf-8")).hexdigest()
    assert capture == {"kind": "capture", "ref": capture["ref"], "revision": digest,
                       "sha256": digest, "encoding": "utf-8"}
    assert runtime.read({"kind": "capture", "capture": capture["ref"]}) == {
        "value": tagged(value), "sources": [capture]}


def state_source(runtime, node):
    return {"kind": "state", "ref": node,
            "revision": runtime.inspect(node)["body"]["state_revision"]}


def definition_source(declaration):
    return {"kind": "definition", **declaration}


def editable_composition_retains_only_suffix_and_reopens_without_work(tmp_path):
    workspace, sink = tmp_path / "workspace", tmp_path / "sink.txt"
    sink.write_bytes(b"untouched\x00\r\n")
    with open_workspace(workspace) as runtime:
        root = page(runtime)
        text_code = retain_module(runtime, root, "text")
        removal_code = retain_module(runtime, root, "text_remove_affix")
        text = put(runtime, text_definition(text_code))
        prefix = put(runtime, removal_definition(removal_code, "prefix"))
        suffix = put(runtime, removal_definition(removal_code, "suffix"))
        consumer = put(runtime, text_definition(text_code, "join"))
        sink_def = sink_definition(runtime, root)
        refs = edit(runtime, root, [
            add("source", text, initial={"text": "draft"}),
            add("prefix_text", text, initial={"text": "<payload>"}),
            add("suffix_text", text, initial={"text": "</payload>"}),
            add("prefix", prefix), add("suffix", suffix), add("consumer", consumer),
            add("sink", sink_def, {"path": str(sink)})])["refs"]
        edit(runtime, root, [
            binding(("source", "value"), ("prefix", "input")),
            binding(("prefix_text", "value"), ("prefix", "prefix")),
            binding(("prefix", "value"), ("suffix", "input")),
            binding(("suffix_text", "value"), ("suffix", "suffix")),
            binding(("suffix", "value"), ("consumer", "parts")),
            binding(("consumer", "value"), ("sink", "input"))])
        set_text(runtime, refs["source"], "<payload>inside<payload></payload>")
        source = state_source(runtime, refs["source"])
        prefix_state = state_source(runtime, refs["prefix_text"])
        suffix_state = state_source(runtime, refs["suffix_text"])
        assert runtime.inspect(root)["body"]["graph"]["actions"] == []
        before = rows(runtime)
        assert runtime.evaluate({"node": refs["consumer"], "port": "value"})["value"] == tagged("inside<payload>")
        assert rows(runtime) == before and execution_rows(runtime) == []
        assert sink.read_bytes() == b"untouched\x00\r\n"
        submitted = request(runtime, refs["suffix"], "retain-suffix")
        with captured_calls() as calls:
            receipt = runtime.invoke(submitted)
        assert receipt["disposition"] == "accepted" and receipt["error"] is None
        assert calls.count("execute_prefix") == 1 and calls.count("execute_suffix") == 1
        assert "join" not in calls and "execute" not in calls
        evidence = runtime.inspect(receipt["refs"]["execution"])["body"]
        original = saved(runtime, receipt)
        assert evidence["status"] == "succeeded" and evidence["definition"] == suffix
        assert evidence["target"] == {"node": refs["suffix"], "port": "run"}
        assert evidence["outputs"] == {"value": original} and evidence["parent"] is None
        assert set(evidence["inputs"]) == {"input", "suffix"}
        assert original["value"] == tagged("inside<payload>")
        assert_consumed(runtime, evidence["inputs"]["input"], "inside<payload></payload>",
            [source, definition_source(text), prefix_state, definition_source(prefix)])
        assert_consumed(runtime, evidence["inputs"]["suffix"], "</payload>",
            [suffix_state, definition_source(text)])
        assert all(item in original["sources"] for item in
            (source, prefix_state, suffix_state, definition_source(text),
             definition_source(prefix), definition_source(suffix)))
        assert len(execution_rows(runtime)) == 1
        # A new immutable Text declaration is adopted while original revisions stay pinned.
        revised_text = text_definition(text_code)
        revised_text["defaults"] = {"label": "Corrected payload"}
        new_text = put(runtime, revised_text)
        edit(runtime, root, [{"kind": "adopt", "child": "source", "definition": new_text}])
        set_text(runtime, refs["source"], "<payload>corrected</payload>")
        set_text(runtime, refs["suffix_text"], "payload>")
        current_state = state_source(runtime, refs["source"])
        current_suffix = state_source(runtime, refs["suffix_text"])
        before = rows(runtime)
        preview = runtime.evaluate({"node": refs["consumer"], "port": "value"})
        assert preview["value"] == tagged("corrected</")
        assert current_state in preview["sources"] and current_suffix in preview["sources"]
        assert definition_source(new_text) in preview["sources"]
        assert rows(runtime) == before
        later_request = request(runtime, refs["suffix"], "retain-correction")
        later = runtime.invoke(later_request)
        latest = saved(runtime, later)
        assert latest["value"] == tagged("corrected</")
        assert current_state in latest["sources"] and source not in latest["sources"]
        assert current_suffix in latest["sources"] and suffix_state not in latest["sources"]
        assert definition_source(new_text) in latest["sources"]
        assert runtime.inspect(receipt["refs"]["execution"])["body"] == evidence
        assert saved(runtime, receipt) == original and len(execution_rows(runtime)) == 2
    with open_workspace(workspace) as runtime:
        before = rows(runtime)
        with captured_calls() as calls:
            assert saved(runtime, receipt) == original
            assert saved(runtime, later) == latest
            assert runtime.invoke(submitted) == receipt
            assert runtime.invoke(later_request) == later
            assert runtime.inspect(receipt["refs"]["execution"])["body"] == evidence
        assert calls == [] and rows(runtime) == before
        for observation, value in ((evidence["inputs"]["input"], "inside<payload></payload>"),
                                   (evidence["inputs"]["suffix"], "</payload>")):
            capture = observation["sources"][-1]["ref"]
            assert runtime.read({"kind": "capture", "capture": capture})["value"] == tagged(value)
        assert sink.read_bytes() == b"untouched\x00\r\n"


def wrong_tags_refuse_admission_without_occurrences(tmp_path, operation):
    with open_workspace(tmp_path / "workspace") as runtime:
        root = page(runtime)
        declaration = put(runtime, removal_definition(retain_module(runtime, root, "text_remove_affix"), operation))
        leaf = edit(runtime, root, [add("remove", declaration)])["refs"]["remove"]
        for key in ("input", operation):
            inputs = {"input": tagged("private"), operation: tagged("x")}
            inputs[key] = {"kind": "json", "value": "private"}
            before = rows(runtime)
            submitted = request(runtime, leaf, "wrong-" + key, inputs)
            with captured_calls() as calls:
                receipt = runtime.invoke(submitted)
            assert receipt["disposition"] == "rejected" and receipt["refs"] == {}
            assert receipt["error"]["code"] == "invalid_command"
            assert "private" not in json.dumps(receipt["error"])
            assert_only_refusal_recorded(runtime, before, submitted, receipt)
            assert execution_rows(runtime) == [] and calls == []


def budget_failure_is_retained_and_correction_requires_fresh_command(tmp_path, operation):
    workspace = tmp_path / "workspace"
    value = "private" + "a" * 33000
    affix = "a" * 33000
    assert len(wire({"input": tagged(value), operation: tagged(affix)})) > 65536
    with open_workspace(workspace) as runtime:
        root = page(runtime)
        text = put(runtime, text_definition(retain_module(runtime, root, "text")))
        remove = put(runtime, removal_definition(retain_module(runtime, root, "text_remove_affix"), operation))
        refs = edit(runtime, root, [add("source", text, initial={"text": value}),
            add("affix", text, initial={"text": affix}), add("remove", remove)])["refs"]
        edit(runtime, root, [binding(("source", "value"), ("remove", "input")),
            binding(("affix", "value"), ("remove", operation))])
        original_sources = {key: [state_source(runtime, refs[node]), definition_source(text)]
                            for key, node in (("input", "source"), (operation, "affix"))}
        before = rows(runtime)
        preview = runtime.evaluate({"node": refs["remove"], "port": "value"})
        assert preview["error"]["code"] == "size_limit"
        assert "private" not in json.dumps(preview)
        assert rows(runtime) == before and execution_rows(runtime) == []
        failed_request = request(runtime, refs["remove"], "retained-failure")
        failed = runtime.invoke(failed_request)
        assert failed["disposition"] == "accepted" and failed["error"] is None
        evidence = runtime.inspect(failed["refs"]["execution"])["body"]
        assert evidence["status"] == "failed" and evidence["outputs"] is None
        assert evidence["error"]["code"] == "size_limit"
        assert "private" not in json.dumps(evidence["error"])
        assert_consumed(runtime, evidence["inputs"]["input"], value, original_sources["input"])
        assert_consumed(runtime, evidence["inputs"][operation], affix, original_sources[operation])
        assert len(execution_rows(runtime)) == 1
        set_text(runtime, refs["source"], "abc")
        set_text(runtime, refs["affix"], "a" if operation == "prefix" else "c")
        before = rows(runtime)
        with captured_calls() as calls:
            assert runtime.invoke(failed_request) == failed
            assert saved(runtime, failed)["error"]["code"] == "execution_unsuccessful"
        assert rows(runtime) == before and calls == []
        corrected = submit(runtime, refs["remove"], "explicit-correction")
        result = saved(runtime, corrected)
        assert result["value"] == tagged("bc" if operation == "prefix" else "ab")
        assert state_source(runtime, refs["source"]) in result["sources"]
        assert len(execution_rows(runtime)) == 2
        assert runtime.inspect(failed["refs"]["execution"])["body"] == evidence
    with open_workspace(workspace) as runtime:
        before = rows(runtime)
        with captured_calls() as calls:
            assert runtime.invoke(failed_request) == failed
            assert runtime.inspect(failed["refs"]["execution"])["body"] == evidence
            assert saved(runtime, failed)["error"]["code"] == "execution_unsuccessful"
            assert saved(runtime, corrected) == result
        assert calls == [] and rows(runtime) == before
        assert len(execution_rows(runtime)) == 2


@pytest.mark.parametrize("scenario,operation", [
    (editable_composition_retains_only_suffix_and_reopens_without_work, None),
    (wrong_tags_refuse_admission_without_occurrences, "prefix"),
    (wrong_tags_refuse_admission_without_occurrences, "suffix"),
    (budget_failure_is_retained_and_correction_requires_fresh_command, "prefix"),
    (budget_failure_is_retained_and_correction_requires_fresh_command, "suffix"),
])
def test_installed_workflow(tmp_path, installed_candidate, scenario, operation):
    arguments = () if operation is None else (operation,)
    if installed_candidate is None:
        scenario(tmp_path, *arguments)
    else:
        run_python(["-W", "error", "-c", """
import sys
from pathlib import Path
import plaina
assert Path(plaina.__file__).resolve().is_relative_to(Path(sys.argv[1]))
sys.path.append(sys.argv[2])
import test_text_remove_affix as scenarios
scenarios.check_installation(Path('identity'))
getattr(scenarios, sys.argv[3])(Path.cwd(), *sys.argv[4:])
""", str(installed_candidate), str(ROOT / "tests"), scenario.__name__, *arguments], tmp_path,
            {**os.environ, "PYTHONPATH": str(installed_candidate), "PYTHONNOUSERSITE": "1"})
