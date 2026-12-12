"""Literal URL oracles and installed-candidate workflows on real persistence."""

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
import plaina.url_parts as parts
from plaina.runtime import open_workspace
from plaina.sources import FileStore

from test_node_library import (
    add, command, connect, edit, evaluate, execution_count, json_value,
    output_request, put, submission, text_value,
)


URL = "https://example.test/a%2Fb?q=x&q=y#part"
PARTS = {"scheme": "https", "authority": "example.test", "path": "/a%2Fb",
         "query": "q=x&q=y", "fragment": "part"}
RELATIVE = {"scheme": "", "authority": "", "path": "../notes", "query": "x=1", "fragment": "n"}
MESSAGE = "Literal URL decomposition rejected the request"


@pytest.fixture(scope="module", autouse=True)
def installed_candidate():
    """Refuse source-only tests, stale installed bytes and unpinned artifacts."""
    root = Path(__file__).resolve().parents[1]
    metadata = importlib.metadata.distribution("plaina")
    receipt = json.loads(metadata.read_text("direct_url.json"))
    location = urlsplit(receipt["url"])
    assert location.scheme == "file"
    path = unquote(location.path)
    wheel = Path(path.lstrip("/") if os.name == "nt" else path)
    artifact = hashlib.sha256(wheel.read_bytes()).hexdigest()
    assert receipt["archive_info"]["hashes"]["sha256"] == artifact
    for module in (parts, library, text_module):
        installed = Path(module.__file__).resolve()
        candidate = root / "src" / "plaina" / installed.name
        assert not installed.is_relative_to(root / "src")
        assert installed.read_bytes() == candidate.read_bytes()
    return artifact


def rejected(code, function, *args):
    with pytest.raises(ApiError) as caught:
        function(*args)
    assert caught.value.error == {"code": code, "message": MESSAGE, "refs": [], "evidence": []}


@pytest.mark.parametrize("source,expected", [
    (URL, PARTS),
    ("../notes?x=1#n", RELATIVE),
    ("HTTPS://User:Pass@[2001:DB8::1]:bad/a/../b%2f?x=%zz+x&x=2#F", {
        "scheme": "HTTPS", "authority": "User:Pass@[2001:DB8::1]:bad", "path": "/a/../b%2f",
        "query": "x=%zz+x&x=2", "fragment": "F"}),
    ("mailto:User@Example.test?subject=a%20b#note", {
        "scheme": "mailto", "authority": "", "path": "User@Example.test",
        "query": "subject=a%20b", "fragment": "note"}),
    ("//[broken:port?first??#frag?#tail", {
        "scheme": "", "authority": "[broken:port", "path": "", "query": "first??", "fragment": "frag?#tail"}),
    ("a+1.-:opaque:still?x#y", {
        "scheme": "a+1.-", "authority": "", "path": "opaque:still", "query": "x", "fragment": "y"}),
    ("é://名/🚀?e=é&e=é#Ω", {
        "scheme": "", "authority": "", "path": "é://名/🚀", "query": "e=é&e=é", "fragment": "Ω"}),
    ("1a://host/path", {"scheme": "", "authority": "", "path": "1a://host/path", "query": "", "fragment": ""}),
    ("/a:b//c#first?later#last", {
        "scheme": "", "authority": "", "path": "/a:b//c", "query": "", "fragment": "first?later#last"}),
    ("", {"scheme": "", "authority": "", "path": "", "query": "", "fragment": ""}),
    ("s://?#", {"scheme": "s", "authority": "", "path": "", "query": "", "fragment": ""}),
    ("///path", {"scheme": "", "authority": "", "path": "/path", "query": "", "fragment": ""}),
    ("$HOME/${URL}/%00%20%7f", {
        "scheme": "", "authority": "", "path": "$HOME/${URL}/%00%20%7f", "query": "", "fragment": ""}),
    ("//host", {"scheme": "", "authority": "host", "path": "", "query": "", "fragment": ""}),
    ("?q#", {"scheme": "", "authority": "", "path": "", "query": "q", "fragment": ""}),
])
def test_literal_components(source, expected):
    assert parts.split_url(source) == expected
    assert list(parts.split_url(source)) == ["scheme", "authority", "path", "query", "fragment"]


def test_every_ascii_control_and_space_is_rejected_before_parsing():
    # Exercise leading controls (which urllib can discard) and later components.
    for octet in [*range(0x21), 0x7f]:
        for source in (chr(octet) + URL, URL + chr(octet)):
            rejected("invalid_command", parts.split_url, source)
    assert parts.split_url("/a\u00a0b\u0085c")["path"] == "/a\u00a0b\u0085c"


class StringSubclass(str):
    pass


class DictSubclass(dict):
    pass


