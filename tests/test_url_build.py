"""Literal construction and retained installed-candidate workflow evidence."""

from contextlib import closing, contextmanager
from copy import deepcopy
import hashlib
import importlib.metadata
import json
import os
from pathlib import Path
import sqlite3
import sys
from urllib.parse import unquote, urlsplit

import pytest

from plaina.api import ApiError
from plaina.definitions import text_definition
import plaina.node_library as library
import plaina.text as text_module
import plaina.url_build as builder
from plaina.runtime import open_workspace
from plaina.sources import FileStore
from plaina.url_build import build_url, build_url_definition, execute_build

from test_node_library import (
    add, command, connect, edit, evaluate, execution_count, json_value,
    output_request, put, submission, text_value,
)


@pytest.fixture(scope="module", autouse=True)
def installed_candidate():
    """Refuse stale installed bytes or source-only imports as candidate proof."""
    root = Path(__file__).resolve().parents[1]
    metadata = importlib.metadata.distribution("plaina")
    receipt = json.loads(metadata.read_text("direct_url.json"))
    location = urlsplit(receipt["url"])
    assert location.scheme == "file"
    path = unquote(location.path)
    wheel = Path(path.lstrip("/") if os.name == "nt" else path)
    artifact = hashlib.sha256(wheel.read_bytes()).hexdigest()
    assert receipt["archive_info"]["hashes"]["sha256"] == artifact
    # Compare the complete installed runtime, including shared validators.
    package = Path(builder.__file__).resolve().parent
    assert not package.is_relative_to(root / "src")
    for candidate in (root / "src" / "plaina").rglob("*.py"):
        assert (package / candidate.relative_to(root / "src" / "plaina")).read_bytes() == candidate.read_bytes()
    return artifact


def text(value):
    return {"kind": "text", "value": value}


def observation(value):
    return {"input": {"value": {"kind": "json", "value": value}, "sources": []}}


def rejected(code, function, *args):
    with pytest.raises(ApiError) as caught:
        function(*args)
    assert caught.value.error == {"code": code,
        "message": "Literal URL construction rejected the request", "refs": [], "evidence": []}
    return caught.value.error


def parts(**changes):
    value = {"scheme": "", "authority": None, "path": "", "query": None, "fragment": None}
    value.update(changes)
    return value


def test_literal_components_and_delimiter_presence():
    assert build_url(parts(scheme="HTTPS", authority="Example.test", path="/a%2Fb",
                           query="x=1&x=2", fragment="")) == "HTTPS://Example.test/a%2Fb?x=1&x=2#"
    assert build_url(parts()) == ""
    assert build_url(parts(authority="", query="", fragment="")) == "//?#"
    assert build_url(parts(scheme="mailto", path="User@Example.test")) == "mailto:User@Example.test"
    assert build_url(parts(path="../a", query="q=%2f+X")) == "../a?q=%2f+X"
    assert build_url(parts(path="a/b:c", fragment="later#?")) == "a/b:c#later#?"
    assert build_url(parts(scheme="a+1.-", path="opaque:still")) == "a+1.-:opaque:still"
    assert build_url(parts(scheme="HTTPS", authority="User:Pass@[broken]:bad",
                           path="/../\u540d/%zz/%00", query="x=\u00e9&x=e\u0301??",
                           fragment="\U0001f680#?")) == "HTTPS://User:Pass@[broken]:bad/../\u540d/%zz/%00?x=\u00e9&x=e\u0301??#\U0001f680#?"
    assert build_url(parts(path="/a\u00a0b\u0085c")) == "/a\u00a0b\u0085c"
    assert build_url(parts(authority="", path="//a:b")) == "////a:b"


def test_shape_and_structural_rules_are_literal():
    for bad in (None, [], {"scheme": ""}, {**parts(), "extra": 1},
                {**parts(), "authority": 1}, {**parts(), "scheme": None},
                {**parts(), "scheme": "bad scheme"}, {**parts(), "scheme": "1http"},
                {**parts(), "authority": "host/path"}, {**parts(), "authority": "host?x"},
                {**parts(), "authority": "host#x"}, {**parts(), "path": "a#b"},
                {**parts(), "path": "a?b"}, {**parts(), "query": "x#y"},
                {**parts(), "scheme": "\u00e9"}, {**parts(), "scheme": "a:"},
                {**parts(), "authority": None, "path": "//host"},
                {**parts(), "authority": "host", "path": "relative"},
                {**parts(), "path": "a:b"}):
        for function, args in ((build_url, (bad,)), (execute_build, (None, observation(bad)))):
            rejected("invalid_command", function, *args)
    for key in parts():
        missing = parts()
        del missing[key]
        rejected("invalid_command", build_url, missing)
    for component in ("scheme", "authority", "path", "query", "fragment"):
        for octet in [*range(0x21), 0x7f]:
            for value in (chr(octet) + "private-payload", "private-payload" + chr(octet)):
                rejected("invalid_command", build_url, parts(**{component: value}))


