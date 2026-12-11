"""Literal query oracles and installed retained workflows on real SQLite/FileStore."""

from contextlib import closing, contextmanager
import hashlib
import importlib.metadata
import json
import os
from pathlib import Path
import sqlite3
import sys
from urllib.parse import parse_qsl, unquote, urlsplit

import pytest

from plaina.api import ApiError
from plaina.definitions import text_definition
import plaina.node_library as library
import plaina.text as text_module
import plaina.url_query as query
from plaina.runtime import open_workspace
from plaina.sources import FileStore

# Only graph-command conveniences are shared; these keep the actual public
# Runtime and persistence boundaries, and the existing suite stays unedited.
from test_node_library import (
    add, command, connect, edit, evaluate, json_value, output_request, put,
    submission, text_value,
)


PAIRS = [
    ["tag", "a b"], ["tag", "c+d"], ["", ""], ["slash", "a/b"],
    ["escape", "%2f%20"], ["&=?#", ";:@$,[]!"], ["nul", "\x00"],
    ["lines", "\r\n"], ["unicode", "\U0001f680e\u0301\u00e9"],
    ["literal", "AZaz09-._~"],
]
QUERY = (
    "tag=a%20b&tag=c%2Bd&=&slash=a%2Fb&escape=%252f%2520&"
    "%26%3D%3F%23=%3B%3A%40%24%2C%5B%5D%21&nul=%00&lines=%0D%0A&"
    "unicode=%F0%9F%9A%80e%CC%81%C3%A9&literal=AZaz09-._~"
)
URL = (
    "https://example.invalid/search?tag=a%20b&tag=c%2Bd&=&slash=a%2Fb&"
    "escape=%252f%2520&%26%3D%3F%23=%3B%3A%40%24%2C%5B%5D%21&"
    "nul=%00&lines=%0D%0A&unicode=%F0%9F%9A%80e%CC%81%C3%A9&literal=AZaz09-._~"
)
URL_BYTES = (
    b"https://example.invalid/search?tag=a%20b&tag=c%2Bd&=&slash=a%2Fb&"
    b"escape=%252f%2520&%26%3D%3F%23=%3B%3A%40%24%2C%5B%5D%21&"
    b"nul=%00&lines=%0D%0A&unicode=%F0%9F%9A%80e%CC%81%C3%A9&literal=AZaz09-._~"
)


def rejected(code, function, *args):
    with pytest.raises(ApiError) as caught:
        function(*args)
    assert caught.value.error == {"code": code, "message": "URL query rejected: " + code,
                                  "refs": [], "evidence": []}


@pytest.mark.parametrize("pairs,expected", [
    (PAIRS, QUERY), ([], ""), ([["", ""]], "="),
    ([["tag", "a b"], ["tag", "c+d"], ["", ""], ["slash", "a/b"]],
     "tag=a%20b&tag=c%2Bd&=&slash=a%2Fb"),
    ([["x", "\u00e9"], ["x", "e\u0301"], ["x", "%C3%A9"]],
     "x=%C3%A9&x=e%CC%81&x=%25C3%25A9"),
])
def test_literal_vectors(pairs, expected):
    before = json.loads(json.dumps(pairs))
    assert query.encode_query(pairs) == expected
    assert [list(pair) for pair in parse_qsl(expected, keep_blank_values=True,
                                           encoding="utf-8", errors="strict")] == pairs
    assert pairs == before


class ListSubclass(list):
    pass


class StringSubclass(str):
    pass


@pytest.mark.parametrize("pairs", [
    None, False, 0, "", {}, (), iter([]), ListSubclass(),
    [()], [("a", "b")], [ListSubclass(["a", "b"])], [[]], [["a"]], [["a", "b", "c"]],
    [["", ""], ["a", None]], [["a", 0]], [[True, "b"]], [["a", []]],
    [["a", {}]], [[b"a", "b"]], [[StringSubclass("a"), "b"]],
    [["a", StringSubclass("b")]],
])
def test_shapes_are_rejected_without_coercion_or_empty_fallback(pairs):
    rejected("invalid_command", query.encode_query, pairs)


@pytest.mark.parametrize("member", ["\ud800", "\udfff", "\ud83d\ude80"])
@pytest.mark.parametrize("position", [0, 1])
def test_later_invalid_unicode_is_rejected(member, position):
    row = ["private-payload", ""]
    row[position] = member
    rejected("invalid_utf8", query.encode_query, [["", ""], row])


