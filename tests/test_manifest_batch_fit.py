"""Review a captured request before a gated, explicit batch submission."""

from hashlib import sha256

import pytest

from plaina.api import ApiError
from plaina.capture_nodes import capture_definition
from plaina.definitions import text_definition
from plaina.json_byte_batches import (
    batch_by_bytes, batch_fit, batch_fit_definition, byte_batches_definition, execute_batch_fit,
)
from plaina.node_library import node_definition
from test_capture_nodes import installed_code, json_value
from test_host import api, command, inspect, play, telemetry_path
from test_runtime import EMPTY_STATE, JSON, add, binding, definition, edit, page, port, put
from test_saved_output_schema_wire import recorded_host


MANIFEST = b'["ok","\xc3\xa9\xc3\xa9","\\u0000",1]'
ROWS = ["ok", "éé", "\x00", 1]
SINGLETONS = [b'["ok"]', b'["\xc3\xa9\xc3\xa9"]', b'["\\u0000"]', b'[1]']
PROBLEMS = [{"position": 1, "required_bytes": 8}, {"position": 2, "required_bytes": 10}]


def test_singleton_bytes_include_brackets_escaping_and_duplicates():
    assert [len(value) for value in SINGLETONS] == [6, 8, 10, 3]
    assert batch_fit(ROWS, 2) == [{"position": index, "required_bytes": len(value)}
                                  for index, value in enumerate(SINGLETONS)]
    assert batch_fit(ROWS, 6) == PROBLEMS
    assert batch_fit(ROWS, 10) == batch_fit([], 2) == []
    assert batch_fit(["éé"] * 1024, 7) == [
        {"position": index, "required_bytes": 8} for index in range(1024)]
    with pytest.raises(ApiError) as refused:
        batch_by_bytes(ROWS, 6)
    assert refused.value.error["code"] == "size_limit"


def test_invalid_request_or_aggregate_never_becomes_a_fit_decision():
    for rows, cap, code in [
        (ROWS, True, "invalid_command"), (ROWS, 65537, "invalid_command"),
        (["too long", float("inf")], 2, "invalid_command"),
        (["too long", "\udfff"], 2, "invalid_utf8"),
        ([1] * 1025, 2, "size_limit"), (["x" * 65536], 2, "size_limit"),
    ]:
        with pytest.raises(ApiError) as refused:
            batch_fit(rows, cap)
        assert refused.value.error["code"] == code
    cells = ["x" * 59] * 1023 + ["x" * 34]
    assert batch_fit(cells, 64) == []
    cells[-1] += "x"
    for operation in (batch_by_bytes, batch_fit):
        with pytest.raises(ApiError) as refused:
            operation(cells, 64)
        assert refused.value.error["code"] == "size_limit"
    with pytest.raises(ApiError) as refused:
        execute_batch_fit(None, {"input": {"value": json_value(ROWS)},
                                 "max_bytes": {"value": {"kind": "text", "value": "6"}}})
    assert refused.value.error["code"] == "invalid_command"


def wire_request(server, manifest, deliveries):
    runtime = server.runtime
    root = page(runtime)
    file = command(server, "file.reference", {"owner": root, "path": str(manifest)})["refs"]["file"]
    capture = command(server, "source.capture", {"file": file})["refs"]["capture"]
    library = installed_code(runtime, root, "plaina.node_library")
    batching = installed_code(runtime, root, "plaina.json_byte_batches")
    definitions = {
        "reader": put(runtime, capture_definition(installed_code(runtime, root, "plaina.capture_nodes"), "text")),
        "text": put(runtime, text_definition(installed_code(runtime, root, "plaina.text"))),
        "decode": put(runtime, node_definition(library, "decode_json")),
        "review": put(runtime, batch_fit_definition(batching)),
        "build": put(runtime, byte_batches_definition(batching)),
        "select": put(runtime, node_definition(library, "select")),
    }
    consumer = definition(runtime, runtime.sources, '''
from pathlib import Path
from plaina.serialization import encode_json

def execute(context, inputs):
    path = context.runtime.inspect(context.instance)["body"]["settings"]["path"]
    with Path(path).open("ab") as stream:
        stream.write(encode_json(inputs["input"]["value"]["value"]) + b"\\n")
    return {}
''', [port("run", "in", action=True), port("input", "in", JSON)], "explicit", ["local_commit"])
    children = [
        add("reader", definitions["reader"], {"capture": {"kind": "capture", "value": capture}}),
        add("rows", definitions["decode"]), add("cap", definitions["text"], initial={"text": "6"}),
        add("limit", definitions["decode"]), add("review", definitions["review"]),
        add("build", definitions["build"]), add("select", definitions["select"], {"path": json_value([2])}),
        add("consumer", consumer, {"path": str(deliveries)}),
    ]
    wires = [
        binding(("reader", "value"), ("rows", "input")), binding(("cap", "value"), ("limit", "input")),
        binding(("build", "value"), ("select", "input")), binding(("select", "value"), ("consumer", "input")),
    ]
    for target in ("review", "build"):
        wires.extend([binding(("rows", "value"), (target, "input")),
                      binding(("limit", "value"), (target, "max_bytes"))])
    workflow = put(runtime, {
        "ports": [port("run", "in", action=True)], "defaults": {}, "state": EMPTY_STATE,
        "execution": {"behavior": "explicit", "effects": ["local_read", "local_commit"]},
        "implementation": {"kind": "composition", "exposed": {},
            "children": [entry["child"] for entry in children],
            "bindings": [wire["binding"] for wire in wires],
            "actions": [{"edge": "send", "source": {"child": "$entry", "port": "run"},
                         "target": {"child": "consumer", "port": "run"},
                         "gate": {"source": {"child": "review", "port": "fits"}, "equals": True}}]},
    })
    parent = edit(runtime, root, [add("request", workflow)])["refs"]["request"]
    return parent, inspect(server, parent)["body"]["children"], definitions, capture