def test_unicode_limits_and_detached_input():
    for component in parts():
        for value in ("private-payload\ud800", "\udfff", "\ud83d\ude80"):
            rejected("invalid_utf8", build_url, parts(**{component: value}))
    rejected("size_limit", build_url, parts(path="x" * 65536))
    supplied = parts(path="../a", query="q=%2f+X")
    original = {key: value for key, value in supplied.items()}
    assert build_url(supplied) == "../a?q=%2f+X"
    assert supplied == original
    inputs = observation(supplied)
    before = deepcopy(inputs)
    result = execute_build(None, inputs)
    result["value"]["value"] = "changed"
    assert inputs == before
    assert execute_build(None, inputs) == {"value": text("../a?q=%2f+X")}


class StringSubclass(str):
    pass


class DictSubclass(dict):
    pass


def test_strict_builtins_and_complete_later_fields():
    for component in parts():
        for bad in (False, 0, [], {}, b"private-payload", StringSubclass("private-payload")):
            rejected("invalid_command", build_url, parts(**{component: bad}))
    for bad in (DictSubclass(parts()), {**parts(), 1: "private-payload"}):
        rejected("invalid_command", build_url, bad)
    cycle = []
    cycle.append(cycle)
    for later, code in ((cycle, "invalid_command"), (float("nan"), "invalid_command"),
                        (float("inf"), "invalid_command"), (object(), "invalid_command"),
                        (DictSubclass(), "invalid_command"), (StringSubclass("x"), "invalid_command"),
                        ("private-payload\ud800", "invalid_utf8")):
        supplied = observation(parts())
        supplied["input"]["sources"] = [later]
        rejected(code, execute_build, None, supplied)
    # No earlier valid prefix permits ignoring malformed final components.
    rejected("invalid_command", build_url, parts(fragment={"later": False}))
    rejected("invalid_utf8", execute_build, None, {**observation(parts()), "later": "\udfff"})


def wire_size(value):
    return len(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))


def test_exact_combined_request_and_tagged_output_budgets():
    # Helper and ABI requests each include their whole compact JSON envelope.
    for direct in (False, True):
        value = parts(path="", query="q=%2f+X", fragment="")
        request = observation(value) if direct else {"input": json_value(value)}
        overhead = wire_size(request)
        value["path"] = "a" * (65536 - overhead)
        assert wire_size(request) == 65536
        expected = "a" * (65536 - overhead) + "?q=%2f+X#"
        if direct:
            assert execute_build(None, request) == {"value": text(expected)}
        else:
            assert build_url(value) == expected
        # A valid output is shorter than its five-component request; hence the
        # request budget dominates even at the maximum admitted input size.
        assert wire_size({"value": text(expected)}) < 65536
        value["path"] += "a"
        if direct:
            rejected("size_limit", execute_build, None, request)
        else:
            rejected("size_limit", build_url, value)
    for field in ("path", "query", "fragment"):
        rejected("size_limit", build_url, parts(**{field: "\U0001f680" * 16384}))
        rejected("size_limit", build_url, parts(**{field: '"' * 32768}))


def test_exact_complete_observation_depth_and_value_limits():
    supplied = observation(parts())
    nested = None
    # Two outer containers, then fourteen sources containers: depth sixteen.
    for _ in range(14):
        nested = [nested]
    supplied["input"]["sources"] = nested
    assert execute_build(None, supplied) == {"value": text("")}
    supplied["input"]["sources"] = [nested]
    rejected("size_limit", execute_build, None, supplied)
    # Root, keys and containers consume 21 values; source elements are counted.
    supplied = observation(parts())
    supplied["input"]["sources"] = [0] * (16384 - 21)
    assert execute_build(None, supplied) == {"value": text("")}
    supplied["input"]["sources"].append(0)
    rejected("size_limit", execute_build, None, supplied)


