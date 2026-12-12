"""Literal decoding oracles and installed Runtime/SQLite/FileStore workflows."""

from contextlib import closing, contextmanager
from copy import deepcopy
import hashlib
import importlib.metadata
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
from urllib.parse import unquote, urlsplit

import pytest

from plaina.api import ApiError
from plaina.definitions import text_definition
import plaina.node_library as library
import plaina.text as text_module
import plaina.url_query_decode as query
from plaina.runtime import open_workspace
from plaina.sources import FileStore

from test_node_library import (
    add, command, connect, edit, evaluate, json_value, output_request, put,
    submission, text_value,
)


ROOT = Path(__file__).resolve().parents[1]
QUERY = "tag=a%20b&tag=c%2Bd&=&slash=a%2Fb"
PAIRS = [["tag", "a b"], ["tag", "c+d"], ["", ""], ["slash", "a/b"]]
MESSAGE = "Query decoding rejected: "


@pytest.fixture
def tmp_path(tmp_path_factory):
    # FileStore owns nested capture paths; leave room under Windows MAX_PATH.
    return tmp_path_factory.mktemp("query")


def run_process(args, cwd, env=None):
    result = subprocess.run([str(arg) for arg in args], cwd=cwd, env=env,
        capture_output=True, text=True, encoding="utf-8", timeout=120,
        creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
    assert result.returncode == 0, result.stdout + result.stderr
    return result.stdout


@pytest.fixture(scope="module", autouse=True)
def installed_candidate(tmp_path_factory):
    """Build/install only in owned scratch; independently verify installed bytes."""
    scratch = tmp_path_factory.mktemp("query-decode-wheel")
    source = scratch / "source"
    source.mkdir()
    for name in ("pyproject.toml", "README.md", "MANIFEST.in"):
        shutil.copy2(ROOT / name, source / name)
    shutil.copytree(ROOT / "src", source / "src",
                    ignore=shutil.ignore_patterns("*.egg-info", "__pycache__"))
    wheels, target = scratch / "wheels", scratch / "target"
    run_process([sys.executable, "-I", "-m", "pip", "wheel", "--no-index", "--no-deps",
        "--no-build-isolation", "--wheel-dir", wheels, source], scratch)
    wheel, = wheels.glob("*.whl")
    run_process([sys.executable, "-I", "-m", "pip", "install", "--no-index", "--no-deps",
        "--no-compile", "--target", target, wheel], scratch)
    artifact = hashlib.sha256(wheel.read_bytes()).hexdigest()
    probe = run_process([sys.executable, "-B", "-c", '''
import json
from pathlib import Path
from plaina import url_query_decode, node_library, text
from plaina.runtime import open_workspace
with open_workspace("probe-workspace") as runtime:
    print(json.dumps({"artifact": runtime.describe()["artifact_sha256"],
        "files": [module.__file__ for module in (url_query_decode, node_library, text)]}))
'''], scratch, {**os.environ, "PYTHONPATH": str(target), "PYTHONDONTWRITEBYTECODE": "1"})
    evidence = json.loads(probe)
    assert evidence["artifact"] == artifact
    for name in evidence["files"]:
        installed = Path(name).resolve()
        assert installed.is_relative_to(target)
        assert installed.read_bytes() == (ROOT / "src" / "plaina" / installed.name).read_bytes()

    # The test process must itself be launched with the isolated candidate on
    # PYTHONPATH, not merely observe a separate successful installation probe.
    receipt = json.loads(importlib.metadata.distribution("plaina").read_text("direct_url.json"))
    location = urlsplit(receipt["url"])
    assert location.scheme == "file"
    wheel_path = unquote(location.path)
    host_wheel = Path(wheel_path.lstrip("/") if os.name == "nt" else wheel_path)
    host_artifact = hashlib.sha256(host_wheel.read_bytes()).hexdigest()
    assert receipt["archive_info"]["hashes"]["sha256"] == host_artifact
    for module in (query, library, text_module):
        installed = Path(module.__file__).resolve()
        assert not installed.is_relative_to(ROOT / "src")
        assert installed.read_bytes() == (ROOT / "src" / "plaina" / installed.name).read_bytes()
    with open_workspace(scratch / "host-workspace") as runtime:
        assert runtime.describe()["artifact_sha256"] == host_artifact
    evidence.update(host_artifact=host_artifact, host_source=query.__file__, wheel=str(wheel))
    (scratch / "provenance.json").write_text(json.dumps(evidence, indent=2), encoding="utf-8")
    return host_artifact


def rejected(code, function, *args):
    with pytest.raises(ApiError) as caught:
        function(*args)
    assert caught.value.error == {"code": code, "message": MESSAGE + code,
                                  "refs": [], "evidence": []}


@pytest.mark.parametrize("text,expected", [
    (QUERY, PAIRS), ("", []), ("=", [["", ""]]),
    ("q=a+b&q=a%2Bb", [["q", "a b"], ["q", "a+b"]]),
    ("x=a=b", [["x", "a=b"]]),
    ("q=%F0%9F%A7%AD%0D%0A", [["q", "\U0001f9ed\r\n"]]),
    ("%26%3d=%23%3F%26%3d&nul=%00&escaped=%25ZZ%252f%25&unicode=%c3%a9e%cc%81",
     [["&=", "#?&="], ["nul", "\x00"], ["escaped", "%ZZ%2f%"], ["unicode", "\u00e9e\u0301"]]),
    ("literal=;:/?@$,[]!\"\\\t\r\n&=empty&empty=",
     [["literal", ';:/?@$,[]!"\\\t\r\n'], ["", "empty"], ["empty", ""]]),
])
def test_complete_literal_vectors(text, expected):
    assert query.decode_query(text) == expected
    assert query.execute_decode(None, {"input": {"value": text_value(text), "sources": []}}) == {
        "value": json_value(expected)}


class StringSubclass(str):
    pass


class DictSubclass(dict):
    pass


def test_types_and_envelopes_are_not_coerced():
    for value in (None, False, 1, b"x=y", [], {}, StringSubclass("x=y")):
        rejected("invalid_command", query.decode_query, value)
    for inputs in ({}, {"input": None}, {"input": {"value": json_value("x=y")}},
                   {"input": {"value": {"kind": "text"}}},
                   {"input": {"value": {**text_value("x=y"), "extra": 1}}},
                   {"input": {"value": text_value(3)}},
                   {"input": {"value": text_value(StringSubclass("x=y"))}},
                   {"input": {"value": DictSubclass(text_value("x=y"))}},
                   DictSubclass(input={"value": text_value("x=y")})):
        rejected("invalid_command", query.execute_decode, None, inputs)


@pytest.mark.parametrize("text,code", [
    ("?x=y", "invalid_command"), ("x=y#fragment", "invalid_command"),
    ("https://example.invalid/search", "invalid_command"),
    ("bare", "invalid_command"), ("&x=y", "invalid_command"),
    ("x=y&", "invalid_command"), ("x=y&&z=w", "invalid_command"),
    ("x=y&bare", "invalid_command"), ("ok=first&private-payload=%ZZ", "invalid_command"),
    ("ok=first&private-payload=%", "invalid_command"),
    ("ok=first&private-payload=%A", "invalid_command"),
    ("ok=first&%ZZ=last", "invalid_command"),
    ("ok=first&private-payload=%FF", "invalid_utf8"),
    ("ok=first&private-payload=%C0%AF", "invalid_utf8"),
    ("ok=first&x=%ED%A0%80", "invalid_utf8"),
    ("ok=first&x=\u00e9", "invalid_command"),
    ("ok=first&x=\ud800", "invalid_utf8"),
])
def test_later_failures_return_no_prefix_or_payload(text, code):
    rejected(code, query.decode_query, text)
    rejected(code, query.execute_decode, None, {"input": {"value": text_value(text)}})


def test_inclusive_raw_combined_pair_and_complete_output_budgets():
    assert query.decode_query("=&" * 1023 + "=") == [["", ""]] * 1024
    rejected("size_limit", query.decode_query, "=&" * 1024 + "=")
    rejected("size_limit", query.decode_query, "x=" + "a" * 65535)
    # Complete literal tagged JSON, including one empty-name row, costs 33 bytes.
    assert len(b'{"kind":"json","value":[["",""]]}') == 33
    assert query.decode_query("=" + "a" * 65503) == [["", "a" * 65503]]
    rejected("size_limit", query.decode_query, "=" + "a" * 65504)
    # Decoding NUL shrinks raw text but expands the JSON result by six per NUL.
    assert query.decode_query("x=" + "%00" * 10917) == [["x", "\x00" * 10917]]
    rejected("size_limit", query.decode_query, "x=" + "%00" * 10918)
    rejected("size_limit", query.decode_query, "x=" + '"' * 32762)  # combined JSON escaping


def test_preflight_completes_before_standard_library_unquoting(monkeypatch):
    calls = []
    real = query.unquote_plus

    def unquoting(text, **kwargs):
        calls.append((text, kwargs))
        return real(text, **kwargs)

    monkeypatch.setattr(query, "unquote_plus", unquoting)
    for text, code in (("ok=first&x=%ZZ", "invalid_command"),
                       ("ok=first&x=%", "invalid_command"),
                       ("ok=first&x=%A", "invalid_command"),
                       ("ok=first&", "invalid_command"),
                       ("=&" * 1024 + "=", "size_limit"),
                       ("=" + "a" * 65524, "size_limit")):
        rejected(code, query.decode_query, text)
    assert calls == []
    assert query.decode_query("x=a+b%2B") == [["x", "a b+"]]
    assert calls == [("x", {"encoding": "utf-8", "errors": "strict"}),
                     ("a+b%2B", {"encoding": "utf-8", "errors": "strict"})]


def sqlite_rows(runtime, *, executions_only=False):
    with closing(sqlite3.connect(runtime.workspace.database)) as database:
        if executions_only:
            return {"objects": database.execute(
                "SELECT * FROM objects WHERE kind='execution' ORDER BY id").fetchall(),
                "executions": database.execute("SELECT * FROM executions ORDER BY id").fetchall(),
                "revisions": database.execute(
                    "SELECT * FROM revisions WHERE kind='execution' ORDER BY object_id,revision").fetchall()}
        tables = database.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name").fetchall()
        return {name: sorted(database.execute('SELECT * FROM "' + name + '"').fetchall(), key=repr)
                for (name,) in tables}


@contextmanager
def observed_boundaries(sinks):
    events = []
    active = True
    sink_names = {os.path.normcase(str(path.resolve())) for path in sinks}

    def audit(event, args):
        if not active:
            return
        if (event.startswith(("socket.", "subprocess.", "urllib.", "http.client."))
                or event in ("os.system", "os.posix_spawn", "os.spawn", "os.startfile")):
            events.append(event)
        if event == "open" and isinstance(args[0], (str, bytes, os.PathLike)):
            if os.path.normcase(os.fsdecode(args[0])) in sink_names:
                events.append("sink.open")

    sys.addaudithook(audit)
    try:
        yield events
    finally:
        active = False


@contextmanager
def transformation_calls():
    calls = []
    previous = sys.getprofile()

    def profile(frame, event, arg):
        if event == "call" and (frame.f_code.co_filename.startswith("capture:")
                                or frame.f_code.co_name == "decode_query"):
            calls.append(frame.f_code.co_name)

    sys.setprofile(profile)
    try:
        yield calls
    finally:
        sys.setprofile(previous)


def publish_code(runtime, root, name, data):
    assert isinstance(runtime.sources, FileStore)
    file = command(runtime, "file.create", {"owner": root, "relative_path": name,
        "content": data.decode("utf-8"), "encoding": "utf-8", "immutable": True})["refs"]["file"]
    capture = command(runtime, "source.capture", {"file": file})["refs"]["capture"]
    artifact = runtime.describe()["artifact_sha256"]
    assert artifact is not None
    assert runtime.read({"kind": "capture", "capture": capture})["value"] == text_value(data.decode("utf-8"))
    return {"source": capture, "sha256": hashlib.sha256(data).hexdigest(),
            "artifact_sha256": artifact, "entrypoint": "unused"}


def publish_graph(runtime, sinks, text):
    root = command(runtime, "composition.create", {"name": "Inspect query"})["refs"]["composition"]
    captured = {name: publish_code(runtime, root, Path(module.__file__).name,
                                  Path(module.__file__).read_bytes()) for name, module in
                (("query", query), ("library", library), ("text", text_module))}
    bodies = {"query": query.query_decode_definition(captured["query"]),
              "text": text_definition(captured["text"]),
              "select": library.node_definition(captured["library"], "select"),
              "encode": library.node_definition(captured["library"], "encode_json")}
    # Declare this ordinary Decode JSON placement as an array-path producer.
    # Runtime validates its output against the existing Select path schema;
    # neither the Select consumer nor schema compatibility is loosened.
    bodies["path"] = library.node_definition(captured["library"], "decode_json")
    bodies["path"]["ports"][-1]["type"] = deepcopy(bodies["select"]["ports"][1]["type"])
    sink_source = b'''import json
from pathlib import Path
def execute(context, inputs):
    path = context.runtime.inspect(context.instance)["body"]["settings"]["path"]
    with Path(path).open("ab") as stream:
        stream.write(json.dumps(inputs["input"]["value"], ensure_ascii=False).encode("utf-8"))
    return {"value": inputs["input"]}
'''
    captured["sink"] = publish_code(runtime, root, "scratch_sink.py", sink_source)
    sink = query.query_decode_definition(captured["sink"])
    sink["ports"][0]["type"] = {}  # a real consumer for either source or decoded Value
    sink["ports"][-1]["type"] = {}
    sink["execution"] = {"behavior": "explicit", "effects": ["local_commit"]}
    sink["implementation"]["code"]["entrypoint"] = "execute"
    bodies["sink"] = sink
    definitions = {name: put(runtime, body) for name, body in bodies.items()}
    nodes = edit(runtime, root, [
        add("producer", definitions["text"], state={"text": text}),
        add("selector", definitions["text"], state={"text": "[1,1]"}),
        add("path", definitions["path"]),
        add("query", definitions["query"]), add("select", definitions["select"]),
        add("encode", definitions["encode"]),
        add("source_sink", definitions["sink"], {"path": str(sinks[0])}),
        add("value_sink", definitions["sink"], {"path": str(sinks[1])}),
        connect("producer", "query"), connect("query", "select"),
        connect("selector", "path"), connect("path", "select", "path"),
        connect("select", "encode"), connect("producer", "source_sink"), connect("query", "value_sink"),
    ])
    return nodes, definitions, captured


def change_text(runtime, node, text):
    before = sqlite_rows(runtime, executions_only=True)
    revision = runtime.inspect(node)["body"]["state_revision"]
    command(runtime, "state.compare_set", {"instance": node, "expected_revision": revision,
                                           "value": {"text": text}})
    changed = runtime.inspect(node)["body"]["state_revision"]
    assert changed != revision
    assert sqlite_rows(runtime, executions_only=True) == before
    return changed


def assert_code_evidence(runtime, captured, artifact):
    evidence = {}
    with closing(sqlite3.connect(runtime.workspace.database)) as database:
        for name, code in captured.items():
            source = runtime.read({"kind": "capture", "capture": code["source"]})
            data = source["value"]["value"].encode("utf-8")
            assert hashlib.sha256(data).hexdigest() == code["sha256"]
            assert database.execute("SELECT * FROM code WHERE sha256=? AND artifact=?",
                (code["sha256"], artifact)).fetchone() == (code["sha256"], artifact, data)
            if name != "sink":
                module = {"query": query, "text": text_module, "library": library}[name]
                assert data == Path(module.__file__).read_bytes()
            evidence[name] = source
    return evidence


def test_construction_detachment_and_consumer_compatibility(tmp_path, installed_candidate):
    with open_workspace(tmp_path) as runtime:
        root = command(runtime, "composition.create", {"name": "Declarations"})["refs"]["composition"]
        code = publish_code(runtime, root, "decoder.py", Path(query.__file__).read_bytes())
        original = deepcopy(code)
        before = sqlite_rows(runtime)
        with transformation_calls() as calls:
            body = query.query_decode_definition(code)
        assert calls == []
        assert sqlite_rows(runtime) == before
        assert body["ports"][0] == library.node_definition(code, "decode_json")["ports"][0]
        assert body["ports"][-1] == library.node_definition(code, "select")["ports"][-1]
        assert body["ports"][1] == {"id": "run", "direction": "in", "mode": "action",
                                    "cardinality": "one", "type": {"type": "null"}}
        assert body["defaults"] == {}
        assert body["state"] == {"schema": {"type": "object", "additionalProperties": False}, "initial": {}}
        assert body["execution"] == {"behavior": "pure", "effects": []}
        assert body["implementation"] == {"kind": "python", "code": {**original, "entrypoint": "execute_decode"}}
        published = put(runtime, body)
        stored = runtime.inspect(published["ref"])
        body["ports"][0]["type"]["properties"]["kind"]["const"] = "changed"
        body["implementation"]["code"]["source"]["object"] = "changed"
        assert code == original
        assert runtime.inspect(published["ref"]) == stored
        assert query.query_decode_definition(code)["ports"][0]["type"]["properties"]["kind"]["const"] == "text"


@pytest.mark.parametrize("text,pairs,selected,wire,path", [
    (QUERY, PAIRS, "c+d", '"c+d"', "[1,1]"),
    ("q=%F0%9F%A7%AD%0D%0A", [["q", "\U0001f9ed\r\n"]], "\U0001f9ed\r\n", '"\U0001f9ed\\r\\n"', "[0,1]"),
], ids=["ordered-duplicates", "compass-crlf"])
def test_installed_editable_composition_capture_replay_and_reopen(
        tmp_path, installed_candidate, text, pairs, selected, wire, path):
    workspace = tmp_path / "workspace"
    sinks = [tmp_path / "source.bin", tmp_path / "value.bin"]
    for sink in sinks:
        sink.write_bytes(b"untouched\x00\r\n")
    with open_workspace(workspace) as runtime:
        zero = sqlite_rows(runtime, executions_only=True)
        with observed_boundaries(sinks) as effects:
            nodes, definitions, captured = publish_graph(runtime, sinks, text)
            if path != "[1,1]":
                change_text(runtime, nodes["selector"], path)
            assert sqlite_rows(runtime, executions_only=True) == zero
            before = sqlite_rows(runtime)
            for _ in range(2):
                assert evaluate(runtime, nodes["query"])["value"] == json_value(pairs)
                assert evaluate(runtime, nodes["select"])["value"] == json_value(selected)
                assert evaluate(runtime, nodes["encode"])["value"] == text_value(wire)
            assert sqlite_rows(runtime) == before
            original_revision = runtime.inspect(nodes["producer"])["body"]["state_revision"]
            args = deepcopy(submission(runtime, nodes["query"]))
            args_before = deepcopy(args)
            with transformation_calls() as calls:
                receipt = command(runtime, "execution.submit", args, "capture-query")
            assert "decode_query" in calls
            assert args == args_before
            execution = runtime.inspect(receipt["refs"]["execution"])["body"]
            args["target"]["node"]["object"] = "edited caller argument"
            assert runtime.inspect(receipt["refs"]["execution"])["body"] == execution
            args = args_before
            assert execution["status"] == "succeeded"
            assert execution["definition"] == definitions["query"]
            assert len(sqlite_rows(runtime, executions_only=True)["executions"]) == 1
            capture_ref = execution["inputs"]["input"]["sources"][-1]["ref"]
            digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
            value_source = {"kind": "capture", "ref": capture_ref, "revision": digest,
                            "sha256": digest, "encoding": "utf-8"}
            sources = [{"kind": "state", "ref": nodes["producer"], "revision": original_revision},
                       {"kind": "definition", **definitions["text"]}, value_source]
            assert execution["inputs"] == {"input": {"value": text_value(text), "sources": sources}}
            retained_text = runtime.read({"kind": "capture", "capture": capture_ref})
            assert retained_text == {"value": text_value(text), "sources": [value_source]}
            saved = {"value": json_value(pairs), "sources": [*sources, {"kind": "definition", **definitions["query"]}]}
            assert runtime.read(output_request(receipt)) == saved
            assert execution["outputs"] == {"value": saved}
            closure = runtime.inspect(execution["closure"])["body"]
            for name, definition_name in (("query", "query"), ("producer", "text"),
                                           ("select", "select"), ("encode", "encode")):
                assert closure["nodes"][nodes[name]["object"]]["definition"] == runtime.inspect(
                    definitions[definition_name]["ref"])["body"]
            source_evidence = assert_code_evidence(runtime, captured, installed_candidate)
            changed_revision = change_text(runtime, nodes["producer"], "first=old&next=new%2Bvalue")
            selector_revision = change_text(runtime, nodes["selector"], "[0,1]")
            before = sqlite_rows(runtime)
            assert evaluate(runtime, nodes["query"])["value"] == json_value([["first", "old"], ["next", "new+value"]])
            assert evaluate(runtime, nodes["encode"])["value"] == text_value('"old"')
            assert sqlite_rows(runtime) == before
            fresh = command(runtime, "execution.submit", submission(runtime, nodes["query"]), "fresh-query")
            assert runtime.read(output_request(fresh))["value"] == json_value([["first", "old"], ["next", "new+value"]])
            fresh_execution = runtime.inspect(fresh["refs"]["execution"])["body"]
            assert fresh_execution["status"] == "succeeded"
            assert {"kind": "state", "ref": nodes["producer"], "revision": changed_revision} in fresh_execution["inputs"]["input"]["sources"]
            assert sources[0] not in fresh_execution["inputs"]["input"]["sources"]
            assert len(sqlite_rows(runtime, executions_only=True)["executions"]) == 2
            select_args = submission(runtime, nodes["select"])
            selected_receipt = command(runtime, "execution.submit", select_args, "fresh-select")
            selected_execution = runtime.inspect(selected_receipt["refs"]["execution"])["body"]
            assert selected_execution["status"] == "succeeded"
            assert selected_execution["inputs"] == {
                "input": {"value": json_value([["first", "old"], ["next", "new+value"]]), "sources": [
                    {"kind": "state", "ref": nodes["producer"], "revision": changed_revision},
                    {"kind": "definition", **definitions["text"]},
                    {"kind": "definition", **definitions["query"]}]},
                "path": {"value": json_value([0, 1]), "sources": [
                    {"kind": "state", "ref": nodes["selector"], "revision": selector_revision},
                    {"kind": "definition", **definitions["text"]},
                    {"kind": "definition", **definitions["path"]}]}}
            selected_saved = runtime.read(output_request(selected_receipt))
            assert selected_saved["value"] == json_value("old")
            assert len(sqlite_rows(runtime, executions_only=True)["executions"]) == 3
            detached = runtime.read(output_request(receipt))
            detached["value"]["value"][0][1] = "edited returned output"
            detached["sources"][0]["revision"] = "changed"
            detached_execution = runtime.inspect(receipt["refs"]["execution"])["body"]
            detached_execution["inputs"]["input"]["sources"][0]["revision"] = "changed"
            assert runtime.read(output_request(receipt)) == saved
            assert runtime.inspect(receipt["refs"]["execution"])["body"] == execution
            assert effects == []
        rows = sqlite_rows(runtime)
        with transformation_calls() as calls:
            assert command(runtime, "execution.submit", args, "capture-query") == receipt
            assert runtime.read(output_request(receipt)) == saved
        assert calls == []
        assert sqlite_rows(runtime) == rows
    with open_workspace(workspace) as runtime:
        assert sqlite_rows(runtime) == rows
        with observed_boundaries(sinks) as effects, transformation_calls() as calls:
            assert runtime.read(output_request(receipt)) == saved
            assert runtime.inspect(receipt["refs"]["execution"])["body"] == execution
            assert command(runtime, "execution.submit", args, "capture-query") == receipt
            assert runtime.read(output_request(fresh))["value"] == json_value([["first", "old"], ["next", "new+value"]])
            assert runtime.inspect(fresh["refs"]["execution"])["body"] == fresh_execution
            assert runtime.read(output_request(selected_receipt)) == selected_saved
            assert runtime.inspect(selected_receipt["refs"]["execution"])["body"] == selected_execution
            assert command(runtime, "execution.submit", select_args, "fresh-select") == selected_receipt
            assert runtime.read({"kind": "capture", "capture": capture_ref}) == retained_text
            for name, code in captured.items():
                assert runtime.read({"kind": "capture", "capture": code["source"]}) == source_evidence[name]
        assert calls == [] and effects == []
        assert sqlite_rows(runtime) == rows
        conflict = runtime.invoke({"id": "capture-query", "op": "execution.submit",
            "args": submission(runtime, nodes["query"], {"input": text_value("x=changed")})})
        assert conflict["error"]["code"] == "command_conflict"
        assert len(sqlite_rows(runtime, executions_only=True)["executions"]) == 3
    assert all(sink.read_bytes() == b"untouched\x00\r\n" for sink in sinks)


@pytest.mark.parametrize("settings,overrides,error", [
    ({}, {}, "missing_port"),
    ({"input": json_value("private-payload")}, {}, "invalid_result"),
    ({}, {"input": json_value("private-payload")}, "invalid_command"),
    ({}, {"input": text_value("\ud800")}, "invalid_utf8"),
])
def test_actual_pre_admission_refuses_missing_and_wrong_tags(
        tmp_path, installed_candidate, settings, overrides, error):
    with open_workspace(tmp_path) as runtime:
        root = command(runtime, "composition.create", {"name": "Admission"})["refs"]["composition"]
        code = publish_code(runtime, root, "decoder.py", Path(query.__file__).read_bytes())
        definition = put(runtime, query.query_decode_definition(code))
        node = edit(runtime, root, [add("query", definition, settings)])["query"]
        zero = sqlite_rows(runtime, executions_only=True)
        with transformation_calls() as calls:
            refused = runtime.invoke({"id": "refused", "op": "execution.submit",
                                      "args": submission(runtime, node, overrides)})
        assert refused["disposition"] == "rejected"
        assert refused["error"]["code"] == error
        assert refused["refs"] == {}
        assert "private-payload" not in str(refused)
        assert calls == []
        assert sqlite_rows(runtime, executions_only=True) == zero


@pytest.mark.parametrize("text,error", [
    ("ok=first&private-payload=%ZZ", "invalid_command"),
    ("ok=first&private-payload=%FF", "invalid_utf8"),
    ("ok=first&private-payload=%", "invalid_command"),
    ("ok=first&private-payload=%A", "invalid_command"),
    ("ok=first&private-payload=%C0%AF", "invalid_utf8"),
    ("ok=first&", "invalid_command"),
    ("literal=\u00e9", "invalid_command"),
    ("=" + "a" * 65524, "size_limit"),  # raw fits, combined {input:Text} does not
    ("x=" + "%00" * 10918, "size_limit"),  # complete output, not raw input
], ids=["later-percent", "later-utf8", "later-percent-empty", "later-percent-short",
        "later-overlong-utf8", "trailing-field", "literal-unicode", "combined-budget", "output-budget"])
def test_admitted_leaf_failure_requires_explicit_producer_correction_and_fresh_id(
        tmp_path, installed_candidate, text, error):
    workspace = tmp_path / "workspace"
    sinks = [tmp_path / "source.bin", tmp_path / "value.bin"]
    for sink in sinks:
        sink.write_bytes(b"untouched\x00\r\n")
    with open_workspace(workspace) as runtime:
        with observed_boundaries(sinks) as effects:
            nodes, definitions, captured = publish_graph(runtime, sinks, text)
            zero = sqlite_rows(runtime, executions_only=True)
            before = sqlite_rows(runtime)
            for _ in range(2):
                refused = evaluate(runtime, nodes["query"])
                assert refused["error"] == {"code": error, "message": MESSAGE + error,
                                             "refs": [], "evidence": []}
                assert "value" not in refused
            assert sqlite_rows(runtime) == before
            # Text schema genuinely admits this string. Decode is the target,
            # so its own transformation happens after local admission.
            args = submission(runtime, nodes["query"])
            receipt = command(runtime, "execution.submit", args, "failed")
            assert receipt["disposition"] == "accepted"
            failed = runtime.inspect(receipt["refs"]["execution"])["body"]
            assert failed["status"] == "failed"
            assert failed["outputs"] is None
            assert failed["inputs"]["input"]["value"] == text_value(text)
            assert failed["error"] == {"code": error, "message": MESSAGE + error, "refs": [], "evidence": []}
            assert "private-payload" not in str(failed["error"])
            assert runtime.read(output_request(receipt))["error"]["code"] == "execution_unsuccessful"
            assert len(sqlite_rows(runtime, executions_only=True)["executions"]) == 1
            assert zero["executions"] == []
            # A failing upstream preview refuses consumer admission entirely.
            refused_consumer = runtime.invoke({"id": "refused-consumer", "op": "execution.submit",
                                               "args": submission(runtime, nodes["encode"])})
            assert refused_consumer["disposition"] == "rejected"
            assert refused_consumer["error"]["code"] == error
            changed = change_text(runtime, nodes["producer"], QUERY)
            before = sqlite_rows(runtime)
            assert evaluate(runtime, nodes["query"])["value"] == json_value(PAIRS)
            assert evaluate(runtime, nodes["encode"])["value"] == text_value('"c+d"')
            assert sqlite_rows(runtime) == before
            conflict = runtime.invoke({"id": "failed", "op": "execution.submit",
                "args": submission(runtime, nodes["query"], {"input": text_value(QUERY)})})
            assert conflict["error"]["code"] == "command_conflict"
            corrected_args = submission(runtime, nodes["query"])
            corrected = command(runtime, "execution.submit", corrected_args, "corrected")
            good = runtime.inspect(corrected["refs"]["execution"])["body"]
            assert good["status"] == "succeeded"
            assert {"kind": "state", "ref": nodes["producer"], "revision": changed} in good["inputs"]["input"]["sources"]
            assert runtime.read(output_request(corrected))["value"] == json_value(PAIRS)
            assert runtime.inspect(receipt["refs"]["execution"])["body"] == failed
            assert len(sqlite_rows(runtime, executions_only=True)["executions"]) == 2
            assert effects == []
        rows = sqlite_rows(runtime)
    with open_workspace(workspace) as runtime:
        assert sqlite_rows(runtime) == rows
        with transformation_calls() as calls, observed_boundaries(sinks) as effects:
            assert command(runtime, "execution.submit", args, "failed") == receipt
            assert command(runtime, "execution.submit", corrected_args, "corrected") == corrected
            assert runtime.inspect(receipt["refs"]["execution"])["body"] == failed
            assert runtime.read(output_request(receipt))["error"]["code"] == "execution_unsuccessful"
            assert runtime.read(output_request(corrected))["value"] == json_value(PAIRS)
        assert calls == [] and effects == []
        assert sqlite_rows(runtime) == rows
    assert all(sink.read_bytes() == b"untouched\x00\r\n" for sink in sinks)


@pytest.mark.parametrize("field,error", [("sha256", "integrity_error"), ("artifact_sha256", "invalid_version")])
def test_actual_source_digest_and_artifact_refusal(tmp_path, installed_candidate, field, error):
    with open_workspace(tmp_path) as runtime:
        root = command(runtime, "composition.create", {"name": "Source validation"})["refs"]["composition"]
        code = publish_code(runtime, root, "decoder.py", Path(query.__file__).read_bytes())
        code[field] = "0" * 64
        before = sqlite_rows(runtime)
        refused = runtime.invoke({"id": "bad-code", "op": "definition.put",
                                  "args": {"body": query.query_decode_definition(code)}})
        assert refused["disposition"] == "rejected"
        assert refused["error"]["code"] == error
        with closing(sqlite3.connect(runtime.workspace.database)) as database:
            assert database.execute("SELECT * FROM code").fetchall() == []
            assert sorted(database.execute("SELECT * FROM objects WHERE kind='definition'").fetchall(), key=repr) == [
                row for row in before["objects"] if row[1] == "definition"]