def test_pair_count_input_codec_and_expanded_output_budgets():
    assert query.encode_query([["", ""]] * 1024) == "=&" * 1023 + "="
    rejected("size_limit", query.encode_query, [["", ""]] * 1025)
    rejected("size_limit", query.encode_query, [["", "a" * 65536]])
    rejected("size_limit", query.encode_query, [["", "\x00" * 11000]])  # JSON escaping
    rejected("size_limit", query.encode_query, [["", "\U0001f680" * 6000]])  # UTF-8 expansion
    rejected("size_limit", query.encode_query, [["", "/" * 21846]])
    # Independently written complete tagged Text envelope costs 26 ASCII bytes.
    assert len(b'{"kind":"text","value":""}') == 26
    assert query.encode_query([["", "a" * 65509]]) == "=" + "a" * 65509
    rejected("size_limit", query.encode_query, [["", "a" * 65510]])
    # Separator growth crosses the inclusive envelope boundary by one byte.
    assert query.encode_query([["", "/" * 21835], ["", "aa"]]) == "=" + "%2F" * 21835 + "&=aa"
    rejected("size_limit", query.encode_query, [["", "/" * 21835], ["", "aaa"]])


def test_detach_and_validate_all_pairs_before_calling_codec(monkeypatch):
    original = [["", ""], ["name", "value"]]
    seen = []
    real_urlencode = query.urlencode

    def boundary(pairs, **kwargs):
        assert pairs == [("", ""), ("name", "value")]
        assert pairs is not original and pairs[1] is not original[1]
        assert kwargs == {"doseq": False, "safe": "", "encoding": "utf-8",
                          "errors": "strict", "quote_via": query.quote}
        original[1][1] = "edited after capture"
        seen.append(pairs)
        return real_urlencode(pairs, **kwargs)

    monkeypatch.setattr(query, "urlencode", boundary)
    assert query.encode_query(original) == "=&name=value"
    assert seen == [[("", ""), ("name", "value")]]
    seen.clear()
    rejected("invalid_command", query.encode_query, [["", ""], ["x", []]])
    rejected("invalid_utf8", query.encode_query, [["", ""], ["x", "\ud800"]])
    rejected("size_limit", query.encode_query, [["", "/" * 22000]])
    assert seen == []


@pytest.mark.parametrize("inputs", [{}, {"input": None}, {"input": {"value": text_value("x")}},
                                      {"input": {"value": {"kind": "json"}}}])
def test_direct_leaf_rejects_missing_or_wrong_tag(inputs):
    rejected("invalid_command", query.execute_encode, None, inputs)


@pytest.fixture(scope="module")
def installed_candidate():
    candidate = Path(__file__).resolve().parents[1]
    receipt = json.loads(importlib.metadata.distribution("plaina").read_text("direct_url.json"))
    location = urlsplit(receipt["url"])
    assert location.scheme == "file"
    wheel_path = unquote(location.path)
    wheel = Path(wheel_path.lstrip("/") if os.name == "nt" else wheel_path)
    wheel_digest = hashlib.sha256(wheel.read_bytes()).hexdigest()
    assert receipt["archive_info"]["hashes"]["sha256"] == wheel_digest
    for module in (query, library, text_module):
        installed = Path(module.__file__).resolve()
        source = candidate / "src" / "plaina" / installed.name
        assert installed != source
        assert installed.read_bytes() == source.read_bytes()
    return wheel_digest


def retained_code(runtime, module):
    assert isinstance(runtime.sources, FileStore)
    source = Path(module.__file__).read_bytes()
    artifact = runtime.describe()["artifact_sha256"]
    assert artifact is not None
    capture = runtime.sources.retain(source)
    assert runtime.read({"kind": "capture", "capture": capture})["value"] == text_value(source.decode("utf-8"))
    return {"source": capture, "sha256": hashlib.sha256(source).hexdigest(),
            "artifact_sha256": artifact, "entrypoint": "unused"}


def sqlite_rows(runtime, *, executions_only=False):
    with closing(sqlite3.connect(runtime.workspace.database)) as database:
        if executions_only:
            return {
                "objects": database.execute("SELECT * FROM objects WHERE kind='execution' ORDER BY id").fetchall(),
                "executions": database.execute("SELECT * FROM executions ORDER BY id").fetchall(),
                "revisions": database.execute("SELECT * FROM revisions WHERE kind='execution' ORDER BY object_id,revision").fetchall(),
            }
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
            path = os.path.normcase(os.fsdecode(args[0]))
            if path in sink_names:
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
                                or frame.f_code.co_name == "encode_query"):
            calls.append(frame.f_code.co_name)

    sys.setprofile(profile)
    try:
        yield calls
    finally:
        sys.setprofile(previous)


