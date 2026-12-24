"""Behavioral checks for historical Python source inspection."""

import hashlib
from pathlib import Path

import pytest

from plaina.api import ApiError
from plaina.occurrence_source import execute_occurrence_source, occurrence_source_definition
from plaina.runtime import open_workspace
from plaina.text_matches import matches_definition
from test_runtime import JSON, add, command, definition, edit, page, port, put, submit


REPORT_V1 = "# report-v1\ndef execute(context, inputs):\n    return {\"value\": {\"kind\": \"text\", \"value\": \"v1\"}}\n"
REPORT_V2 = REPORT_V1.replace("v1", "v2")
PREFIX = "# pr\u00e9fix \u00e7\n"


def selected_leaf(runtime, root, source, *, name):
    whole = PREFIX + source + "# suffix\n"
    file_ref = command(runtime, "file.create", {"owner": root, "relative_path": name,
        "content": whole, "encoding": "utf-8", "immutable": True})["refs"]["file"]
    selection = {"start": len(PREFIX), "end": len(PREFIX) + len(source)}
    capture = command(runtime, "source.capture", {"file": file_ref, "selection": selection})["refs"]["capture"]
    body = {"ports": [port("run", "in", action=True), port("value")], "defaults": {},
        "state": {"schema": {"type": "object", "additionalProperties": False}, "initial": {}},
        "execution": {"behavior": "explicit", "effects": ["local_read"]},
        "implementation": {"kind": "python", "code": {
            "source": capture, "sha256": hashlib.sha256(source.encode()).hexdigest(),
            "entrypoint": "execute", "artifact_sha256": runtime.describe()["artifact_sha256"] or "a" * 64}}}
    return put(runtime, body), capture, selection, whole


def reader_graph(runtime, root, execution, node):
    producer_source = "def execute(context, inputs):\n    return {\"value\": {\"kind\": \"json\", \"value\": context.runtime.inspect(context.instance)[\"body\"][\"settings\"][\"request\"]}}\n"
    producer = definition(runtime, runtime.sources, producer_source, [port("value", schema=JSON)])
    reader_bytes = Path(__import__("plaina.occurrence_source", fromlist=["x"]).__file__).read_bytes()
    capture = runtime.sources.retain(reader_bytes)
    code = {"source": capture, "sha256": hashlib.sha256(reader_bytes).hexdigest(),
            "entrypoint": "execute_occurrence_source", "artifact_sha256": runtime.describe()["artifact_sha256"] or "a" * 64}
    reader = put(runtime, occurrence_source_definition(code))
    matches_bytes = Path(__import__("plaina.text_matches", fromlist=["x"]).__file__).read_bytes()
    matches_capture = runtime.sources.retain(matches_bytes)
    matches_code = {"source": matches_capture, "sha256": hashlib.sha256(matches_bytes).hexdigest(),
            "entrypoint": "execute_matches", "artifact_sha256": runtime.describe()["artifact_sha256"] or "a" * 64}
    matcher = put(runtime, matches_definition(matches_code))
    text_leaf = definition(runtime, runtime.sources,
        "def execute(context, inputs):\n    return {\"value\": {\"value\": {\"kind\": \"text\", \"value\": context.runtime.inspect(context.instance)[\"body\"][\"settings\"][\"value\"]}, \"sources\": []}}\n",
        [port("value", schema=JSON_TAG_TEXT)])
    count = definition(runtime, runtime.sources,
        "def execute(context, inputs):\n    return {\"value\": {\"kind\": \"json\", \"value\": 2}}\n",
        [port("value", schema={"type": "object", "required": ["kind", "value"], "additionalProperties": False,
              "properties": {"kind": {"const": "json"}, "value": {"type": "integer", "minimum": 1, "maximum": 1024}}})])
    refs = edit(runtime, root, [
        add("request", producer, {"request": {"execution": execution, "node": node}}),
        add("reader", reader),
        {"kind": "connect", "binding": {"source": {"child": "request", "port": "value"},
            "target": {"child": "reader", "port": "request"}, "order": 0, "read": "current"}},
        add("needle", text_leaf, {"value": "# report-v1"}),
        add("count", count),
        add("matches", matcher),
        {"kind": "connect", "binding": {"source": {"child": "reader", "port": "text"},
            "target": {"child": "matches", "port": "input"}, "order": 0, "read": "current"}},
        {"kind": "connect", "binding": {"source": {"child": "needle", "port": "value"},
            "target": {"child": "matches", "port": "needle"}, "order": 0, "read": "current"}},
        {"kind": "connect", "binding": {"source": {"child": "count", "port": "value"},
            "target": {"child": "matches", "port": "max_matches"}, "order": 0, "read": "current"}},
    ])
    return refs["refs"]["reader"], refs["refs"]["matches"]