def observation(value):
    return {"input": {"value": text_value(value), "sources": []}}


def test_strict_types_unicode_and_complete_later_data():
    for value in (None, True, 1, float("nan"), b"url", [], {}, StringSubclass(URL)):
        rejected("invalid_command", parts.split_url, value)
    for source in ("\ud800", URL + "\udfff", "#\ud83d\ude80"):
        rejected("invalid_utf8", parts.split_url, source)
    cycle = []
    cycle.append(cycle)
    for later in (float("inf"), float("nan"), cycle, DictSubclass(), StringSubclass("x")):
        inputs = observation("")
        inputs["input"]["sources"] = [later]
        rejected("invalid_command", parts.execute_split, None, inputs)
    inputs = observation("")
    inputs["input"]["sources"] = [{"later": "\ud800"}]
    rejected("invalid_utf8", parts.execute_split, None, inputs)


def test_complete_tagged_output_and_request_limits():
    # Independent literal envelope; output overhead exceeds input overhead.
    overhead = len(b'{"kind":"json","value":{"scheme":"","authority":"","path":"","query":"","fragment":""}}')
    assert overhead == 87
    largest = "a" * (65536 - overhead)
    assert parts.split_url(largest)["path"] == largest
    rejected("size_limit", parts.split_url, largest + "a")
    rejected("size_limit", parts.split_url, "🚀" * 16384)
    rejected("size_limit", parts.split_url, '"' * 32768)
    deep = 0
    for _ in range(16):
        deep = [deep]
    for later in ([0] * 16384, deep, "x" * 65536):
        inputs = observation("")
        inputs["input"]["sources"] = [later]
        rejected("size_limit", parts.execute_split, None, inputs)


def test_direct_abi_requires_exact_text_observation_and_detaches_result():
    for inputs in (None, {}, {"input": None}, {"input": {"value": text_value("")}},
                   {"input": {"value": json_value(""), "sources": []}},
                   {"input": {"value": {"kind": "text"}, "sources": []}},
                   {**observation(""), "later": 1}, DictSubclass(observation(""))):
        rejected("invalid_command", parts.execute_split, None, inputs)
    inputs = observation(URL)
    before = deepcopy(inputs)
    result = parts.execute_split(None, inputs)
    assert result == {"value": json_value(PARTS)}
    result["value"]["value"]["query"] = "changed"
    assert inputs == before
    assert parts.execute_split(None, inputs) == {"value": json_value(PARTS)}


def retained_code(runtime, root, module):
    assert isinstance(runtime.sources, FileStore)
    data = Path(module.__file__).read_bytes()
    file = command(runtime, "file.create", {"owner": root,
        "relative_path": Path(module.__file__).name, "content": data.decode("utf-8"),
        "encoding": "utf-8", "immutable": True})["refs"]["file"]
    capture = command(runtime, "source.capture", {"file": file})["refs"]["capture"]
    assert runtime.read({"kind": "capture", "capture": capture})["value"] == text_value(data.decode("utf-8"))
    return {"source": capture, "sha256": hashlib.sha256(data).hexdigest(),
            "artifact_sha256": runtime.describe()["artifact_sha256"], "entrypoint": "unused"}


def database_image(runtime):
    with closing(sqlite3.connect(runtime.workspace.database)) as database:
        return tuple(database.iterdump())


@contextmanager
def observed_execution():
    """Observe real network/process attempts and retained transformation calls."""
    events, calls = [], []
    active = True
    previous = sys.getprofile()

    def audit(event, args):
        if active and (event.startswith(("socket.", "subprocess.", "urllib.", "http.client."))
                       or event in ("os.system", "os.posix_spawn", "os.spawn", "os.startfile")):
            events.append(event)

    def profile(frame, event, arg):
        if event == "call" and (frame.f_code.co_filename.startswith("capture:")
                                or frame.f_code.co_name == "split_url"):
            calls.append(frame.f_code.co_name)

    sys.addaudithook(audit)
    sys.setprofile(profile)
    try:
        yield events, calls
    finally:
        active = False
        sys.setprofile(previous)


def publish_graph(runtime):
    root = command(runtime, "composition.create", {"name": "Literal address"})["refs"]["composition"]
    captured = {name: retained_code(runtime, root, module) for name, module in
                (("split", parts), ("text", text_module), ("library", library))}
    bodies = {"split": parts.url_parts_definition(captured["split"]),
              "text": text_definition(captured["text"])}
    bodies.update({name: library.node_definition(captured["library"], operation)
                   for name, operation in (("select", "select"),
                                            ("encode", "encode_json"))})
    definitions = {name: put(runtime, body) for name, body in bodies.items()}
    nodes = edit(runtime, root, [
        add("source", definitions["text"], state={"text": URL}),
        add("split", definitions["split"]),
        add("select", definitions["select"], {"path": json_value(["query"])}),
        add("encode", definitions["encode"]),
        connect("source", "split"), connect("split", "select"), connect("select", "encode"),
    ])
    return nodes, definitions, captured