def publish_graph(runtime, sink_paths, document):
    captured = {name: retained_code(runtime, module) for name, module in
                (("query", query), ("library", library), ("text", text_module))}
    bodies = {
        "query": query.query_definition(captured["query"]),
        "decode": library.node_definition(captured["library"], "decode_json"),
        "bytes": library.node_definition(captured["library"], "encode_text"),
        "text": text_definition(captured["text"]),
        "join": text_definition(captured["text"], "join"),
    }
    # Real append-capable consumer, retained source, never deliberately activated.
    sink_source = b'''from pathlib import Path
def execute(context, inputs):
    path = context.runtime.inspect(context.instance)["body"]["settings"]["path"]
    with Path(path).open("ab") as stream:
        stream.write(inputs["input"]["value"]["value"].encode("utf-8"))
    return {"value": inputs["input"]}
'''
    sink = query.query_definition(captured["query"])
    sink["ports"][0]["type"] = bodies["query"]["ports"][-1]["type"]
    sink["execution"] = {"behavior": "explicit", "effects": ["local_commit"]}
    sink["implementation"]["code"].update(source=runtime.sources.retain(sink_source),
        sha256=hashlib.sha256(sink_source).hexdigest(), entrypoint="execute")
    captured["sink"] = sink["implementation"]["code"]
    bodies["sink"] = sink
    definitions = {name: put(runtime, body) for name, body in bodies.items()}
    root = command(runtime, "composition.create", {"name": "Request text"})["refs"]["composition"]
    nodes = edit(runtime, root, [
        add("producer", definitions["text"], state={"text": document}),
        add("prefix", definitions["text"], state={"text": "https://example.invalid/search?"}),
        add("decode", definitions["decode"]), add("query", definitions["query"]),
        add("join", definitions["join"]), add("bytes", definitions["bytes"]),
        add("source_sink", definitions["sink"], {"path": str(sink_paths[0])}),
        add("value_sink", definitions["sink"], {"path": str(sink_paths[1])}),
        connect("producer", "decode"), connect("decode", "query"),
        # Insert in reverse order to exercise the actual ordered many boundary.
        connect("query", "join", "parts", 20), connect("prefix", "join", "parts", 10),
        connect("join", "bytes"), connect("producer", "source_sink"),
        connect("query", "value_sink"),
    ])
    return nodes, definitions, captured


def test_declaration_detaches_code_and_matches_existing_ports(tmp_path, installed_candidate):
    with open_workspace(tmp_path) as runtime:
        assert runtime.describe()["artifact_sha256"] == installed_candidate
        code = retained_code(runtime, query)
        original = json.loads(json.dumps(code))
        body = query.query_definition(code)
        assert body["ports"][0] == library.node_definition(code, "encode_json")["ports"][0]
        assert body["ports"][-1] == library.node_definition(code, "encode_json")["ports"][-1]
        assert body["ports"][-1] == text_definition(code)["ports"][0]
        assert body["ports"][1] == {"id": "run", "direction": "in", "mode": "action",
                                    "cardinality": "one", "type": {"type": "null"}}
        assert body["defaults"] == {}
        assert body["state"] == {"schema": {"type": "object", "additionalProperties": False}, "initial": {}}
        assert body["execution"] == {"behavior": "pure", "effects": []}
        assert body["implementation"] == {"kind": "python", "code": {**original, "entrypoint": "execute_encode"}}
        body["ports"][0]["type"]["properties"]["kind"]["const"] = "changed"
        body["implementation"]["code"]["source"]["object"] = "changed"
        assert code == original
        assert query.query_definition(code)["ports"][0]["type"]["properties"]["kind"]["const"] == "json"