def evaluate(server, node, key="value", status=200):
    return api(server, "POST", "/api/evaluate", {"port": {"node": node, "port": key}, "frame": None}, status)


def test_review_oversize_rows_and_reopen(tmp_path, monkeypatch):
    workspace, deliveries = tmp_path / "workspace", tmp_path / "deliveries.jsonl"
    manifest = tmp_path / "manifest.json"
    manifest.write_bytes(MANIFEST)
    with recorded_host(workspace, monkeypatch) as (server, paths):
        parent, nodes, definitions, capture = wire_request(server, manifest, deliveries)
        manifest.unlink()
        digest = sha256(MANIFEST).hexdigest()
        row_sources = [{"kind": "capture", "ref": capture, "revision": digest,
                        "sha256": digest, "encoding": "utf-8"},
                       {"kind": "definition", **definitions["reader"]},
                       {"kind": "definition", **definitions["decode"]}]
        cap_sources = [{"kind": "state", "ref": nodes["cap"], "revision": "s0"},
                       {"kind": "definition", **definitions["text"]}, row_sources[-1]]
        sources = row_sources + cap_sources[:2] + [{"kind": "definition", **definitions["review"]}]
        expected = {"value": json_value(PROBLEMS), "sources": sources}
        assert evaluate(server, nodes["review"]) == expected
        assert evaluate(server, nodes["review"], "fits")["value"]["value"] is False
        assert evaluate(server, nodes["build"], status=413)["error"]["code"] == "size_limit"
        assert api(server, path="/api/telemetry")["executions"] == []
        assert paths.count("/api/command") == 2
        review = play(server, nodes["review"], "retain-review")["refs"]["execution"]
        original = inspect(server, review)["body"]
        assert original["inputs"] == {"input": {"value": json_value(ROWS), "sources": row_sources},
                                      "max_bytes": {"value": json_value(6), "sources": cap_sources}}
        assert original["outputs"]["value"] == expected
        blocked = play(server, parent, "check-gate")["refs"]["execution"]
        assert inspect(server, blocked)["body"]["status"] == "succeeded"
        history = telemetry_path(target=nodes["consumer"])
        assert api(server, path=history)["executions"] == []
        assert not deliveries.exists()

        correction = command(server, "state.compare_set", {"instance": nodes["cap"],
            "expected_revision": "s0", "value": {"text": "10"}})
        assert correction["error"] is None
        current = evaluate(server, nodes["review"], "fits")
        assert current["value"]["value"] is True
        revision = inspect(server, nodes["cap"])["body"]["state_revision"]
        assert revision != "s0"
        assert {"kind": "state", "ref": nodes["cap"], "revision": revision} in current["sources"]
        assert evaluate(server, nodes["review"])["value"] == json_value([])
        assert evaluate(server, nodes["build"])["value"] == json_value([["ok"], ["éé"], ["\x00"], [1]])
        assert not deliveries.exists()
        sent = play(server, parent, "send-selected")["refs"]["execution"]
        assert inspect(server, sent)["body"]["status"] == "succeeded"
        assert len(api(server, path=history)["executions"]) == 1
        assert deliveries.read_bytes() == SINGLETONS[2] + b"\n"

    with recorded_host(workspace, monkeypatch) as (server, paths):
        assert inspect(server, review)["body"] == original
        for key, value in (("value", PROBLEMS), ("fits", False)):
            saved = api(server, "POST", "/api/read", {"kind": "execution_output",
                        "execution": review, "port": key})
            assert saved == {"value": json_value(value), "sources": sources}
        assert evaluate(server, nodes["review"], "fits") == current
        assert paths == ["/api/inspect", "/api/read", "/api/read", "/api/evaluate"]
        assert len(api(server, path=history)["executions"]) == 1
        assert deliveries.read_bytes() == SINGLETONS[2] + b"\n"