def test_execute_uses_complete_tagged_observation_and_returns_text():
    value = parts(scheme="HTTPS", authority="Example.test", path="/a%2Fb",
                  query="x=1&x=2", fragment="")
    assert execute_build(None, observation(value)) == {"value": text("HTTPS://Example.test/a%2Fb?x=1&x=2#")}
    for supplied in (None, {}, DictSubclass(observation(value)), {**observation(value), "extra": 0},
                     {"input": None}, {"input": {"value": json_value(value)}},
                     {"input": {"value": json_value(value), "sources": {}}},
                     {"input": {"value": {"kind": "json"}, "sources": []}},
                     {"input": {"value": {**json_value(value), "extra": 0}, "sources": []}},
                     {"input": {"value": text("x"), "sources": []}},
                     {"input": {"value": {"kind": "json", "value": value}, "sources": [], "extra": 1}},
                     {"input": {"value": {"kind": "json", "value": {**value, "extra": 1}}, "sources": []}}):
        rejected("invalid_command", execute_build, None, supplied)
    malformed = observation(parts(path="a:b"))
    rejected("invalid_command", execute_build, None, malformed)


def test_declaration_is_detached_and_explicit():
    code = {"source": {"workspace": "w", "object": "capture"},
            "sha256": "a" * 64, "artifact_sha256": "b" * 64, "entrypoint": "unused"}
    body = build_url_definition(code)
    assert body["ports"][0] == library.node_definition(code, "encode_json")["ports"][0]
    assert body["ports"][1] == {"id": "run", "direction": "in", "type": {"type": "null"},
                                "cardinality": "one", "mode": "action"}
    assert body["ports"][2] == library.node_definition(code, "encode_json")["ports"][-1]
    assert body["execution"] == {"behavior": "pure", "effects": []}
    assert body["state"] == {"schema": {"type": "object", "additionalProperties": False}, "initial": {}}
    assert body["defaults"] == {}
    assert body["implementation"]["code"] == {**code, "entrypoint": "execute_build"}
    original = deepcopy(code)
    body["implementation"]["code"]["source"]["object"] = "changed"
    body["ports"][0]["type"]["properties"]["kind"]["const"] = "changed"
    assert code == original
    assert build_url_definition(code)["ports"][0]["type"]["properties"]["kind"]["const"] == "json"
    assert code["entrypoint"] == "unused"


def retained_code(runtime, root, module):
    assert isinstance(runtime.sources, FileStore)
    data = Path(module.__file__).read_bytes()
    file = command(runtime, "file.create", {"owner": root,
        "relative_path": Path(module.__file__).name, "content": data.decode("utf-8"),
        "encoding": "utf-8", "immutable": True})["refs"]["file"]
    capture = command(runtime, "source.capture", {"file": file})["refs"]["capture"]
    assert runtime.read({"kind": "capture", "capture": capture})["value"] == text(data.decode("utf-8"))
    return {"source": capture, "sha256": hashlib.sha256(data).hexdigest(),
            "artifact_sha256": runtime.describe()["artifact_sha256"], "entrypoint": "unused"}


def database_image(runtime):
    with closing(sqlite3.connect(runtime.workspace.database)) as database:
        return tuple(database.iterdump())


@contextmanager
def observed_execution():
    """Observe real external attempts and calls into retained source code."""
    events, calls = [], []
    active = True
    previous = sys.getprofile()

    def audit(event, args):
        if active and (event.startswith(("socket.", "subprocess.", "urllib.", "http.client."))
                       or event in ("os.system", "os.posix_spawn", "os.spawn", "os.startfile")):
            events.append(event)

    def profile(frame, event, arg):
        if event == "call" and frame.f_code.co_filename.startswith("capture:"):
            calls.append(frame.f_code.co_name)

    sys.addaudithook(audit)
    sys.setprofile(profile)
    try:
        yield events, calls
    finally:
        active = False
        sys.setprofile(previous)


def publish_graph(runtime, source):
    root = command(runtime, "composition.create", {"name": "Literal address"})["refs"]["composition"]
    captures = {name: retained_code(runtime, root, module) for name, module in
                (("build", builder), ("text", text_module), ("library", library))}
    definitions = {
        "build": put(runtime, build_url_definition(captures["build"])),
        "text": put(runtime, text_definition(captures["text"])),
        "join": put(runtime, text_definition(captures["text"], "join")),
        "decode": put(runtime, library.node_definition(captures["library"], "decode_json")),
    }
    nodes = edit(runtime, root, [
        add("source", definitions["text"], state={"text": source}),
        add("decode", definitions["decode"]), add("build", definitions["build"]),
        add("join", definitions["join"]), connect("source", "decode"),
        connect("decode", "build"), connect("build", "join", "parts"),
    ])
    assert execution_count(runtime) == 0
    return root, nodes, definitions, captures