@pytest.mark.parametrize("pairs,query_text,url,octets", [
    (PAIRS, QUERY, URL, URL_BYTES),
    ([], "", "https://example.invalid/search?", b"https://example.invalid/search?"),
    ([["", ""]], "=", "https://example.invalid/search?=", b"https://example.invalid/search?="),
])
def test_installed_composition_capture_edit_replay_and_reopen(
        tmp_path, installed_candidate, pairs, query_text, url, octets):
    workspace = tmp_path / "workspace"
    sink_paths = [tmp_path / "source-sink.txt", tmp_path / "value-sink.txt"]
    for path in sink_paths:
        path.write_bytes(b"untouched\x00\r\n")
    document = json.dumps(pairs, ensure_ascii=False)  # Text contains literal JSON, not an encoded query.
    snapshots = []
    with open_workspace(workspace) as runtime:
        assert runtime.describe()["artifact_sha256"] == installed_candidate
        empty = sqlite_rows(runtime, executions_only=True)
        with observed_boundaries(sink_paths) as effects:
            nodes, definitions, captured = publish_graph(runtime, sink_paths, document)
            assert sqlite_rows(runtime, executions_only=True) == empty
            before = sqlite_rows(runtime)
            for _ in range(3):
                assert evaluate(runtime, nodes["query"])["value"] == text_value(query_text)
                assert evaluate(runtime, nodes["join"])["value"] == text_value(url)
                assert evaluate(runtime, nodes["bytes"])["value"] == json_value(list(octets))
            assert sqlite_rows(runtime) == before
            original_state = runtime.inspect(nodes["producer"])["body"]["state_revision"]
            prefix_state = runtime.inspect(nodes["prefix"])["body"]["state_revision"]
            producer_source = {"kind": "state", "ref": nodes["producer"], "revision": original_state}
            decoded_sources = [producer_source, {"kind": "definition", **definitions["text"]},
                               {"kind": "definition", **definitions["decode"]}]
            joined_input_sources = [
                {"kind": "state", "ref": nodes["prefix"], "revision": prefix_state},
                {"kind": "definition", **definitions["text"]}, producer_source,
                {"kind": "definition", **definitions["decode"]},
                {"kind": "definition", **definitions["query"]}]
            consumed = {
                "query": {"input": {"value": json_value(pairs), "sources": decoded_sources}},
                "join": {"parts": {"value": json_value([
                    text_value("https://example.invalid/search?"), text_value(query_text)]),
                    "sources": joined_input_sources}},
                "bytes": {"input": {"value": text_value(url), "sources": [
                    *joined_input_sources, {"kind": "definition", **definitions["join"]}]}},
            }
            # Each deliberate run creates only its own occurrence; attached
            # value consumers and source/value sinks receive no action.
            for index, (name, expected) in enumerate((
                    ("query", text_value(query_text)), ("join", text_value(url)),
                    ("bytes", json_value(list(octets))))):
                args = submission(runtime, nodes[name])
                with transformation_calls() as calls:
                    receipt = command(runtime, "execution.submit", args, "capture-" + name)
                assert "encode_query" in calls
                execution = runtime.inspect(receipt["refs"]["execution"])["body"]
                assert execution["status"] == "succeeded"
                assert execution["definition"] == definitions[name]
                assert len(sqlite_rows(runtime, executions_only=True)["executions"]) == index + 1
                saved = runtime.read(output_request(receipt))
                input_port = "parts" if name == "join" else "input"
                if name == "bytes":
                    # Runtime additionally retains a consumed Text as bytes.
                    # Only its allocated reference is obtained from the record;
                    # expected content/digest and all other evidence are independent.
                    capture_ref = execution["inputs"]["input"]["sources"][-1]["ref"]
                    digest = hashlib.sha256(octets).hexdigest()
                    value_capture = {"kind": "capture", "ref": capture_ref, "revision": digest,
                                     "sha256": digest, "encoding": "utf-8"}
                    consumed[name]["input"]["sources"].append(value_capture)
                    retained_url = runtime.read({"kind": "capture", "capture": capture_ref})
                    assert retained_url == {"value": text_value(url), "sources": [value_capture]}
                assert execution["inputs"] == consumed[name]
                assert saved == {"value": expected, "sources": [
                    *consumed[name][input_port]["sources"], {"kind": "definition", **definitions[name]}]}
                assert execution["outputs"] == {"value": saved}
                closure = runtime.inspect(execution["closure"])["body"]
                assert closure["nodes"][nodes["query"]["object"]]["definition"] == runtime.inspect(definitions["query"]["ref"])["body"]
                snapshots.append((name, args, receipt, execution, saved))
            source_captures = {name: runtime.read({"kind": "capture", "capture": item["source"]})
                               for name, item in captured.items()}
            with closing(sqlite3.connect(runtime.workspace.database)) as database:
                for item in captured.values():
                    row = database.execute("SELECT * FROM code WHERE sha256=? AND artifact=?",
                                           (item["sha256"], installed_candidate)).fetchone()
                    source = runtime.read({"kind": "capture", "capture": item["source"]})
                    assert row == (item["sha256"], installed_candidate, source["value"]["value"].encode("utf-8"))
            executions = sqlite_rows(runtime, executions_only=True)
            revision = runtime.inspect(nodes["producer"])["body"]["state_revision"]
            command(runtime, "state.compare_set", {"instance": nodes["producer"], "expected_revision": revision,
                                                   "value": {"text": '[["fresh","a+b"]]'}})
            assert evaluate(runtime, nodes["query"])["value"] == text_value("fresh=a%2Bb")
            assert sqlite_rows(runtime, executions_only=True) == executions
            next_receipt = command(runtime, "execution.submit", submission(runtime, nodes["query"]), "fresh-query")
            assert runtime.read(output_request(next_receipt))["value"] == text_value("fresh=a%2Bb")
            fresh_execution = runtime.inspect(next_receipt["refs"]["execution"])["body"]
            assert fresh_execution["status"] == "succeeded"
            assert fresh_execution["inputs"]["input"]["value"] == json_value([["fresh", "a+b"]])
            fresh_state = runtime.inspect(nodes["producer"])["body"]["state_revision"]
            assert fresh_state != revision
            assert {"kind": "state", "ref": nodes["producer"], "revision": fresh_state} in fresh_execution["inputs"]["input"]["sources"]
            assert {"kind": "state", "ref": nodes["producer"], "revision": revision} not in fresh_execution["inputs"]["input"]["sources"]
            assert len(sqlite_rows(runtime, executions_only=True)["executions"]) == 4
            saved_rows = sqlite_rows(runtime)
            for name, args, receipt, execution, saved in snapshots:
                with transformation_calls() as calls:
                    assert command(runtime, "execution.submit", args, "capture-" + name) == receipt
                    assert runtime.read(output_request(receipt)) == saved
                    assert runtime.inspect(receipt["refs"]["execution"])["body"] == execution
                assert calls == []
            assert sqlite_rows(runtime) == saved_rows
            # Returned nested evidence is detached from persisted state.
            detached = runtime.inspect(snapshots[0][2]["refs"]["execution"])["body"]
            if pairs:
                detached["inputs"]["input"]["value"]["value"][0][0] = "changed"
            detached["outputs"]["value"]["sources"][0]["revision"] = "changed"
            assert runtime.inspect(snapshots[0][2]["refs"]["execution"])["body"] == snapshots[0][3]
            assert effects == []
        assert all(path.read_bytes() == b"untouched\x00\r\n" for path in sink_paths)
    with open_workspace(workspace) as runtime:
        assert sqlite_rows(runtime) == saved_rows
        with observed_boundaries(sink_paths) as effects, transformation_calls() as calls:
            for name, args, receipt, execution, saved in snapshots:
                assert runtime.read(output_request(receipt)) == saved
                assert runtime.inspect(receipt["refs"]["execution"])["body"] == execution
                assert command(runtime, "execution.submit", args, "capture-" + name) == receipt
            assert runtime.read(output_request(next_receipt))["value"] == text_value("fresh=a%2Bb")
            assert calls == []
            assert effects == []
        assert sqlite_rows(runtime) == saved_rows
        for name, item in captured.items():
            assert runtime.read({"kind": "capture", "capture": item["source"]}) == source_captures[name]
        assert runtime.read({"kind": "capture", "capture": capture_ref}) == retained_url
        conflict = runtime.invoke({"id": "capture-query", "op": "execution.submit",
                                   "args": submission(runtime, nodes["query"], {"input": json_value([])})})
        assert conflict["error"]["code"] == "command_conflict"
        assert len(sqlite_rows(runtime, executions_only=True)["executions"]) == 4
        assert evaluate(runtime, nodes["query"])["value"] == text_value("fresh=a%2Bb")
    assert all(path.read_bytes() == b"untouched\x00\r\n" for path in sink_paths)


