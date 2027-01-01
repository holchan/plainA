"""Literal oracles and installed retained tab expansion over real storage."""

from contextlib import closing, contextmanager
from copy import deepcopy
import hashlib
import importlib
import importlib.metadata
import inspect
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
from textwrap import dedent
from urllib.parse import urlsplit
from urllib.request import url2pathname
import zipfile

import pytest

from plaina.api import ApiError
from plaina.definitions import text_definition
from plaina.math_nodes import math_definition
from plaina.runtime import open_workspace
from plaina.sources import FileStore
from plaina.text_expandtabs import execute_expand, expand_tabs, tabs_definition
from test_runtime import EMPTY_STATE, add, binding, command, edit, page, port, put, saved

ROOT = Path(__file__).resolve().parents[1]
REPORT = "a\tb\r\n\tX\rc\td\n"
EXPANDED = "a   b\r\n    X\rc   d\n"
WIDTH_SOURCE = '''
def execute(context, inputs):
    observation = context.runtime.read({"kind": "state_current", "instance": context.instance})
    return {"value": {"value": {"kind": "json", "value": observation["value"]["value"]["width"]},
                      "sources": observation["sources"]}}
'''


@pytest.fixture(scope="module", autouse=True)
def installed_candidate(tmp_path_factory):
    """Check the executing wheel, then independently build and install its tree.

    The caller supplies an isolated wheel on PYTHONPATH. Build scratch and the
    second installation belong to this task; the shared interpreter is untouched.
    """
    installed = Path(importlib.import_module("plaina").__file__).resolve().parent
    assert not installed.is_relative_to(ROOT / "src")
    assert not installed.is_relative_to((ROOT / ".venv").resolve())
    assert not installed.is_relative_to(Path(sys.base_prefix).resolve())
    receipt = json.loads(importlib.metadata.distribution("plaina").read_text("direct_url.json"))
    wheel = Path(url2pathname(urlsplit(receipt["url"]).path))
    assert wheel.suffix == ".whl" and wheel.is_file()
    artifact = hashlib.sha256(wheel.read_bytes()).hexdigest()
    assert receipt["archive_info"]["hashes"]["sha256"] == artifact
    scratch = tmp_path_factory.mktemp("candidate")
    source = scratch / "source"
    source.mkdir()
    for name in ("src", "docs", "tests", "examples"):
        shutil.copytree(ROOT / name, source / name, ignore=shutil.ignore_patterns("__pycache__"))
    for name in ("pyproject.toml", "MANIFEST.in", "README.md"):
        shutil.copy2(ROOT / name, source / name)
    subprocess.run([sys.executable, "-B", "-m", "pip", "wheel", "--no-cache-dir", "--no-index", "--no-deps",
                    "--no-build-isolation", "--wheel-dir", str(scratch / "wheels"), str(source)],
                   check=True, capture_output=True, text=True)
    rebuilt, = (scratch / "wheels").glob("*.whl")
    target = scratch / "installed"
    subprocess.run([sys.executable, "-B", "-m", "pip", "install", "--no-cache-dir", "--no-index", "--no-deps",
                    "--target", str(target), str(rebuilt)], check=True, capture_output=True, text=True)
    with zipfile.ZipFile(wheel) as archive, zipfile.ZipFile(rebuilt) as rebuilt_archive:
        for candidate in (ROOT / "src/plaina").rglob("*.py"):
            relative = candidate.relative_to(ROOT / "src")
            expected = candidate.read_bytes()
            assert (installed.parent / relative).read_bytes() == expected
            assert (target / relative).read_bytes() == expected
            assert archive.read(relative.as_posix()) == expected
            assert rebuilt_archive.read(relative.as_posix()) == expected
    # Execute from the second target in a fresh process too, with its own actual
    # wheel identity. Do not trust only the package manager's successful exit.
    script = '''
import sys
from plaina.runtime import open_workspace
from plaina.text_expandtabs import expand_tabs
assert expand_tabs("a\\tb\\r\\n\\tX\\rc\\td\\n", 4) == "a   b\\r\\n    X\\rc   d\\n"
with open_workspace(sys.argv[1]) as runtime:
    assert runtime.describe()["artifact_sha256"] == sys.argv[2]
'''
    env = {**os.environ, "PYTHONPATH": str(target)}
    subprocess.run([sys.executable, "-B", "-c", script, str(scratch / "workspace"),
                    hashlib.sha256(rebuilt.read_bytes()).hexdigest()], cwd=scratch,
                   env=env, check=True, capture_output=True, text=True)
    return artifact


def tagged(value, kind="text"):
    return {"kind": kind, "value": value}


def observations(text=REPORT, width=4):
    return {key: {"value": tagged(value, kind), "sources": []}
            for key, value, kind in (("input", text, "text"), ("width", width, "json"))}