JSON_TAG_TEXT = {"type": "object", "required": ["kind", "value"], "additionalProperties": False,
                 "properties": {"kind": {"const": "text"}, "value": {"type": "string"}}}


def test_find_past_preparation_source(tmp_path):
    workspace = tmp_path / "workspace"
    with open_workspace(workspace) as runtime:
        root = page(runtime)
        original, capture, selection, whole = selected_leaf(runtime, root, REPORT_V1, name="prepare.py")
        leaf = edit(runtime, root, [add("prepare", original)])["refs"]["prepare"]
        receipt = submit(runtime, leaf, "prepare-v1")
        execution = runtime.inspect(receipt["refs"]["execution"])["body"]
        replacement, _, _, _ = selected_leaf(runtime, root, REPORT_V2, name="replacement.py")
        edit(runtime, root, [{"kind": "adopt", "child": "prepare", "definition": replacement}])
        reader, matcher_ref = reader_graph(runtime, root, receipt["refs"]["execution"], leaf)
        observed = runtime.evaluate({"node": reader, "port": "text"})
        identity = runtime.evaluate({"node": reader, "port": "identity"})
        assert observed["value"]["value"] == REPORT_V1
        assert observed["value"]["value"].startswith("# report-v1")
        assert observed["sources"][0]["ref"] == capture
        assert observed["sources"][0]["selection"] == selection
        assert observed["sources"][1] == {"kind": "definition", "ref": original["ref"],
                                             "revision": original["revision"]}
        assert hashlib.sha256(observed["value"]["value"].encode()).hexdigest() == \
            identity["value"]["value"]["code"]["sha256"]
        assert identity["value"]["value"]["definition"] == original
        assert identity["value"]["value"]["code"] == runtime.inspect(original["ref"])["body"]["implementation"]["code"]
        independent_file_bytes = PREFIX.encode("utf-8") + REPORT_V1.encode("utf-8") + b"# suffix\n"
        assert whole.encode("utf-8") == independent_file_bytes
        assert whole[selection["start"]:selection["end"]] == REPORT_V1
        assert observed["value"]["value"].index("# report-v1") == 0
        assert observed["sources"][0]["sha256"] == hashlib.sha256(independent_file_bytes).hexdigest()
        # The reader's literal text feeds the existing literal match search at
        # max_matches=2 through connected value bindings, with the report leaf
        # selected only once in its saved capture.
        match_view = runtime.evaluate({"node": matcher_ref, "port": "value"})
        assert match_view["value"]["value"] == [{"start": 0, "end": len("# report-v1")}]

    with open_workspace(workspace) as runtime:
        assert runtime.evaluate({"node": reader, "port": "text"})["value"]["value"] == REPORT_V1
        assert runtime.evaluate({"node": reader, "port": "identity"})["value"]["value"] == identity["value"]["value"]


def test_foreign_or_later_placement_is_not_in_closure(tmp_path):
    with open_workspace(tmp_path / "workspace") as runtime:
        root = page(runtime)
        leaf_definition, _, _, _ = selected_leaf(runtime, root, REPORT_V1, name="one.py")
        first = edit(runtime, root, [add("first", leaf_definition)])["refs"]["first"]
        receipt = submit(runtime, first, "first")
        later = edit(runtime, root, [add("later", leaf_definition)])["refs"]["later"]
        context = type("Context", (), {"runtime": runtime})()
        request = {"request": {"value": {"kind": "json", "value": {
            "execution": receipt["refs"]["execution"], "node": later}}, "sources": []}}
        with pytest.raises(ApiError, match="outside this execution closure"):
            execute_occurrence_source(context, request)
        request["request"]["value"]["value"]["node"] = first
        result = execute_occurrence_source(context, request)
        assert result["text"]["value"]["value"] == REPORT_V1





def test_integrity_failure_returns_no_partial_source(tmp_path, monkeypatch):
    with open_workspace(tmp_path / "workspace") as runtime:
        root = page(runtime)
        leaf_definition, _, _, _ = selected_leaf(runtime, root, REPORT_V1, name="integrity.py")
        leaf = edit(runtime, root, [add("leaf", leaf_definition)])["refs"]["leaf"]
        receipt = submit(runtime, leaf, "integrity")
        capture = runtime.inspect(leaf_definition["ref"])["body"]["implementation"]["code"]["source"]
        original_read = runtime.read

        def tampered(request):
            observation = original_read(request)
            if request.get("kind") == "capture" and request.get("capture") == capture:
                observation["value"]["value"] = "# report-tampered"
            return observation

        monkeypatch.setattr(runtime, "read", tampered)
        context = type("Context", (), {"runtime": runtime})()
        request = {"request": {"value": {"kind": "json", "value": {
            "execution": receipt["refs"]["execution"], "node": leaf}}, "sources": []}}
        with pytest.raises(ApiError, match="digest"):
            execute_occurrence_source(context, request)
