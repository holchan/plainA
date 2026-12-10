"""Retained telemetry leaves compose against real installed Runtime/FileStore."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from copy import deepcopy
from hashlib import sha256
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from threading import Event
from types import SimpleNamespace

import pytest

from plaina.api import ApiError
import plaina.node_library as library
from plaina.run_history import RunHistory
from plaina.runtime import open_workspace
from plaina.sources import FileStore
import plaina.telemetry as telemetry
from test_run_history import durable_rows, node
from test_runtime import (
    EMPTY_STATE, add, binding, command, definition, edit, page, port, put, repeat_graph, saved, submit,
)
from test_telemetry import repeat_refs


def tagged(value):
    return {"kind": "json", "value": value}


def captured_code(runtime, module):
    artifact = runtime.describe()["artifact_sha256"]
    assert artifact is not None, "Install the candidate wheel into a task-owned target"
    source = Path(module.__file__).read_bytes()
    candidate = Path(__file__).resolve().parents[1] / "src/plaina" / Path(module.__file__).name
    assert source == candidate.read_bytes(), "Installed source must match this candidate"
    capture = runtime.sources.retain(source)
    assert runtime.read({"kind": "capture", "capture": capture})["value"]["value"].encode() == source
    return {"source": capture, "sha256": sha256(source).hexdigest(),
            "artifact_sha256": artifact, "entrypoint": "unused"}


def graph(runtime, request=None):
    assert isinstance(runtime.sources, FileStore)
    root = page(runtime)
    code = captured_code(runtime, telemetry)
    body = telemetry.telemetry_definition(code)
    query_definition = put(runtime, body)
    # This ordinary authored pure leaf exposes editable request state with the
    # same declared object schema. No privileged query settings API is needed.
    request_definition = definition(runtime, runtime.sources, '''
def execute(context, inputs):
    observation = context.runtime.read({"kind": "state_current", "instance": context.instance})
    return {"value": {"value": {"kind": "json", "value": observation["value"]["value"]["request"]},
                      "sources": observation["sources"]}}
''', [port("value", schema=body["ports"][1]["type"])], state={
        "schema": {"type": "object", "required": ["request"], "additionalProperties": False,
                   "properties": {"request": {}}}, "initial": {"request": request or {}}})
    consumers = captured_code(runtime, library)
    select = put(runtime, library.node_definition(consumers, "select"))
    encode = put(runtime, library.node_definition(consumers, "encode_json"))
    refs = edit(runtime, root, [
        add("request", request_definition), add("query", query_definition),
        add("select", select, {"path": tagged(["executions"])}), add("encode", encode),
        binding(("request", "value"), ("query", "request")),
        binding(("query", "value"), ("select", "input")),
        binding(("select", "value"), ("encode", "input")),
    ])["refs"]
    return refs, code, body


def set_request(runtime, refs, value):
    snapshot = runtime.inspect(refs["request"])
    command(runtime, "state.compare_set", {"instance": refs["request"],
        "expected_revision": snapshot["body"]["state_revision"], "value": {"request": value}})


def observe(runtime, refs):
    result = runtime.evaluate({"node": refs["query"], "port": "value"})
    assert "error" not in result, result
    assert result["value"]["kind"] == "json"
    return result["value"]["value"]


def counter(monkeypatch):
    queries = []
    original = RunHistory.page

    def counted(history, **selection):
        queries.append(deepcopy(selection))
        return original(history, **selection)

    monkeypatch.setattr(RunHistory, "page", counted)
    return queries


def assert_record(runtime, row, receipt, status, dispatch):
    ref = receipt["refs"]["execution"]
    independent = runtime.inspect(ref)["body"]
    assert row["id"] == row["execution_id"] == ref["object"]
    assert row["ref"] == ref
    for key in ("command_id", "target", "definition", "parent", "status", "dispatch"):
        assert row[key] == independent[key]
    assert row["status"] == status
    assert row["dispatch"] == dispatch
    assert row["receipt"] == {"command_id": independent["command_id"], "disposition": "accepted",
        "refs": receipt["refs"], "cursor": receipt["cursor"], "error_code": None}
    assert row["startedAt"] is row["finishedAt"] is row["usage"] is None
    assert set(row["timings"].values()) == {None}


def test_retained_definition_composes_with_json_consumers_without_sending(tmp_path, monkeypatch):
    with open_workspace(tmp_path) as runtime:
        producer = node(runtime, '''
from pathlib import Path
def execute(context, inputs):
    with (Path(context.runtime.workspace.path) / "effects.txt").open("ab") as stream:
        stream.write(b"effect\\n")
    return {"value": {"kind": "text", "value": "done"}}
''', effects=["local_commit"])
        other = node(runtime)
        receipt = submit(runtime, producer, "producer")
        submit(runtime, other, "other")
        refs, code, body = graph(runtime, {"target": producer, "status": "succeeded",
            "labels": {receipt["refs"]["execution"]["object"]: "<literal label>"}})
        assert body["state"] == EMPTY_STATE
        assert body["defaults"] == {}
        assert body["execution"] == {"behavior": "read", "effects": ["local_read"]}
        assert body["implementation"]["code"] == {**code, "entrypoint": "execute_snapshot"}
        assert code["entrypoint"] == "unused"
        body["ports"].clear()
        assert len(telemetry.telemetry_definition(code)["ports"]) == 3
        queries = counter(monkeypatch)
        before = durable_rows(runtime.workspace.database)
        effects = (tmp_path / "effects.txt").read_bytes()
        for _ in range(3):
            result = runtime.evaluate({"node": refs["encode"], "port": "value"})
            rows = json.loads(result["value"]["value"])
            assert len(rows) == 1
            assert rows[0]["label"] == "<literal label>"
            assert_record(runtime, rows[0], receipt, "succeeded", "observed")
        assert len(queries) == 3
        assert durable_rows(runtime.workspace.database) == before
        assert (tmp_path / "effects.txt").read_bytes() == effects == b"effect\n"


def test_continuation_keeps_event_boundary_during_submission_and_reopen(tmp_path):
    with open_workspace(tmp_path) as runtime:
        first, other = node(runtime), node(runtime)
        receipts = [submit(runtime, first if index % 2 == 0 else other, f"producer-{index}")
                    for index in range(7)]
        refs, _, _ = graph(runtime, {"limit": 1, "status": "succeeded", "target": first})
        initial = observe(runtime, refs)
        assert_record(runtime, initial["executions"][0], receipts[6], "succeeded", "not_dispatched")
        # Submission happens after the first page and before continuation.
        with ThreadPoolExecutor(max_workers=1) as pool:
            later = pool.submit(submit, runtime, first, "later").result(timeout=10)
        cursor = json.loads(json.dumps(initial["next_cursor"]))
        assert type(cursor) is dict
    with open_workspace(tmp_path) as runtime:
        found = list(initial["executions"])
        while cursor is not None:
            set_request(runtime, refs, {"limit": 2, "status": "succeeded", "target": first,
                                        "cursor": cursor})
            current = observe(runtime, refs)
            assert current["through"] == initial["through"]
            assert len(current["executions"]) <= 2
            found.extend(current["executions"])
            cursor = current["next_cursor"]
        assert [row["ref"] for row in found] == [r["refs"]["execution"] for r in receipts[::2][::-1]]
        for row, receipt in zip(found, receipts[::2][::-1]):
            assert_record(runtime, row, receipt, "succeeded", "not_dispatched")
        set_request(runtime, refs, {"target": first, "limit": 1})
        assert_record(runtime, observe(runtime, refs)["executions"][0], later, "succeeded", "not_dispatched")
        set_request(runtime, refs, {"target": other, "status": "failed"})
        assert observe(runtime, refs)["executions"] == []
        set_request(runtime, refs, {"target": other})
        assert [row["ref"] for row in observe(runtime, refs)["executions"]] == [
            r["refs"]["execution"] for r in receipts[1::2][::-1]]


def test_explicit_observation_stays_saved_while_current_and_replay_remain_distinct(tmp_path):
    with open_workspace(tmp_path) as runtime:
        producer = node(runtime, '''
from pathlib import Path
def execute(context, inputs):
    with (Path(context.runtime.workspace.path) / "effects.txt").open("ab") as stream:
        stream.write(b"effect\\n")
    return {"value": {"kind": "text", "value": "done"}}
''', effects=["local_commit"])
        first = submit(runtime, producer, "first")
        refs, _, _ = graph(runtime, {"parent": "root"})
        receipt = submit(runtime, refs["query"], "capture-query")
        original = saved(runtime, receipt)
        rows = original["value"]["value"]["executions"]
        assert [row["ref"] for row in rows] == [receipt["refs"]["execution"], first["refs"]["execution"]]
        # The query sees its own running occurrence; its result cannot see its
        # future succeeded revision. Receipt acceptance is a separate fact.
        assert rows[0]["status"] == "running"
        assert rows[0]["dispatch"] == "not_dispatched"
        assert rows[0]["receipt"]["disposition"] == "accepted"
        assert runtime.inspect(receipt["refs"]["execution"])["body"]["status"] == "succeeded"
        later = submit(runtime, producer, "later")
        set_request(runtime, refs, {"target": producer, "labels": {
            later["refs"]["execution"]["object"]: "new observation"}})
        fresh = observe(runtime, refs)
        assert fresh["executions"][0]["ref"] == later["refs"]["execution"]
        assert fresh["executions"][0]["label"] == "new observation"
        assert saved(runtime, receipt) == original
    with open_workspace(tmp_path) as runtime:
        before = durable_rows(runtime.workspace.database)
        effects = (tmp_path / "effects.txt").read_bytes()
        assert saved(runtime, receipt) == original
        assert submit(runtime, refs["query"], "capture-query") == receipt
        assert saved(runtime, receipt) == original
        assert observe(runtime, refs) == fresh
        assert durable_rows(runtime.workspace.database) == before
        assert (tmp_path / "effects.txt").read_bytes() == effects == b"effect\neffect\n"


def test_selected_child_request_is_consumed_retained_and_replayed_without_query(tmp_path, monkeypatch):
    sink = tmp_path / "sink.bin"
    sink.write_bytes(b"unsent sentinel")
    effects_file = tmp_path / "body.txt"
    with open_workspace(tmp_path / "workspace") as runtime:
        refs, _, _ = graph(runtime, {"parent": "root"})
        owner = runtime.inspect(refs["query"])["body"]["owner"]
        sink_definition = definition(runtime, runtime.sources, '''
from pathlib import Path

def execute(context, inputs):
    settings = context.runtime.inspect(context.instance)["body"]["settings"]
    Path(settings["sink"]).write_bytes(inputs["input"]["value"]["value"].encode())
    return {}
''', [port("run", "in", action=True), port("input", "in")], "explicit", ["local_commit"])
        edit(runtime, owner, [add("sink", sink_definition, {"sink": str(sink)}),
                              binding(("encode", "value"), ("sink", "input"))])
        producer = repeat_graph(runtime, runtime.sources, effects_file)
        queries = counter(monkeypatch)
        for parent in (None, "root"):
            set_request(runtime, refs, {"parent": parent})
            before = durable_rows(runtime.workspace.database)
            result = runtime.evaluate({"node": refs["encode"], "port": "value"})
            assert json.loads(result["value"]["value"]) == []
            assert durable_rows(runtime.workspace.database) == before
        with closing(sqlite3.connect(runtime.workspace.database)) as connection:
            assert connection.execute("SELECT count(*) FROM objects WHERE kind='execution'").fetchone()[0] == 0
        assert sink.read_bytes() == b"unsent sentinel"
        assert not effects_file.exists()
        first = submit(runtime, producer, "first", {"seed": tagged({})})["refs"]["execution"]
        first_body, first_leaf, second_body, _ = repeat_refs(runtime, first)
        request = {"parent": first, "limit": 1, "status": "succeeded",
            "target": runtime.inspect(first_body)["body"]["target"]["node"],
            "labels": {second_body["object"]: "<saved child>"}}
        set_request(runtime, refs, request)
        state = runtime.read({"kind": "state_current", "instance": refs["request"]})
        before = durable_rows(runtime.workspace.database)
        selected = observe(runtime, refs)
        encoded = runtime.evaluate({"node": refs["encode"], "port": "value"})
        assert json.loads(encoded["value"]["value"]) == selected["executions"]
        assert [row["id"] for row in selected["executions"]] == [second_body["object"]]
        assert durable_rows(runtime.workspace.database) == before
        accepted_command = {"id": "capture-children", "op": "execution.submit", "args": {
            "target": {"node": refs["query"], "port": "run"}, "inputs": {}, "parent": None,
            "expected_definition": runtime.inspect(refs["query"])["body"]["definition"]["revision"]}}
        query_count = len(queries)
        receipt = runtime.invoke(accepted_command)
        assert receipt["error"] is None
        assert len(queries) == query_count + 1
        original = saved(runtime, receipt)
        retained = original["value"]["value"]
        assert retained["executions"] == selected["executions"]
        assert retained["next_cursor"]["version"] == 2
        assert retained["next_cursor"]["parent"] == first
        body = runtime.inspect(receipt["refs"]["execution"])["body"]
        consumed = body["inputs"]["request"]
        assert consumed["value"] == tagged(request)
        assert {"kind": "state", "ref": refs["request"], "revision": state["sources"][0]["revision"]} in consumed["sources"]
        producer_definition = runtime.inspect(refs["request"])["body"]["definition"]
        assert {"kind": "definition", **producer_definition} in consumed["sources"]
        child_receipt = RunHistory(runtime.workspace).receipt(runtime.inspect(second_body)["body"]["command_id"])
        assert_record(runtime, retained["executions"][0], child_receipt, "succeeded", "not_dispatched")
        # Both a later producer occurrence and a different selection are fresh
        # observations. Neither can rewrite the consumed request or saved page.
        later = submit(runtime, producer, "later", {"seed": tagged({})})["refs"]["execution"]
        set_request(runtime, refs, {"parent": later})
        later_first, _, later_second, _ = repeat_refs(runtime, later)
        assert [row["id"] for row in observe(runtime, refs)["executions"]] == [later_second["object"], later_first["object"]]
        assert saved(runtime, receipt) == original
        assert runtime.inspect(receipt["refs"]["execution"])["body"]["inputs"]["request"] == consumed
        assert effects_file.read_bytes() == (b"body" + os.linesep.encode()) * 4
        assert sink.read_bytes() == b"unsent sentinel"
    with open_workspace(tmp_path / "workspace") as runtime:
        before = durable_rows(runtime.workspace.database)
        query_count = len(queries)
        assert saved(runtime, receipt) == original
        assert runtime.invoke(accepted_command) == receipt
        assert len(queries) == query_count
        assert durable_rows(runtime.workspace.database) == before
        cursor = deepcopy(retained["next_cursor"])
        selection = {"parent": first, "target": request["target"], "status": "succeeded", "cursor": cursor}
        for invalid in ({**selection, "parent": later}, {**selection, "parent": "root"},
                        {**selection, "status": None}, {**selection, "target": None},
                        {**selection, "cursor": {**cursor, "workspace": "foreign"}},
                        {**selection, "cursor": {**cursor, "parent": []}},
                        {**selection, "cursor": {**cursor, "version": 1}}):
            set_request(runtime, refs, invalid)
            before = durable_rows(runtime.workspace.database)
            rejected = runtime.evaluate({"node": refs["query"], "port": "value"})
            assert rejected["error"]["code"] == "invalid_selection"
            assert durable_rows(runtime.workspace.database) == before
        set_request(runtime, refs, selection)
        before = durable_rows(runtime.workspace.database)
        continued = observe(runtime, refs)
        assert continued["through"] == retained["through"]
        assert [row["id"] for row in continued["executions"]] == [first_body["object"]]
        assert continued["next_cursor"] is None
        assert durable_rows(runtime.workspace.database) == before
        set_request(runtime, refs, {"parent": first_leaf})
        before = durable_rows(runtime.workspace.database)
        assert observe(runtime, refs)["executions"] == []
        assert durable_rows(runtime.workspace.database) == before
        assert saved(runtime, receipt) == original
        assert sink.read_bytes() == b"unsent sentinel"
        assert effects_file.read_bytes() == (b"body" + os.linesep.encode()) * 4


def test_legacy_request_declaration_requires_explicit_revision_checked_adoption(tmp_path, monkeypatch):
    with open_workspace(tmp_path) as runtime:
        owner = page(runtime)
        code = captured_code(runtime, telemetry)
        legacy = telemetry.telemetry_definition(code)
        del legacy["ports"][1]["type"]["properties"]["value"]["properties"]["parent"]
        legacy_definition = put(runtime, legacy)
        query = edit(runtime, owner, [add("query", legacy_definition, {"request": tagged({})})])["refs"]["query"]
        receipt = submit(runtime, query, "legacy-observation")
        original = saved(runtime, receipt)
        replacement = put(runtime, telemetry.telemetry_definition(code))
        assert runtime.inspect(query)["body"]["definition"] == legacy_definition
    with open_workspace(tmp_path) as runtime:
        queries = counter(monkeypatch)
        assert runtime.inspect(query)["body"]["definition"] == legacy_definition
        assert runtime.inspect(legacy_definition["ref"])["body"] == legacy
        request = {"id": "legacy-parent", "op": "execution.submit", "args": {
            "target": {"node": query, "port": "run"}, "inputs": {"request": tagged({"parent": "root"})},
            "parent": None, "expected_definition": legacy_definition["revision"]}}
        rejected = runtime.invoke(request)
        assert rejected["disposition"] == "rejected"
        assert queries == []
        stale = runtime.inspect(owner)["body"]["graph_revision"]
        edit(runtime, owner, [add("unrelated", legacy_definition, {"request": tagged({})})])
        refused = runtime.invoke({"id": "stale-adoption", "op": "graph.edit", "args": {
            "composition": owner, "expected_revision": stale,
            "edits": [{"kind": "adopt", "child": "query", "definition": replacement}]}})
        assert refused["error"]["code"] == "conflict"
        assert runtime.inspect(query)["body"]["definition"] == legacy_definition
        edit(runtime, owner, [{"kind": "adopt", "child": "query", "definition": replacement}])
        assert runtime.inspect(owner)["body"]["children"]["query"] == query
        assert runtime.inspect(query)["body"]["definition"] == replacement
        assert runtime.inspect(legacy_definition["ref"])["body"] == legacy
        request["id"] = "adopted-parent"
        request["args"]["expected_definition"] = replacement["revision"]
        accepted = runtime.invoke(request)
        assert accepted["error"] is None
        assert len(queries) == 1
        rows = saved(runtime, accepted)["value"]["value"]["executions"]
        assert [row["id"] for row in rows] == [accepted["refs"]["execution"]["object"], receipt["refs"]["execution"]["object"]]
        assert rows[0]["status"] == "running" and rows[0]["receipt"]["disposition"] == "accepted"
        assert saved(runtime, receipt) == original


def test_valid_parent_shapes_delegate_once_and_keep_native_reference_errors(tmp_path, monkeypatch):
    with open_workspace(tmp_path) as runtime:
        producer = node(runtime)
        execution = submit(runtime, producer, "root")["refs"]["execution"]
        queries = counter(monkeypatch)
        before = durable_rows(runtime.workspace.database)
        context = SimpleNamespace(runtime=runtime)
        for parent, expected in ((None, [execution["object"]]), ("root", [execution["object"]]), (execution, [])):
            result = telemetry.execute_snapshot(context, {"request": {"value": tagged({"parent": parent}), "sources": []}})
            assert [row["id"] for row in result["value"]["value"]["executions"]] == expected
        assert len(queries) == 3
        for parent in (producer, runtime.workspace.ref("missing"), {**execution, "workspace": "foreign"}):
            count = len(queries)
            with pytest.raises(ApiError) as caught:
                telemetry.execute_snapshot(context, {"request": {"value": tagged({"parent": parent}), "sources": []}})
            assert caught.value.error["code"] == "missing_reference"
            assert len(queries) == count + 1
        assert durable_rows(runtime.workspace.database) == before


@pytest.mark.parametrize("selection", [None, [], "query", {"parent": {}}, {"extra": 1},
    {"parent": []}, {"parent": True}, {"parent": "children"}, {"parent": {"workspace": "w"}},
    {"parent": {"workspace": "", "object": "e"}},
    {"parent": {"workspace": "w", "object": 3}},
    {"parent": {"workspace": "w", "object": "e", "extra": 1}},
                                     {"labels": []}, {"labels": {"id": 3}}])
def test_malformed_request_shapes_make_no_history_query(tmp_path, monkeypatch, selection):
    with open_workspace(tmp_path) as runtime:
        queries = counter(monkeypatch)
        before = durable_rows(runtime.workspace.database)
        context = SimpleNamespace(runtime=runtime)
        with pytest.raises(ApiError):
            telemetry.execute_snapshot(context, {"request": {"value": tagged(selection), "sources": []}})
        assert queries == []
        assert durable_rows(runtime.workspace.database) == before


@pytest.mark.parametrize("inputs", [{}, {"request": {}}, {"request": tagged({})},
    {"request": {"value": {"kind": "text", "value": "{}"}, "sources": []}},
    {"request": {"value": tagged({}), "sources": []}, "extra": {}}])
def test_malformed_observation_envelopes_make_no_history_query(tmp_path, monkeypatch, inputs):
    with open_workspace(tmp_path) as runtime:
        queries = counter(monkeypatch)
        before = durable_rows(runtime.workspace.database)
        with pytest.raises(ApiError):
            telemetry.execute_snapshot(SimpleNamespace(runtime=runtime), inputs)
        assert queries == []
        assert durable_rows(runtime.workspace.database) == before


def test_request_is_detached_before_one_snapshot_delegation(tmp_path, monkeypatch):
    with open_workspace(tmp_path) as runtime:
        producer = node(runtime)
        for index in range(2):
            submit(runtime, producer, f"run-{index}")
        refs, _, _ = graph(runtime, {"limit": 1, "target": producer, "parent": "root"})
        cursor = observe(runtime, refs)["next_cursor"]
        request = {"limit": 1, "target": producer, "parent": "root", "cursor": cursor, "labels": {}}
        original = deepcopy(request)
        snapshots = []
        snapshot = telemetry.Telemetry.snapshot

        def delegated(owner, **selection):
            assert owner.history.workspace is runtime.workspace
            snapshots.append(selection)
            result = snapshot(owner, **selection)
            selection["labels"]["local"] = "mutation after delegation"
            selection["cursor"]["before"] = 0
            return result

        monkeypatch.setattr(telemetry.Telemetry, "snapshot", delegated)
        queries = counter(monkeypatch)
        result = telemetry.execute_snapshot(SimpleNamespace(runtime=runtime), {
            "request": {"value": tagged(request), "sources": []}})
        assert len(result["value"]["value"]["executions"]) == 1
        assert len(snapshots) == len(queries) == 1
        assert request == original


def test_invalid_continuations_and_bounded_requests_preserve_rows(tmp_path, monkeypatch):
    with open_workspace(tmp_path) as runtime:
        producer = node(runtime)
        for index in range(2):
            submit(runtime, producer, f"run-{index}")
        refs, _, _ = graph(runtime, {"limit": 1, "target": producer})
        cursor = observe(runtime, refs)["next_cursor"]
        invalid = [
            {"target": producer, "cursor": {**cursor, "workspace": "foreign"}},
            {"target": producer, "cursor": {**cursor, "through": cursor["through"] + 1000}},
            {"target": producer, "cursor": {**cursor, "before": -1}},
            {"target": producer, "cursor": {**cursor, "extra": 1}},
            {"target": producer, "cursor": cursor, "status": "succeeded"},
            {"cursor": cursor},
        ]
        for selection in invalid:
            set_request(runtime, refs, selection)
            before = durable_rows(runtime.workspace.database)
            result = runtime.evaluate({"node": refs["query"], "port": "value"})
            assert result["error"]["code"] == "invalid_selection"
            assert durable_rows(runtime.workspace.database) == before
        queries = counter(monkeypatch)
        before = durable_rows(runtime.workspace.database)
        for selection in ({"labels": {"id": "x" * 1_048_577}}, {"limit": float("nan")}):
            with pytest.raises(ApiError):
                telemetry.execute_snapshot(SimpleNamespace(runtime=runtime), {
                    "request": {"value": tagged(selection), "sources": []}})
        assert queries == []
        assert durable_rows(runtime.workspace.database) == before


def test_invalid_reads_and_correction_after_real_crash_do_not_replay(tmp_path, monkeypatch):
    with open_workspace(tmp_path) as runtime:
        producer = node(runtime, '''
from pathlib import Path
import os
def execute(context, inputs):
    with (Path(context.runtime.workspace.path) / "effects.txt").open("ab") as stream:
        stream.write(b"effect\\n")
        stream.flush()
        os.fsync(stream.fileno())
    os._exit(23)
''', effects=["local_commit"])
        refs, _, _ = graph(runtime, {"target": producer})
        crash = {"id": "crash", "op": "execution.submit", "args": {
            "target": {"node": producer, "port": "run"}, "inputs": {}, "parent": None,
            "expected_definition": runtime.inspect(producer)["body"]["definition"]["revision"]}}
    result = subprocess.run([sys.executable, "-B", "-c", '''
import json, sys
from plaina.runtime import open_workspace
with open_workspace(sys.argv[1]) as runtime: runtime.invoke(json.loads(sys.argv[2]))
''', str(tmp_path), json.dumps(crash)], capture_output=True, text=True, timeout=20,
        creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0)
    assert result.returncode == 23, result.stderr
    with open_workspace(tmp_path) as runtime:
        receipt = RunHistory(runtime.workspace).receipt("crash")
        queries = counter(monkeypatch)
        before = durable_rows(runtime.workspace.database)
        effects = (tmp_path / "effects.txt").read_bytes()
        for _ in range(3):
            row = observe(runtime, refs)["executions"][0]
            assert_record(runtime, row, receipt, "interrupted", "unknown")
            assert row["error_code"] == "dispatch_unknown"
        assert len(queries) == 3
        assert durable_rows(runtime.workspace.database) == before
        assert (tmp_path / "effects.txt").read_bytes() == effects == b"effect\n"
        for invalid in ({"limit": 0}, {"limit": True}, {"status": "complete"},
                        {"target": {}}, {"target": {**producer, "workspace": "foreign"}},
                        {"cursor": {}}, {"cursor": "encoded-cursor"}, {"parent": {}}):
            set_request(runtime, refs, invalid)
            before = durable_rows(runtime.workspace.database)
            rejected = runtime.evaluate({"node": refs["query"], "port": "value"})
            assert rejected["error"]["code"] in {"invalid_selection", "missing_reference", "invalid_result"}
            assert durable_rows(runtime.workspace.database) == before
            assert (tmp_path / "effects.txt").read_bytes() == effects
        set_request(runtime, refs, {"target": producer, "status": "interrupted"})
        assert observe(runtime, refs)["executions"][0]["dispatch"] == "unknown"


def test_oversized_snapshot_is_visible_and_never_truncated(tmp_path, monkeypatch):
    with open_workspace(tmp_path) as runtime:
        producer = node(runtime)
        receipts = [submit(runtime, producer, f"run-{index}") for index in range(3)]
        # The request fits; canonical row metadata plus labels exceed the output
        # budget. The direct API retains its existing row-only bound.
        labels = {r["refs"]["execution"]["object"]: "x" * 200_000 for r in receipts}
        refs, _, _ = graph(runtime, {"labels": labels})
        assert len(telemetry.Telemetry(RunHistory(runtime.workspace)).snapshot(labels=labels)["executions"]) == 3
        queries = counter(monkeypatch)
        for index in range(3):
            submit(runtime, producer, f"long-{index}-" + "y" * 160_000)
        before = durable_rows(runtime.workspace.database)
        rejected = runtime.evaluate({"node": refs["query"], "port": "value"})
        assert rejected["error"]["code"] == "size_limit"
        assert len(queries) == 1
        assert durable_rows(runtime.workspace.database) == before


def test_active_observations_keep_acceptance_separate_from_completion(tmp_path, monkeypatch):
    with open_workspace(tmp_path) as runtime:
        producer = node(runtime, '''
def execute(context, inputs):
    context.runtime.entered.set()
    if not context.runtime.finish.wait(10): raise RuntimeError("test deadline")
    return {"value": {"kind": "text", "value": "done"}}
''')
        refs, _, _ = graph(runtime, {"target": producer, "status": "accepted"})
        runtime.entered, runtime.finish = Event(), Event()
        accepted, start = Event(), Event()
        run = runtime._run

        def paused(*args):
            accepted.set()
            assert start.wait(10)
            return run(*args)

        monkeypatch.setattr(runtime, "_run", paused)
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(submit, runtime, producer, "active")
            try:
                assert accepted.wait(10)
                receipt = RunHistory(runtime.workspace).receipt("active")
                assert_record(runtime, observe(runtime, refs)["executions"][0], receipt,
                              "accepted", "not_dispatched")
                start.set()
                assert runtime.entered.wait(10)
                set_request(runtime, refs, {"target": producer, "status": "running"})
                assert_record(runtime, observe(runtime, refs)["executions"][0], receipt,
                              "running", "not_dispatched")
                runtime.finish.set()
                admitted = future.result(timeout=10)
                assert admitted["refs"] == receipt["refs"]
                assert admitted["cursor"] == receipt["cursor"]
                assert admitted["disposition"] == "accepted"
                assert admitted["error"] is None
            finally:
                start.set()
                runtime.finish.set()
        assert observe(runtime, refs)["executions"] == []


def test_composition_parent_evidence_and_failed_execution_survive_projection(tmp_path):
    with open_workspace(tmp_path) as runtime:
        leaf = definition(runtime, runtime.sources, 'def execute(context, inputs): return {}',
                          [port("run", "in", action=True)], "explicit")
        wrapper = put(runtime, {"ports": [port("run", "in", action=True)], "defaults": {},
            "state": EMPTY_STATE, "execution": {"behavior": "explicit", "effects": []},
            "implementation": {"kind": "composition", "children": [
                {"key": "leaf", "definition": leaf, "settings": {}}],
                "bindings": [], "exposed": {}, "actions": [{"edge": "visit",
                    "source": {"child": "$entry", "port": "run"},
                    "target": {"child": "leaf", "port": "run"}, "gate": None}]}})
        root = edit(runtime, page(runtime), [add("wrapper", wrapper)])["refs"]["wrapper"]
        receipt = submit(runtime, root, "parent")
        refs, _, _ = graph(runtime)
        child, parent = observe(runtime, refs)["executions"]
        assert_record(runtime, parent, receipt, "succeeded", "not_dispatched")
        assert child["parent"] == {"execution": receipt["refs"]["execution"], "edge": "visit", "iteration": 0}
        child_receipt = RunHistory(runtime.workspace).receipt(runtime.inspect(child["ref"])["body"]["command_id"])
        assert_record(runtime, child, child_receipt, "succeeded", "not_dispatched")
        broken = node(runtime, 'def execute(context, inputs): return {"undeclared": {"kind":"text","value":"x"}}')
        failed = submit(runtime, broken, "failed")
        set_request(runtime, refs, {"status": "failed", "target": broken})
        row = observe(runtime, refs)["executions"][0]
        assert_record(runtime, row, failed, "failed", "not_dispatched")
        assert row["error_code"] == "invalid_result"