def test_declaration_is_detached_and_matches_existing_ports(tmp_path, installed_candidate):
    with open_workspace(tmp_path) as runtime:
        assert runtime.describe()["artifact_sha256"] == installed_candidate
        root = command(runtime, "composition.create", {"name": "Declaration"})["refs"]["composition"]
        code = retained_code(runtime, root, parts)
        before = deepcopy(code)
        body = parts.url_parts_definition(code)
        assert body["ports"][0] == library.node_definition(code, "decode_json")["ports"][0]
        assert body["ports"][-1] == library.node_definition(code, "decode_json")["ports"][-1]
        assert body["ports"][1] == {"id": "run", "direction": "in", "type": {"type": "null"},
                                    "cardinality": "one", "mode": "action"}
        assert body["state"] == {"schema": {"type": "object", "additionalProperties": False}, "initial": {}}
        assert body["defaults"] == {}
        assert body["execution"] == {"behavior": "pure", "effects": []}
        assert body["implementation"] == {"kind": "python", "code": {**before, "entrypoint": "execute_split"}}
        put(runtime, body)
        body["implementation"]["code"]["source"]["object"] = "changed"
        body["ports"][0]["type"]["properties"]["kind"]["const"] = "changed"
        assert code == before
        assert parts.url_parts_definition(code)["ports"][0]["type"]["properties"]["kind"]["const"] == "text"
        assert execution_count(runtime) == 0


def test_installed_graph_retains_parts_revisions_replay_and_edits(tmp_path, installed_candidate):
    workspace = tmp_path / "workspace"
    snapshots = []
    with open_workspace(workspace) as runtime, observed_execution() as (events, calls):
        assert runtime.describe()["artifact_sha256"] == installed_candidate
        nodes, definitions, captured = publish_graph(runtime)
        assert execution_count(runtime) == 0
        before = database_image(runtime)
        assert evaluate(runtime, nodes["split"])["value"] == json_value(PARTS)
        assert evaluate(runtime, nodes["encode"])["value"] == text_value('"q=x&q=y"')
        assert database_image(runtime) == before
        original_state = runtime.inspect(nodes["source"])["body"]["state_revision"]
        expected_sources = [{"kind": "state", "ref": nodes["source"], "revision": original_state},
                            {"kind": "definition", **definitions["text"]}]
        for node, expected in (("split", json_value(PARTS)), ("encode", text_value('"q=x&q=y"'))):
            args = submission(runtime, nodes[node])
            receipt = command(runtime, "execution.submit", args, "capture-" + node)
            execution = runtime.inspect(receipt["refs"]["execution"])["body"]
            saved = runtime.read(output_request(receipt))
            assert execution["status"] == "succeeded"
            assert execution["definition"] == definitions[node]
            assert saved["value"] == expected
            assert execution["outputs"] == {"value": saved}
            if node == "split":
                digest = hashlib.sha256(URL.encode("utf-8")).hexdigest()
                capture_source = execution["inputs"]["input"]["sources"][-1]
                assert capture_source == {"kind": "capture", "ref": capture_source["ref"],
                    "revision": digest, "sha256": digest, "encoding": "utf-8"}
                assert runtime.read({"kind": "capture", "capture": capture_source["ref"]}) == {
                    "value": text_value(URL), "sources": [capture_source]}
                assert execution["inputs"] == {"input": {"value": text_value(URL),
                    "sources": [*expected_sources, capture_source]}}
                assert saved["sources"] == [*expected_sources, capture_source,
                                            {"kind": "definition", **definitions["split"]}]
            closure = runtime.inspect(execution["closure"])["body"]
            assert closure["nodes"][nodes["split"]["object"]]["definition"] == runtime.inspect(definitions["split"]["ref"])["body"]
            snapshots.append((args, "capture-" + node, receipt, execution, saved))
        assert execution_count(runtime) == 2
        # Verify stored code bytes and artifact pins independently through SQLite.
        with closing(sqlite3.connect(runtime.workspace.database)) as database:
            for name, module in (("split", parts), ("library", library), ("text", text_module)):
                code = captured[name]
                assert database.execute("SELECT * FROM code WHERE sha256=? AND artifact=?",
                    (code["sha256"], installed_candidate)).fetchone() == (
                        code["sha256"], installed_candidate, Path(module.__file__).read_bytes())
        command(runtime, "state.compare_set", {"instance": nodes["source"],
            "expected_revision": original_state, "value": {"text": "../notes?x=1#n"}})
        assert evaluate(runtime, nodes["split"])["value"] == json_value(RELATIVE)
        assert evaluate(runtime, nodes["encode"])["value"] == text_value('"x=1"')
        assert execution_count(runtime) == 2
        fresh = command(runtime, "execution.submit", submission(runtime, nodes["split"]), "fresh")
        assert runtime.read(output_request(fresh))["value"] == json_value(RELATIVE)
        fresh_execution = runtime.inspect(fresh["refs"]["execution"])["body"]
        fresh_state = runtime.inspect(nodes["source"])["body"]["state_revision"]
        assert fresh_state != original_state
        assert fresh_execution["inputs"]["input"]["value"] == text_value("../notes?x=1#n")
        assert {"kind": "state", "ref": nodes["source"], "revision": fresh_state} in fresh_execution["inputs"]["input"]["sources"]
        assert execution_count(runtime) == 3
        assert "split_url" in calls
        assert events == []
        saved_database = database_image(runtime)
        source_captures = {name: runtime.read({"kind": "capture", "capture": code["source"]})
                           for name, code in captured.items()}
    with open_workspace(workspace) as runtime, observed_execution() as (events, calls):
        assert database_image(runtime) == saved_database
        for args, identity, receipt, execution, saved in snapshots:
            assert command(runtime, "execution.submit", args, identity) == receipt
            assert runtime.inspect(receipt["refs"]["execution"])["body"] == execution
            assert runtime.read(output_request(receipt)) == saved
        assert runtime.read(output_request(fresh))["value"] == json_value(RELATIVE)
        for name, code in captured.items():
            assert runtime.read({"kind": "capture", "capture": code["source"]}) == source_captures[name]
        assert events == calls == []
        assert database_image(runtime) == saved_database