def set_source(runtime, node, value):
    revision = runtime.inspect(node)["body"]["state_revision"]
    command(runtime, "state.compare_set", {"instance": node,
        "expected_revision": revision, "value": {"text": value}})
    return runtime.inspect(node)["body"]["state_revision"]


def test_installed_graph_captures_exact_revisions_correction_and_replay(tmp_path, installed_candidate):
    original_parts = parts(scheme="HTTPS", authority="Example.test", path="/a%2Fb",
                           query="x=1&x=2", fragment="")
    original_text = json.dumps(original_parts, separators=(",", ":"))
    expected = "HTTPS://Example.test/a%2Fb?x=1&x=2#"
    snapshots = []
    workspace = tmp_path / "workspace"
    with open_workspace(workspace) as runtime, observed_execution() as (events, calls):
        assert runtime.describe()["artifact_sha256"] == installed_candidate
        root, nodes, definitions, captures = publish_graph(runtime, "editable draft")
        initial_state = set_source(runtime, nodes["source"], original_text)
        graph = runtime.inspect(root)["body"]["graph"]
        before = database_image(runtime)
        runtime.describe()
        assert evaluate(runtime, nodes["build"])["value"] == text(expected)
        assert evaluate(runtime, nodes["join"])["value"] == text(expected)
        assert execution_count(runtime) == 0
        assert database_image(runtime) == before
        # Deliberately running Decode JSON captures the original editable Text,
        # while running Build URL captures the decoded component object.
        decode_args = submission(runtime, nodes["decode"])
        decode_receipt = command(runtime, "execution.submit", decode_args, "original-decode")
        decode_execution = runtime.inspect(decode_receipt["refs"]["execution"])["body"]
        decode_saved = runtime.read(output_request(decode_receipt))
        assert decode_execution["status"] == "succeeded"
        consumed = decode_execution["inputs"]["input"]
        capture = consumed["sources"][-1]
        digest = hashlib.sha256(original_text.encode("utf-8")).hexdigest()
        assert capture == {"kind": "capture", "ref": capture["ref"], "revision": digest,
                           "sha256": digest, "encoding": "utf-8"}
        assert consumed == {"value": text(original_text), "sources": [
            {"kind": "state", "ref": nodes["source"], "revision": initial_state},
            {"kind": "definition", **definitions["text"]}, capture]}
        assert runtime.read({"kind": "capture", "capture": capture["ref"]}) == {
            "value": text(original_text), "sources": [capture]}
        assert decode_saved["value"] == json_value(original_parts)
        snapshots.append((decode_args, "original-decode", decode_receipt, decode_execution, decode_saved))
        for name in ("build", "join"):
            args = submission(runtime, nodes[name])
            receipt = command(runtime, "execution.submit", args, "original-" + name)
            execution = runtime.inspect(receipt["refs"]["execution"])["body"]
            saved = runtime.read(output_request(receipt))
            assert execution["status"] == "succeeded"
            assert execution["definition"] == definitions[name]
            assert saved["value"] == text(expected)
            assert execution["outputs"] == {"value": saved}
            assert {"kind": "state", "ref": nodes["source"], "revision": initial_state} in saved["sources"]
            for upstream in ("text", "decode", "build"):
                assert {"kind": "definition", **definitions[upstream]} in saved["sources"]
            if name == "build":
                assert execution["inputs"]["input"]["value"] == json_value(original_parts)
            else:
                assert execution["inputs"]["parts"]["value"] == json_value([text(expected)])
            closure = runtime.inspect(execution["closure"])["body"]
            assert closure["nodes"][root["object"]]["definition"]["implementation"] == graph
            for key, definition_name in (("source", "text"), ("decode", "decode"),
                                         ("build", "build"), ("join", "join")):
                assert closure["nodes"][nodes[key]["object"]]["instance"]["definition"] == definitions[definition_name]
            assert closure["nodes"][nodes["build"]["object"]]["definition"]["implementation"]["code"] == {
                **captures["build"], "entrypoint": "execute_build"}
            snapshots.append((args, "original-" + name, receipt, execution, saved))
        assert execution_count(runtime) == 3
        # Runtime retains the actual installed bytes, independently read via SQLite.
        with closing(sqlite3.connect(runtime.workspace.database)) as database:
            for name, module in (("build", builder), ("text", text_module), ("library", library)):
                code = captures[name]
                assert database.execute("SELECT * FROM code WHERE sha256=? AND artifact=?",
                    (code["sha256"], installed_candidate)).fetchone() == (
                        code["sha256"], installed_candidate, Path(module.__file__).read_bytes())

        bad = parts(path="private-payload?not-a-path")
        bad_state = set_source(runtime, nodes["source"], json.dumps(bad))
        failed_args = submission(runtime, nodes["build"])
        failed_receipt = command(runtime, "execution.submit", failed_args, "malformed")
        failed = runtime.inspect(failed_receipt["refs"]["execution"])["body"]
        assert failed["status"] == "failed" and failed["outputs"] is None
        assert failed["inputs"]["input"]["value"] == json_value(bad)
        assert {"kind": "state", "ref": nodes["source"], "revision": bad_state} in failed["inputs"]["input"]["sources"]
        assert failed["error"] == {"code": "invalid_command",
            "message": "Literal URL construction rejected the request", "refs": [], "evidence": []}
        assert runtime.read(output_request(failed_receipt))["error"]["code"] == "execution_unsuccessful"

        corrected_parts = parts(path="../a", query="q=%2f+X")
        corrected_state = set_source(runtime, nodes["source"], json.dumps(corrected_parts))
        assert corrected_state not in (initial_state, bad_state)
        assert evaluate(runtime, nodes["join"])["value"] == text("../a?q=%2f+X")
        assert execution_count(runtime) == 4
        # Editing the source does not change the original occurrence or its replay.
        assert command(runtime, "execution.submit", failed_args, "malformed") == failed_receipt
        changed_args = submission(runtime, nodes["build"], {"input": json_value(corrected_parts)})
        conflict = runtime.invoke({"id": "malformed", "op": "execution.submit", "args": changed_args})
        assert conflict["disposition"] == "rejected" and conflict["error"]["code"] == "command_conflict"
        corrected_args = submission(runtime, nodes["build"])
        corrected = command(runtime, "execution.submit", corrected_args, "corrected")
        evidence = runtime.inspect(corrected["refs"]["execution"])["body"]
        saved = runtime.read(output_request(corrected))
        assert evidence["status"] == "succeeded"
        assert evidence["inputs"]["input"]["value"] == json_value(corrected_parts)
        assert saved["value"] == text("../a?q=%2f+X")
        assert {"kind": "state", "ref": nodes["source"], "revision": corrected_state} in saved["sources"]
        assert {"kind": "state", "ref": nodes["source"], "revision": initial_state} not in saved["sources"]
        snapshots.append((corrected_args, "corrected", corrected, evidence, saved))
        assert execution_count(runtime) == 5
        assert "execute_build" in calls
        assert events == []
        before_reopen = database_image(runtime)
    with open_workspace(workspace) as runtime, observed_execution() as (events, calls):
        assert database_image(runtime) == before_reopen
        for args, identity, receipt, evidence, saved in snapshots:
            assert command(runtime, "execution.submit", args, identity) == receipt
            assert runtime.inspect(receipt["refs"]["execution"])["body"] == evidence
            assert runtime.read(output_request(receipt)) == saved
        assert command(runtime, "execution.submit", failed_args, "malformed") == failed_receipt
        assert runtime.inspect(failed_receipt["refs"]["execution"])["body"] == failed
        assert runtime.read(output_request(failed_receipt))["error"]["code"] == "execution_unsuccessful"
        assert events == calls == []
        assert database_image(runtime) == before_reopen


def test_pre_admission_refusals_leave_no_occurrence(tmp_path):
    with open_workspace(tmp_path) as runtime:
        root, nodes, definitions, captures = publish_graph(runtime, json.dumps(parts()))
        leaf = edit(runtime, root, [add("unwired", definitions["build"])])["unwired"]
        for inputs, code in (({}, "missing_port"), ({"input": text("x")}, "invalid_command")):
            receipt = runtime.invoke({"id": code, "op": "execution.submit",
                                      "args": submission(runtime, leaf, inputs)})
            assert receipt["disposition"] == "rejected"
            assert receipt["error"]["code"] == code
            assert receipt["refs"] == {}
            assert execution_count(runtime) == 0