def wire(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")


def assert_error(call, code):
    with pytest.raises(ApiError) as caught:
        call()
    error = caught.value.error
    assert error["code"] == code
    assert error["refs"] == [] and error["evidence"] == []
    assert "private-payload" not in str(caught.value)


@pytest.mark.parametrize("text,width,expected,octets", [
    (REPORT, 4, EXPANDED, b"a   b\r\n    X\rc   d\n"),
    ("ab\t\tZ", 4, "ab      Z", b"ab      Z"),
    ("e\u0301\t\U0001f9ed\t", 4, "e\u0301  \U0001f9ed   ", b"e\xcc\x81  \xf0\x9f\xa7\xad   "),
    ("\x00\u2028\t\v\f\u0085\t", 4, "\x00\u2028  \v\f\u0085 ", b"\x00\xe2\x80\xa8  \v\f\xc2\x85 "),
    ("\t\r\t\n\t\r\n\t", 1, " \r \n \r\n ", b" \r \n \r\n "),
    ("", 256, "", b""),
    ("\t", 256, " " * 256, b" " * 256),
    ("$name.*\\\"", 2, "$name.*\\\"", b'$name.*\\"'),
])
def test_literal_codepoint_results(text, width, expected, octets):
    assert expand_tabs(text, width) == expected
    result = execute_expand(None, observations(text, width))
    assert result == {"value": tagged(expected)}
    assert result["value"]["value"].encode("utf-8") == octets
    assert expand_tabs(expected, width) == expected


class StringSubclass(str):
    pass


class IntegerSubclass(int):
    pass


class ListSubclass(list):
    pass


class DictSubclass(dict):
    pass


def test_strict_types_selections_unicode_and_payload_free_errors():
    cycle = []
    cycle.append(cycle)
    for bad in (None, True, False, 4.0, "4", b"private-payload", IntegerSubclass(4),
                float("nan"), float("inf"), {}, cycle):
        assert_error(lambda: expand_tabs("", bad), "invalid_command")
    for bad in (None, True, 1, b"private-payload", StringSubclass("private-payload"),
                {"workspace": "private-payload", "object": "missing"}):
        assert_error(lambda: expand_tabs(bad, 4), "invalid_command")
    for bad in (0, -1):
        assert_error(lambda: expand_tabs("", bad), "invalid_selection")
    assert_error(lambda: expand_tabs("", 257), "size_limit")
    # Invalid complete text is observed even when the later width is invalid.
    assert_error(lambda: expand_tabs("private-payload\ud800", 0), "invalid_utf8")
    assert_error(lambda: expand_tabs("\udfff", 4), "invalid_utf8")


def test_exact_expansion_byte_boundaries_include_escaped_output_envelope():
    assert len(b'{"kind":"text","value":""}') == 26
    assert len(b'{"value":{"kind":"text","value":""}}') == 36
    for text, expected in (("\t" * 255 + "\t" + "x" * 220, " " * 65280 + "x" * 220),
                           ("\t" * 250 + "\x00" * 250, " " * 64000 + "\x00" * 250),
                           ("\t" * 250 + "\U0001f9ed" * 375, " " * 64000 + "\U0001f9ed" * 375)):
        # First case uses width 255: 256*255+220=65500. The other
        # cases use 256: 64000+1500 escaped/UTF-8 bytes=65500.
        width = 255 if text.endswith("x" * 220) else 256
        assert len(wire({"value": tagged(expected)})) == 65536
        assert expand_tabs(text, width) == expected
        assert execute_expand(None, observations(text, width)) == {"value": tagged(expected)}
    width = 256
    for tabs, spaces, suffix in ((255, 65280, "x" * 230),
                                 (250, 64000, "\x00" * 250 + "x" * 10),
                                 (250, 64000, "\U0001f9ed" * 375 + "x" * 10)):
        text = "\t" * tabs + suffix
        expected = " " * spaces + suffix
        assert len(wire(tagged(expected))) == 65536
        assert len(wire({"value": tagged(expected)})) == 65546
        assert len(wire(tagged(expected + "x"))) == 65537
        assert expand_tabs(text, width) == expected
        assert execute_expand(None, observations(text, width)) == {"value": tagged(expected)}
        assert_error(lambda: expand_tabs(text + "x", width), "size_limit")
        assert_error(lambda: execute_expand(None, observations(text + "x", width)), "size_limit")
    # Raw UTF-8 overflow is rejected as well, without allocating expanded text.
    assert_error(lambda: expand_tabs("\t" * 257, 256), "size_limit")
    assert_error(lambda: expand_tabs("\U0001f9ed" * 16385, 4), "size_limit")


def test_complete_combined_request_byte_value_and_depth_limits():
    # Width=1 shrinks each escaped tab from two bytes to one space. The
    # complete tagged request, rather than output, is the limiting envelope.
    overhead = len(wire({"input": tagged(""), "width": tagged(1, "json")}))
    tabs, remainder = divmod(65536 - overhead, 2)
    text = "\t" * tabs + "a" * remainder
    assert len(wire({"input": tagged(text), "width": tagged(1, "json")})) == 65536
    assert expand_tabs(text, 1) == " " * tabs + "a" * remainder
    assert execute_expand(None, observations(text, 1)) == {"value": tagged(" " * tabs + "a" * remainder)}
    assert_error(lambda: expand_tabs(text + "a", 1), "size_limit")
    assert_error(lambda: execute_expand(None, observations(text + "a", 1)), "size_limit")
    request_values = 1 + 2 + 2 * 5
    width = [0] * (16384 - request_values)
    inputs = observations("", width)
    assert_error(lambda: execute_expand(None, inputs), "invalid_command")
    width.append(0)
    assert_error(lambda: execute_expand(None, inputs), "size_limit")
    nested = None
    for _ in range(14):
        nested = [nested]
    assert_error(lambda: execute_expand(None, observations("", nested)), "invalid_command")
    assert_error(lambda: execute_expand(None, observations("", [nested])), "size_limit")


def test_observation_provenance_uses_runtime_limits():
    inputs = observations("", 1)
    overhead = len(wire(inputs))
    inputs["width"]["sources"] = ["x" * (65536 - overhead - 2)]
    assert len(wire(inputs)) == 65536
    assert execute_expand(None, inputs) == {"value": tagged("")}
    inputs["width"]["sources"][0] += "x"
    assert execute_expand(None, inputs) == {"value": tagged("")}
    inputs["width"]["sources"] = ["x" * (1048576 - overhead - 2)]
    assert len(wire(inputs)) == 1048576
    assert execute_expand(None, inputs) == {"value": tagged("")}
    inputs["width"]["sources"][0] += "x"
    assert_error(lambda: execute_expand(None, inputs), "size_limit")
    # Independent count: root + two keys + two observations, each containing
    # two keys, a two-field tag (5 values), and sources list = 21 total values.
    inputs = observations("", 1)
    inputs["width"]["sources"] = [0] * (16384 - 21)
    assert execute_expand(None, inputs) == {"value": tagged("")}
    inputs["width"]["sources"].append(0)
    assert execute_expand(None, inputs) == {"value": tagged("")}
    nested = None
    for _ in range(13):
        nested = [nested]
    inputs = observations("", 1)
    inputs["width"]["sources"] = [nested]
    assert execute_expand(None, inputs) == {"value": tagged("")}
    inputs["width"]["sources"] = [[nested]]
    assert execute_expand(None, inputs) == {"value": tagged("")}
    for _ in range(48):
        nested = [nested]
    inputs["width"]["sources"] = [nested]
    assert execute_expand(None, inputs) == {"value": tagged("")}
    inputs["width"]["sources"] = [[nested]]
    assert_error(lambda: execute_expand(None, inputs), "size_limit")


def test_malformed_later_operands_and_unused_sources_are_validated():
    cycle = []
    cycle.append(cycle)
    for bad, code in ((cycle, "invalid_command"), ([float("nan")], "invalid_command"),
                      ([float("inf")], "invalid_command"), ([object()], "invalid_command"),
                      ([StringSubclass("private-payload")], "invalid_command"),
                      (ListSubclass(), "invalid_command"),
                      ([DictSubclass()], "invalid_command"),
                      (["private-payload\ud800"], "invalid_utf8")):
        inputs = observations("", 0)
        inputs["width"]["sources"] = bad
        assert_error(lambda: execute_expand(None, inputs), code)
    for inputs in (None, {}, DictSubclass(observations()), {**observations(), "extra": None},
                   {**observations(), "input": {"value": tagged("private-payload")}},
                   {**observations(), "width": {"value": tagged(4, "json"), "sources": {}}},
                   {**observations(), "width": {"value": tagged(4), "sources": []}}):
        assert_error(lambda: execute_expand(None, inputs), "invalid_command")
    # JSON-shaped references remain ordinary data, never resolved by the leaf.
    inputs = observations("", {"workspace": "private-payload", "object": "missing"})
    assert_error(lambda: execute_expand(None, inputs), "invalid_command")


def test_detached_results_definitions_and_exact_public_schemas():
    inputs = observations()
    shared = {"workspace": "example", "object": "missing"}
    inputs["input"]["sources"] = [shared, shared]
    original = deepcopy(inputs)
    result = execute_expand(None, inputs)
    result["value"]["value"] = "edited"
    assert inputs == original
    assert execute_expand(None, inputs) == {"value": tagged(EXPANDED)}
    code = {"source": shared, "sha256": "a" * 64, "artifact_sha256": "b" * 64, "entrypoint": "unused"}
    original_code = deepcopy(code)
    body = tabs_definition(code)
    number = math_definition(code, "add")["ports"][-1]["type"]
    assert body == {"ports": [port("input", "in"), port("width", "in", schema=number),
                              port("run", "in", action=True), port("value")],
        "defaults": {}, "state": EMPTY_STATE, "execution": {"behavior": "pure", "effects": []},
        "implementation": {"kind": "python", "code": {**code, "entrypoint": "execute_expand"}}}
    original_body = deepcopy(body)
    body["ports"][0]["type"].clear()
    assert body["ports"][-1]["type"] == original_body["ports"][-1]["type"]
    body["implementation"]["code"]["source"].clear()
    body["state"]["initial"]["edit"] = True
    assert code == original_code and tabs_definition(code) == original_body
    cycle = {}
    cycle["source"] = cycle
    assert_error(lambda: tabs_definition(cycle), "invalid_command")


def rows(runtime):
    with closing(sqlite3.connect(runtime.workspace.database)) as db:
        tables = db.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        return {name: sorted(db.execute('SELECT * FROM "' + name + '"').fetchall(), key=repr)
                for (name,) in tables}


def execution_count(runtime):
    with closing(sqlite3.connect(runtime.workspace.database)) as db:
        return db.execute("SELECT count(*) FROM objects WHERE kind='execution'").fetchone()[0]


def retain_module(runtime, owner, name):
    assert isinstance(runtime.sources, FileStore)
    path = Path(importlib.import_module("plaina." + name).__file__).resolve()
    data = path.read_bytes()
    assert data == (ROOT / "src/plaina" / (name + ".py")).read_bytes()
    file = command(runtime, "file.reference", {"owner": owner, "path": str(path)})["refs"]["file"]
    capture = command(runtime, "source.capture", {"file": file})["refs"]["capture"]
    assert runtime.read({"kind": "capture", "capture": capture})["value"] == tagged(data.decode("utf-8"))
    return {"source": capture, "sha256": hashlib.sha256(data).hexdigest(),
            "artifact_sha256": runtime.describe()["artifact_sha256"], "entrypoint": "unused"}


def publish_fixture(runtime, owner, name, source, declared_ports, state=EMPTY_STATE, effects=()):
    file = command(runtime, "file.create", {"owner": owner, "relative_path": name,
        "content": source, "encoding": "utf-8", "immutable": True})["refs"]["file"]
    capture = command(runtime, "source.capture", {"file": file})["refs"]["capture"]
    return put(runtime, {"ports": declared_ports, "defaults": {}, "state": state,
        "execution": {"behavior": "explicit" if effects else "pure", "effects": list(effects)},
        "implementation": {"kind": "python", "code": {"source": capture,
            "sha256": hashlib.sha256(source.encode("utf-8")).hexdigest(),
            "artifact_sha256": runtime.describe()["artifact_sha256"], "entrypoint": "execute"}}})


def graph(runtime, sink):
    owner = page(runtime)
    codes = {name: retain_module(runtime, owner, name) for name in ("text", "text_expandtabs")}
    definitions = {"text": put(runtime, text_definition(codes["text"])),
        "expand": put(runtime, tabs_definition(codes["text_expandtabs"])),
        "join": put(runtime, text_definition(codes["text"], "join"))}
    number = math_definition(codes["text"], "add")["ports"][-1]["type"]
    definitions["width"] = publish_fixture(runtime, owner, "width.py", WIDTH_SOURCE,
        [port("value", schema=number)], state={"schema": {"type": "object", "required": ["width"],
            "additionalProperties": False, "properties": {"width": {"type": "number"}}}, "initial": {"width": 0}})
    definitions["sink"] = publish_fixture(runtime, owner, "sentinel.py", '''
from pathlib import Path
def execute(context, inputs):
    path = context.runtime.inspect(context.instance)["body"]["settings"]["path"]
    with Path(path).open("ab") as stream:
        stream.write(inputs["input"]["value"]["value"].encode("utf-8"))
    return {"value": inputs["input"]}
''', [port("input", "in"), port("run", "in", action=True), port("value")], effects=("local_commit",))
    assert execution_count(runtime) == 0
    refs = edit(runtime, owner, [add("source", definitions["text"], initial={"text": "draft"}),
        add("width", definitions["width"]), add("expand", definitions["expand"]),
        add("suffix", definitions["text"], initial={"text": "end"}),
        add("join", definitions["join"], {"separator": "|"}),
        add("sink", definitions["sink"], {"path": str(sink)})])["refs"]
    assert execution_count(runtime) == 0 and not sink.exists()
    edit(runtime, owner, [binding(("source", "value"), ("expand", "input")),
        binding(("width", "value"), ("expand", "width")),
        binding(("expand", "value"), ("join", "parts")),
        binding(("suffix", "value"), ("join", "parts"), 1),
        binding(("join", "value"), ("sink", "input"))])
    assert execution_count(runtime) == 0 and not sink.exists()
    return refs, definitions, codes


def request(runtime, node, identity, inputs=None):
    return {"id": identity, "op": "execution.submit", "args": {
        "target": {"node": node, "port": "run"}, "inputs": inputs or {}, "parent": None,
        "expected_definition": runtime.inspect(node)["body"]["definition"]["revision"]}}


def set_state(runtime, node, value):
    command(runtime, "state.compare_set", {"instance": node,
        "expected_revision": runtime.inspect(node)["body"]["state_revision"], "value": value})
    return runtime.inspect(node)["body"]["state_revision"]


@contextmanager
def leaf_calls():
    """Observe actual execution without replacing leaves or persistence."""
    calls = []
    previous = sys.getprofile()

    def profile(frame, event, arg):
        if event == "call" and (frame.f_code.co_filename.startswith("capture:")
                                 or frame.f_code.co_name == "_text_adapter"):
            calls.append((frame.f_code.co_filename, frame.f_code.co_name))

    sys.setprofile(profile)
    try:
        yield calls
    finally:
        sys.setprofile(previous)


def test_file_capture_preserves_preview_and_run_at_large_sizes(tmp_path):
    with open_workspace(tmp_path / "workspace") as runtime:
        owner = page(runtime)
        definition = put(runtime, tabs_definition(retain_module(runtime, owner, "text_expandtabs")))
        settings = {"input": tagged("x" * 65299 + "\t"), "width": tagged(4, "json")}
        expected = tagged("x" * 65299 + " ")
        assert len(wire(settings)) == 65371
        node = edit(runtime, owner, [add("expand", definition, settings)])["refs"]["expand"]
        assert runtime.evaluate({"node": node, "port": "value"})["value"] == expected
        assert execution_count(runtime) == 0
        receipt = runtime.invoke(request(runtime, node, "large-report"))
        assert receipt["disposition"] == "accepted" and receipt["error"] is None
        evidence = runtime.inspect(receipt["refs"]["execution"])["body"]
        assert len(wire(evidence["inputs"])) > 65536
        assert {key: item["value"] for key, item in evidence["inputs"].items()} == settings
        capture, = evidence["inputs"]["input"]["sources"]
        assert capture["kind"] == "capture"
        assert runtime.read({"kind": "capture", "capture": capture["ref"]})["value"] == settings["input"]
        assert evidence["status"] == "succeeded"
        assert saved(runtime, receipt)["value"] == expected


@pytest.mark.parametrize("boundary", ["request", "result"])
def test_retained_exact_tagged_budgets_and_one_byte_overflow(tmp_path, boundary):
    if boundary == "request":
        text, width, expected = "\t" * 32733, 1, " " * 32733
    else:
        text, width, expected = "\t" * 255 + "x" * 230, 256, " " * 65280 + "x" * 230
    settings = {"input": tagged(text), "width": tagged(width, "json")}
    measured = settings if boundary == "request" else tagged(expected)
    assert len(wire(measured)) == 65536
    overflow = {**settings, "input": tagged(text + "x")}
    assert len(wire(overflow if boundary == "request" else tagged(expected + "x"))) == 65537
    workspace = tmp_path / "workspace"
    with open_workspace(workspace) as runtime:
        owner = page(runtime)
        definition = put(runtime, tabs_definition(retain_module(runtime, owner, "text_expandtabs")))
        node = edit(runtime, owner, [add("expand", definition, settings)])["refs"]["expand"]
        assert runtime.evaluate({"node": node, "port": "value"})["value"] == tagged(expected)
        assert execution_count(runtime) == 0
        submitted = request(runtime, node, "exact-boundary")
        receipt = runtime.invoke(submitted)
        assert receipt["disposition"] == "accepted" and receipt["error"] is None
        evidence = runtime.inspect(receipt["refs"]["execution"])["body"]
        assert evidence["status"] == "succeeded"
        assert {key: item["value"] for key, item in evidence["inputs"].items()} == settings
        if boundary == "request":
            assert len(wire(evidence["inputs"])) > 65536
        original = saved(runtime, receipt)
        assert original["value"]["value"].encode("utf-8") == expected.encode("utf-8")
        edit(runtime, owner, [{"kind": "settings", "child": "expand", "settings": overflow}])
        assert runtime.evaluate({"node": node, "port": "value"})["error"]["code"] == "size_limit"
        assert execution_count(runtime) == 1
        failed_command = request(runtime, node, "one-byte-over")
        failed = runtime.invoke(failed_command)
        assert failed["disposition"] == "accepted" and failed["error"] is None
        failure = runtime.inspect(failed["refs"]["execution"])["body"]
        assert failure["status"] == "failed" and failure["outputs"] is None
        assert failure["error"]["code"] == "size_limit"
        assert {key: item["value"] for key, item in failure["inputs"].items()} == overflow
        assert execution_count(runtime) == 2
    with open_workspace(workspace) as runtime, leaf_calls() as calls:
        assert runtime.invoke(submitted) == receipt
        assert runtime.invoke(failed_command) == failed
        assert saved(runtime, receipt) == original
        assert saved(runtime, failed)["error"]["code"] == "execution_unsuccessful"
        assert runtime.inspect(receipt["refs"]["execution"])["body"] == evidence
        assert runtime.inspect(failed["refs"]["execution"])["body"] == failure
        assert calls == [] and execution_count(runtime) == 2


def test_installed_composition_failures_revisions_effects_and_actual_reopen(tmp_path, installed_candidate):
    workspace = tmp_path / "workspace"
    sink = tmp_path / "effects.bin"
    with open_workspace(workspace) as runtime, leaf_calls() as construction_calls:
        assert runtime.describe()["artifact_sha256"] == installed_candidate
        refs, definitions, codes = graph(runtime, sink)
        source_revision = set_state(runtime, refs["source"], {"text": REPORT})
        assert construction_calls == [] and execution_count(runtime) == 0 and not sink.exists()
        set_state(runtime, refs["width"], {"width": 4})
        before = rows(runtime)
        for _ in range(2):
            assert runtime.evaluate({"node": refs["expand"], "port": "value"})["value"] == tagged(EXPANDED)
            assert runtime.evaluate({"node": refs["join"], "port": "value"})["value"]["value"].encode("utf-8") == b"a   b\r\n    X\rc   d\n|end"
        assert rows(runtime) == before and execution_count(runtime) == 0 and not sink.exists()
        failed_revision = set_state(runtime, refs["width"], {"width": 0})
        before = rows(runtime)
        for _ in range(2):
            assert runtime.evaluate({"node": refs["expand"], "port": "value"})["error"]["code"] == "invalid_selection"
        assert rows(runtime) == before and execution_count(runtime) == 0 and not sink.exists()
        failed_command = request(runtime, refs["expand"], "width-zero")
        failed = runtime.invoke(failed_command)
        assert failed["error"] is None and failed["disposition"] == "accepted"
        failure = runtime.inspect(failed["refs"]["execution"])["body"]
        assert failure["status"] == "failed" and failure["outputs"] is None
        assert failure["error"]["code"] == "invalid_selection"
        assert failure["inputs"]["input"]["value"] == tagged(REPORT)
        assert failure["inputs"]["width"] == {"value": tagged(0, "json"), "sources": [
            {"kind": "state", "ref": refs["width"], "revision": failed_revision},
            {"kind": "definition", **definitions["width"]}]}
        width_revision = set_state(runtime, refs["width"], {"width": 4})
        assert execution_count(runtime) == 1 and not sink.exists()
        before = rows(runtime)
        for _ in range(2):
            assert runtime.evaluate({"node": refs["expand"], "port": "value"})["value"] == tagged(EXPANDED)
            joined = runtime.evaluate({"node": refs["join"], "port": "value"})
            assert joined["value"]["value"].encode("utf-8") == b"a   b\r\n    X\rc   d\n|end"
        assert rows(runtime) == before and execution_count(runtime) == 1 and not sink.exists()
        original_command = request(runtime, refs["expand"], "corrected-width")
        with leaf_calls() as calls:
            original_receipt = runtime.invoke(original_command)
        assert original_receipt["error"] is None and original_receipt["disposition"] == "accepted"
        assert sum(name == "execute_expand" for _, name in calls) == 1
        original = saved(runtime, original_receipt)
        assert original["value"]["value"].encode("utf-8") == b"a   b\r\n    X\rc   d\n"
        evidence = runtime.inspect(original_receipt["refs"]["execution"])["body"]
        assert evidence["status"] == "succeeded" and evidence["definition"] == definitions["expand"]
        assert evidence["outputs"]["value"] == original and set(evidence["inputs"]) == {"input", "width"}
        for key, producer, revision, value in (("input", "source", source_revision, tagged(REPORT)),
                                               ("width", "width", width_revision, tagged(4, "json"))):
            consumed = evidence["inputs"][key]
            assert consumed["value"] == value
            assert consumed["sources"][:2] == [
                {"kind": "state", "ref": refs[producer], "revision": revision},
                {"kind": "definition", **definitions["text" if producer == "source" else "width"]}]
            assert len(consumed["sources"]) == (3 if key == "input" else 2)
        capture = evidence["inputs"]["input"]["sources"][-1]
        digest = hashlib.sha256(b"a\tb\r\n\tX\rc\td\n").hexdigest()
        assert capture == {"kind": "capture", "ref": capture["ref"], "revision": digest,
                           "sha256": digest, "encoding": "utf-8"}
        assert runtime.read({"kind": "capture", "capture": capture["ref"]})["value"] == tagged(REPORT)
        assert original["sources"] == (evidence["inputs"]["input"]["sources"]
            + evidence["inputs"]["width"]["sources"] + [{"kind": "definition", **definitions["expand"]}])
        closure = runtime.inspect(evidence["closure"])["body"]
        width_code = closure["nodes"][refs["width"]["object"]]["definition"]["implementation"]["code"]
        assert width_code["sha256"] == hashlib.sha256(WIDTH_SOURCE.encode("utf-8")).hexdigest()
        assert width_code["artifact_sha256"] == installed_candidate
        assert width_code["entrypoint"] == "execute"
        assert runtime.read({"kind": "capture", "capture": width_code["source"]})["value"] == tagged(WIDTH_SOURCE)
        for name, definition, entrypoint in (("text", "text", "plaina.text:text"),
                                            ("text_expandtabs", "expand", "execute_expand")):
            pinned = closure["nodes"][refs["source" if name == "text" else "expand"]["object"]]["definition"]
            assert pinned["implementation"]["code"] == {**codes[name], "entrypoint": entrypoint}
            assert codes[name]["artifact_sha256"] == installed_candidate
            assert runtime.inspect(definitions[definition]["ref"])["body"]["implementation"]["code"] == pinned["implementation"]["code"]
        assert execution_count(runtime) == 2 and not sink.exists()
        revised_revision = set_state(runtime, refs["width"], {"width": 2})
        revised_command = request(runtime, refs["expand"], "revised-width")
        revised_receipt = runtime.invoke(revised_command)
        revised = saved(runtime, revised_receipt)
        assert revised["value"]["value"].encode("utf-8") == b"a b\r\n  X\rc d\n"
        revised_evidence = runtime.inspect(revised_receipt["refs"]["execution"])["body"]
        assert revised_evidence["inputs"]["width"]["sources"][0] == {
            "kind": "state", "ref": refs["width"], "revision": revised_revision}
        assert saved(runtime, original_receipt) == original
        assert runtime.inspect(failed["refs"]["execution"])["body"] == failure
        assert not sink.exists() and execution_count(runtime) == 3
        # The connected sentinel is executable: only its own explicit Run writes.
        sink_command = request(runtime, refs["sink"], "explicit-sentinel")
        sink_receipt = runtime.invoke(sink_command)
        assert sink_receipt["error"] is None
        assert runtime.inspect(sink_receipt["refs"]["execution"])["body"]["status"] == "succeeded"
        assert sink.read_bytes() == b"a b\r\n  X\rc d\n|end"
        saved(runtime, original_receipt)["sources"].clear()
        runtime.inspect(original_receipt["refs"]["execution"])["body"]["inputs"].clear()
    with open_workspace(workspace) as runtime, leaf_calls() as calls:
        before = rows(runtime)
        for submitted, receipt in ((failed_command, failed), (original_command, original_receipt),
                                    (revised_command, revised_receipt), (sink_command, sink_receipt)):
            assert runtime.invoke(submitted) == receipt
        assert saved(runtime, original_receipt) == original
        assert saved(runtime, revised_receipt) == revised
        assert saved(runtime, failed)["error"]["code"] == "execution_unsuccessful"
        assert runtime.inspect(failed["refs"]["execution"])["body"] == failure
        assert runtime.inspect(original_receipt["refs"]["execution"])["body"] == evidence
        assert runtime.inspect(revised_receipt["refs"]["execution"])["body"] == revised_evidence
        assert calls == [] and rows(runtime) == before and execution_count(runtime) == 4
        assert sink.read_bytes() == b"a b\r\n  X\rc d\n|end"
        database = runtime.workspace.database
    released = database.rename(tmp_path / "closed.sqlite3")
    with closing(sqlite3.connect(released.as_uri() + "?mode=ro", uri=True)) as reader:
        retained = {identity: json.loads(body) for identity, body in reader.execute(
            "SELECT id, body FROM objects WHERE kind='execution'")}
    assert set(retained) == {receipt["refs"]["execution"]["object"]
                             for receipt in (failed, original_receipt, revised_receipt, sink_receipt)}
    assert retained[failed["refs"]["execution"]["object"]] == failure
    assert retained[original_receipt["refs"]["execution"]["object"]] == evidence
    assert retained[revised_receipt["refs"]["execution"]["object"]] == revised_evidence


def test_publication_and_admission_refusals_create_no_occurrence(tmp_path):
    with open_workspace(tmp_path / "workspace") as runtime:
        owner = page(runtime)
        code = retain_module(runtime, owner, "text_expandtabs")
        for field, error in (("sha256", "integrity_error"), ("artifact_sha256", "invalid_version")):
            refused = runtime.invoke({"id": field, "op": "definition.put",
                "args": {"body": tabs_definition({**code, field: "0" * 64})}})
            assert refused["disposition"] == "rejected" and refused["error"]["code"] == error
            assert execution_count(runtime) == 0
        definition = put(runtime, tabs_definition(code))
        node = edit(runtime, owner, [add("expand", definition)])["refs"]["expand"]
        for index, (inputs, error) in enumerate((({}, "missing_port"),
                ({"input": tagged("private-payload")}, "missing_port"),
                ({"input": tagged("private-payload", "json"), "width": tagged(4, "json")}, "invalid_command"),
                ({"input": tagged("private-payload"), "width": tagged(True, "json")}, "invalid_command"),
                ({"input": tagged("private-payload\ud800"), "width": tagged(4, "json")}, "invalid_utf8"))):
            with leaf_calls() as calls:
                refused = runtime.invoke(request(runtime, node, "refusal-" + str(index), inputs))
            assert refused["disposition"] == "rejected" and refused["refs"] == {}
            assert refused["error"]["code"] == error and "private-payload" not in json.dumps(refused)
            assert execution_count(runtime) == 0 and calls == []


def run_public_example():
    import hashlib
    import importlib
    from pathlib import Path
    from tempfile import TemporaryDirectory
    from uuid import uuid4

    from plaina.definitions import text_definition
    from plaina.math_nodes import math_definition
    from plaina.runtime import open_workspace
    from plaina.text_expandtabs import tabs_definition


    def command(runtime, op, args):
        receipt = runtime.invoke({"id": uuid4().hex, "op": op, "args": args})
        assert receipt["error"] is None, receipt
        return receipt


    def publish(runtime, owner, module):
        source = Path(importlib.import_module("plaina." + module).__file__).resolve()
        file = command(runtime, "file.reference", {"owner": owner, "path": str(source)})["refs"]["file"]
        capture = command(runtime, "source.capture", {"file": file})["refs"]["capture"]
        artifact = runtime.describe()["artifact_sha256"]
        assert artifact is not None, "Install the wheel first"
        return {"source": capture, "sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
                "artifact_sha256": artifact, "entrypoint": "unused"}


    def output(runtime, receipt):
        return runtime.read({"kind": "execution_output", "execution": receipt["refs"]["execution"], "port": "value"})


    with TemporaryDirectory() as directory:
        workspace = Path(directory) / "workspace"
        with open_workspace(workspace) as runtime:
            owner = command(runtime, "composition.create", {"name": "Report"})["refs"]["composition"]
            text = publish(runtime, owner, "text")
            bodies = {"text": text_definition(text), "join": text_definition(text, "join"),
                "expand": tabs_definition(publish(runtime, owner, "text_expandtabs")),
                "width": math_definition(publish(runtime, owner, "math_nodes"), "add")}
            definitions = {}
            for key, body in bodies.items():
                ref = command(runtime, "definition.put", {"body": body})["refs"]["definition"]
                definitions[key] = {"ref": ref, "revision": runtime.inspect(ref)["revision"]}

            def edit(edits):
                return command(runtime, "graph.edit", {"composition": owner,
                    "expected_revision": runtime.inspect(owner)["body"]["graph_revision"], "edits": edits})

            zero = {"left": {"kind": "json", "value": 0}, "right": {"kind": "json", "value": 0}}
            edits = []
            for key, definition, settings, initial in [
                ("source", "text", {}, {"text": "a\tb\r\n\tX\rc\td\n"}),
                ("suffix", "text", {}, {"text": "end"}), ("width", "width", zero, None),
                ("expand", "expand", {}, None), ("join", "join", {"separator": "|"}, None)]:
                child = {"key": key, "definition": definitions[definition], "settings": settings}
                if initial is not None:
                    child["initial_state"] = initial
                edits.append({"kind": "add", "child": child})
            refs = edit(edits)["refs"]
            edit([{"kind": "connect", "binding": {"source": {"child": source, "port": "value"},
                  "target": {"child": target, "port": port}, "order": order, "read": "current"}}
                  for source, target, port, order in [("source", "expand", "input", 0),
                      ("width", "expand", "width", 0), ("expand", "join", "parts", 0),
                      ("suffix", "join", "parts", 1)]])

            def request(identity):
                return {"id": identity, "op": "execution.submit", "args": {
                    "target": {"node": refs["expand"], "port": "run"}, "inputs": {}, "parent": None,
                    "expected_definition": definitions["expand"]["revision"]}}

            failed_command = request("width-zero")
            failed = runtime.invoke(failed_command)
            assert failed["disposition"] == "accepted" and failed["error"] is None
            failure = runtime.inspect(failed["refs"]["execution"])["body"]
            assert failure["status"] == "failed" and failure["outputs"] is None
            assert failure["error"]["code"] == "invalid_selection"
            edit([{"kind": "settings", "child": "width", "settings": {
                **zero, "left": {"kind": "json", "value": 4}}}])
            assert runtime.evaluate({"node": refs["join"], "port": "value"})["value"]["value"].encode("utf-8") == b"a   b\r\n    X\rc   d\n|end"
            original_command = request("corrected-width")
            original = runtime.invoke(original_command)
            assert output(runtime, original)["value"]["value"].encode("utf-8") == b"a   b\r\n    X\rc   d\n"
            command(runtime, "state.compare_set", {"instance": refs["source"],
                "expected_revision": runtime.inspect(refs["source"])["body"]["state_revision"],
                "value": {"text": "next\trow"}})
            revised = runtime.invoke(request("revised-report"))
            assert output(runtime, revised)["value"]["value"] == "next    row"
        with open_workspace(workspace) as runtime:
            assert runtime.invoke(failed_command) == failed
            assert runtime.invoke(original_command) == original
            assert runtime.inspect(failed["refs"]["execution"])["body"] == failure
            assert output(runtime, failed)["error"]["code"] == "execution_unsuccessful"
            assert output(runtime, original)["value"]["value"] == "a   b\r\n    X\rc   d\n"


def test_documented_public_example_executes():
    document = ROOT / "docs/text-expandtabs.md"
    example = document.read_text(encoding="utf-8").split("```python\n", 1)[1].split("```", 1)[0]
    assert example == dedent(inspect.getsource(run_public_example).partition("\n")[2])
    run_public_example()