def test_semantic_failure_is_retained_and_fresh_correction_recovers(tmp_path):
    with open_workspace(tmp_path) as runtime:
        nodes, definitions, captured = publish_graph(runtime)
        args = submission(runtime, nodes["split"], {"input": text_value("https://private-payload/ bad")})
        receipt = command(runtime, "execution.submit", args, "failed")
        failed = runtime.inspect(receipt["refs"]["execution"])["body"]
        assert failed["status"] == "failed"
        assert failed["outputs"] is None
        assert failed["inputs"]["input"]["value"] == text_value("https://private-payload/ bad")
        assert failed["error"] == {"code": "invalid_command", "message": MESSAGE, "refs": [], "evidence": []}
        assert runtime.read(output_request(receipt))["error"]["code"] == "execution_unsuccessful"
        corrected_args = submission(runtime, nodes["split"], {"input": text_value(URL)})
        conflict = runtime.invoke({"id": "failed", "op": "execution.submit", "args": corrected_args})
        assert conflict["error"]["code"] == "command_conflict"
        corrected = command(runtime, "execution.submit", corrected_args, "corrected")
        assert runtime.read(output_request(corrected))["value"] == json_value(PARTS)
        assert runtime.inspect(receipt["refs"]["execution"])["body"] == failed
        assert execution_count(runtime) == 2
        saved_database = database_image(runtime)
    with open_workspace(tmp_path) as runtime, observed_execution() as (events, calls):
        assert command(runtime, "execution.submit", args, "failed") == receipt
        assert runtime.inspect(receipt["refs"]["execution"])["body"] == failed
        assert runtime.read(output_request(corrected))["value"] == json_value(PARTS)
        assert events == calls == []
        assert database_image(runtime) == saved_database


def test_pre_admission_refusals_create_no_occurrence(tmp_path):
    with open_workspace(tmp_path) as runtime:
        root = command(runtime, "composition.create", {"name": "Refusals"})["refs"]["composition"]
        code = retained_code(runtime, root, parts)
        definition = put(runtime, parts.url_parts_definition(code))
        nodes = edit(runtime, root, [add("split", definition)])
        for identity, inputs, error in (("missing", {}, "missing_port"),
                                       ("tag", {"input": json_value(URL)}, "invalid_command")):
            receipt = runtime.invoke({"id": identity, "op": "execution.submit",
                "args": submission(runtime, nodes["split"], inputs)})
            assert receipt["disposition"] == "rejected"
            assert receipt["error"]["code"] == error
            assert receipt["refs"] == {}
            assert execution_count(runtime) == 0
        for field, error in (("sha256", "integrity_error"), ("artifact_sha256", "invalid_version")):
            bad_code = {**code, field: "0" * 64}
            receipt = runtime.invoke({"id": field, "op": "definition.put",
                "args": {"body": parts.url_parts_definition(bad_code)}})
            assert receipt["disposition"] == "rejected"
            assert receipt["error"]["code"] == error
            assert execution_count(runtime) == 0