@pytest.mark.parametrize("settings,overrides,error", [
    ({}, {}, "missing_port"),
    ({"input": text_value("private-payload")}, {}, "invalid_result"),
    ({}, {"input": text_value("private-payload")}, "invalid_command"),
    ({}, {"input": json_value("\ud800")}, "invalid_utf8"),
])
def test_real_admission_refusal_creates_no_occurrence(tmp_path, installed_candidate, settings, overrides, error):
    with open_workspace(tmp_path) as runtime:
        definition = put(runtime, query.query_definition(retained_code(runtime, query)))
        root = command(runtime, "composition.create", {"name": "Refusal"})["refs"]["composition"]
        node = edit(runtime, root, [add("query", definition, settings)])["query"]
        before = sqlite_rows(runtime, executions_only=True)
        refused = runtime.invoke({"id": "refused", "op": "execution.submit",
                                  "args": submission(runtime, node, overrides)})
        assert refused["disposition"] == "rejected"
        assert refused["error"]["code"] == error
        assert refused["refs"] == {}
        assert "private-payload" not in str(refused)
        assert sqlite_rows(runtime, executions_only=True) == before


@pytest.mark.parametrize("payload,error", [
    ([["", ""], ["private-payload", []]], "invalid_command"),
    ([["private-payload", None]], "invalid_command"),
    ([["", "/" * 22000]], "size_limit"),
    ([["", ""]] * 1025, "size_limit"),
])
def test_accepted_leaf_failures_retain_evidence_and_require_fresh_correction(
        tmp_path, installed_candidate, payload, error):
    workspace = tmp_path / "workspace"
    sinks = [tmp_path / "source.txt", tmp_path / "value.txt"]
    with open_workspace(workspace) as runtime:
        nodes, definitions, captured = publish_graph(runtime, sinks, '[]')
        # The generic tagged JSON port admits this payload. No narrower schema
        # is bypassed to manufacture a failure inside execute_encode.
        args = submission(runtime, nodes["query"], {"input": json_value(payload)})
        with observed_boundaries(sinks) as effects:
            receipt = command(runtime, "execution.submit", args, "failed")
            assert receipt["disposition"] == "accepted"
            failed = runtime.inspect(receipt["refs"]["execution"])["body"]
            assert failed["status"] == "failed"
            assert failed["outputs"] is None
            assert failed["inputs"]["input"]["value"] == json_value(payload)
            assert failed["error"] == {"code": error, "message": "URL query rejected: " + error,
                                       "refs": [], "evidence": []}
            assert runtime.read(output_request(receipt))["error"]["code"] == "execution_unsuccessful"
            assert "private-payload" not in str(failed["error"])
            corrected_args = submission(runtime, nodes["query"], {"input": json_value([["ok", "a b"]])})
            conflict = runtime.invoke({"id": "failed", "op": "execution.submit", "args": corrected_args})
            assert conflict["error"]["code"] == "command_conflict"
            corrected = command(runtime, "execution.submit", corrected_args, "corrected")
            assert runtime.inspect(corrected["refs"]["execution"])["body"]["status"] == "succeeded"
            assert runtime.read(output_request(corrected))["value"] == text_value("ok=a%20b")
            assert runtime.inspect(receipt["refs"]["execution"])["body"] == failed
            assert len(sqlite_rows(runtime, executions_only=True)["executions"]) == 2
            assert effects == []
    with open_workspace(workspace) as runtime:
        before = sqlite_rows(runtime)
        with transformation_calls() as calls:
            assert command(runtime, "execution.submit", args, "failed") == receipt
            assert runtime.inspect(receipt["refs"]["execution"])["body"] == failed
            assert runtime.read(output_request(corrected))["value"] == text_value("ok=a%20b")
            assert runtime.read(output_request(receipt))["error"]["code"] == "execution_unsuccessful"
        assert calls == []
        assert sqlite_rows(runtime) == before
    assert all(not path.exists() for path in sinks)


@pytest.mark.parametrize("field,error", [("sha256", "integrity_error"), ("artifact_sha256", "invalid_version")])
def test_real_source_digest_and_artifact_refusal(tmp_path, installed_candidate, field, error):
    with open_workspace(tmp_path) as runtime:
        code = retained_code(runtime, query)
        code[field] = "0" * 64
        receipt = runtime.invoke({"id": "bad-code", "op": "definition.put",
                                  "args": {"body": query.query_definition(code)}})
        assert receipt["disposition"] == "rejected"
        assert receipt["error"]["code"] == error
        with closing(sqlite3.connect(runtime.workspace.database)) as database:
            assert database.execute("SELECT * FROM code").fetchall() == []
            assert database.execute("SELECT * FROM objects WHERE kind='definition'").fetchall() == []
