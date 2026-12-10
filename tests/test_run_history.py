"""History witnesses use real Runtime commands, SQLite commits and host reopen."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from copy import deepcopy
import json
import sqlite3
import subprocess
import sys
from threading import Event

import pytest

from plaina.api import ApiError, MAX_BYTES
from plaina.run_history import RunHistory
from plaina.runtime import open_workspace
from test_runtime import EMPTY_STATE, add, command, definition, edit, page, port, put, repeat_graph, submit


def node(runtime, source='def execute(context, inputs): return {"value":{"kind":"text","value":"done"}}',
         *, effects=()):
    leaf = definition(runtime, runtime.sources, source,
                      [port("run", "in", action=True), port("value")], "explicit", effects)
    return edit(runtime, page(runtime), [add("output", leaf)])["refs"]["output"]


def durable_rows(database):
    with closing(sqlite3.connect(database)) as connection:
        return list(connection.iterdump())


def composition(runtime, children, *, effects=()):
    return put(runtime, {"ports": [port("run", "in", action=True)], "defaults": {},
        "state": EMPTY_STATE, "execution": {"behavior": "explicit", "effects": list(effects)},
        "implementation": {"kind": "composition", "children": [
            {"key": key, "definition": leaf, "settings": {}} for key, leaf in children],
            "bindings": [], "exposed": {}, "actions": [
                {"edge": key, "source": {"child": "$entry", "port": "run"},
                 "target": {"child": key, "port": "run"}, "gate": None}
                for key, _ in children]}})


def capture_executions(runtime, monkeypatch):
    """Retain actual public command receipts and inspect canonical records."""
    snapshots = {}
    invoke = runtime.invoke

    def capture(request):
        receipt = invoke(request)
        if request["op"] == "execution.submit" and receipt["error"] is None:
            ref = receipt["refs"]["execution"]
            snapshots[ref["object"]] = runtime.inspect(ref)
        return receipt

    monkeypatch.setattr(runtime, "invoke", capture)
    return snapshots


def assert_snapshot(record, snapshot):
    assert record["ref"] == snapshot["ref"]
    assert record["execution_id"] == snapshot["ref"]["object"]
    assert record["revision"] == snapshot["revision"]
    for key in ("command_id", "target", "definition", "parent", "status", "dispatch"):
        assert record[key] == snapshot["body"][key]
    error = snapshot["body"]["error"]
    assert record["error_code"] == (None if error is None else error["code"])


def submit_port(runtime, node_ref, action, command_id):
    return command(runtime, "execution.submit", {
        "target": {"node": node_ref, "port": action},
        "expected_definition": runtime.inspect(node_ref)["body"]["definition"]["revision"],
        "inputs": {}, "parent": None}, command_id)["refs"]["execution"]


def action_pair(runtime, second="Run", source=None):
    return definition(runtime, runtime.sources, source or '''
from pathlib import Path

def execute(context, inputs):
    action = context.runtime.inspect(context.execution)["body"]["target"]["port"]
    with (Path(context.runtime.workspace.path) / "effects.txt").open("ab") as stream:
        stream.write((action + "\\n").encode("utf-8"))
    return ({"value": {"kind": "text", "value": "retained-private-payload" * 10000}}
            if action == "run" else {"undeclared": {"kind": "text", "value": "failed"}})
''', [port("run", "in", action=True), port(second, "in", action=True), port("value")],
        "explicit", ["local_commit"])


def action_composition(runtime, leaf, second):
    return put(runtime, {"ports": [port("start", "in", action=True)], "defaults": {},
        "state": EMPTY_STATE, "execution": {"behavior": "explicit", "effects": ["local_commit"]},
        "implementation": {"kind": "composition", "children": [
            {"key": "leaf", "definition": leaf, "settings": {}}],
            "bindings": [], "exposed": {}, "actions": [
                {"edge": edge, "source": {"child": "$entry", "port": "start"},
                 "target": {"child": "leaf", "port": action}, "gate": None}
                for edge, action in (("first", "run"), ("again", "run"), ("last", second))]}})


@pytest.mark.parametrize("second", ["Run", " run.%_雪🚀 "])
def test_exact_action_ports_select_captured_targets_with_all_filters(tmp_path, monkeypatch, second):
    with open_workspace(tmp_path) as runtime:
        snapshots = capture_executions(runtime, monkeypatch)
        leaf = action_pair(runtime, second)
        wrapper = action_composition(runtime, leaf, second)
        placed = edit(runtime, page(runtime), [add("one", leaf), add("two", leaf), add("group", wrapper)])["refs"]
        one, two, group = placed["one"], placed["two"], placed["group"]
        first = submit_port(runtime, one, "run", "one-run")
        other = submit_port(runtime, one, second, "one-other")
        another = submit_port(runtime, two, "run", "two-run")
        root = submit_port(runtime, group, "start", "group-start")
        # Child Refs come from actual nested public submissions, not history selection.
        children = [snapshot for snapshot in snapshots.values() if snapshot["body"]["parent"] is not None]
        assert len(children) == 3
        child_first, child_again, child_other = [snapshot["ref"] for snapshot in children]
        child_node = children[0]["body"]["target"]["node"]
        assert [snapshot["body"]["target"] for snapshot in children] == [
            {"node": child_node, "port": "run"}, {"node": child_node, "port": "run"},
            {"node": child_node, "port": second}]
        assert [snapshot["body"]["parent"] for snapshot in children] == [
            {"execution": root, "edge": edge, "iteration": 0} for edge in ("first", "again", "last")]
        before = durable_rows(runtime.workspace.database)
        effects = (tmp_path / "effects.txt").read_bytes()
        assert effects == ("run\n" + second + "\nrun\nrun\nrun\n" + second + "\n").encode("utf-8")
        history = RunHistory(runtime.workspace)
        from plaina.api import decode

        def summary_only(data):
            assert b"retained-private-payload" not in data
            value = decode(data)
            assert not {"inputs", "outputs", "closure"}.intersection(value)
            return value

        def forbidden(*args, **kwargs):
            pytest.fail("History must not submit, load code, decode retained bodies or write")

        monkeypatch.setattr("plaina.run_history.decode", summary_only)
        monkeypatch.setattr("plaina.workspace.decode", forbidden)
        monkeypatch.setattr(runtime, "invoke", forbidden)
        monkeypatch.setattr(runtime, "_run", forbidden)
        monkeypatch.setattr(runtime.sources, "read", forbidden)
        monkeypatch.setattr(runtime.workspace, "write", forbidden)

        def browse(expected, **selection):
            untouched = deepcopy(selection)
            result = history.page(limit=1, **selection)
            records = list(result["records"])
            while result["next_cursor"] is not None:
                cursor = result["next_cursor"]
                assert cursor["version"] == 3
                assert cursor["parent"] == selection.get("parent")
                assert cursor["target_port"] == selection["target_port"]
                result = history.page(limit=2, cursor=cursor, **selection)
                records.extend(result["records"])
            assert [record["execution_id"] for record in records] == expected
            for record in records:
                assert_snapshot(record, snapshots[record["execution_id"]])
                assert set(record) == {"execution_id", "ref", "revision", "command_id", "target", "definition",
                    "parent", "status", "dispatch", "error_code", "created_sequence", "observed_sequence",
                    "receipt", "timings"}
                assert record["receipt"]["refs"]["execution"] == record["ref"]
                assert record["receipt"]["disposition"] == "accepted"
                assert set(record["timings"].values()) == {None}
            assert selection == untouched
            assert durable_rows(runtime.workspace.database) == before
            assert (tmp_path / "effects.txt").read_bytes() == effects

        browse([child_again["object"], child_first["object"], another["object"], first["object"]], target_port="run")
        browse([child_other["object"], other["object"]], target_port=second)
        browse([first["object"]], target=one, target_port="run")
        browse([other["object"]], target=one, target_port=second, status="failed")
        browse([], target=one, target_port="run", status="failed")
        browse([another["object"], first["object"]], target_port="run", parent="root", status="succeeded")
        browse([other["object"]], target_port=second, parent="root", status="failed")
        browse([child_again["object"], child_first["object"]], target_port="run", parent=root,
               target=child_node, status="succeeded")
        browse([], target_port="run", parent=root, status="failed")
        browse([child_other["object"]], target_port=second, parent=root, status="failed")
        browse([], target_port=second, parent=child_first)
        browse([root["object"]], target_port="start", parent="root", status="failed")
        for missing in ("RUN", "ru", "run%", "absent", "run.%_雪🚀", " run ", "' OR 1=1 --"):
            browse([], target_port=missing)
        selected = history.page(limit=1, target=child_node, parent=root, target_port="run")
        saved = deepcopy(selected["next_cursor"])
        selected["records"][0]["target"]["node"].clear()
        selected["next_cursor"]["target"].clear()
        selected["next_cursor"]["parent"].clear()
        selected["next_cursor"]["target_port"] = "changed"
        continued = history.page(cursor=saved, target=child_node, parent=root, target_port="run")
        assert [record["ref"] for record in continued["records"]] == [child_first]
        assert history.get(child_again)["target"] == {"node": child_node, "port": "run"}
        assert durable_rows(runtime.workspace.database) == before
        assert (tmp_path / "effects.txt").read_bytes() == effects


def test_port_cursor_retains_running_revision_new_occurrences_adoption_and_reopen(tmp_path):
    with open_workspace(tmp_path) as runtime:
        leaf = action_pair(runtime, source='''
from pathlib import Path

def execute(context, inputs):
    action = context.runtime.inspect(context.execution)["body"]["target"]["port"]
    if action == "run" and not context.runtime.entered.is_set():
        context.runtime.executions.append(context.execution)
        context.runtime.entered.set()
        if not context.runtime.finish.wait(10): raise RuntimeError("test deadline")
    with (Path(context.runtime.workspace.path) / "effects.txt").open("ab") as stream:
        stream.write((action + "\\n").encode("utf-8"))
    return {}
''')
        owner = page(runtime)
        placed = edit(runtime, owner, [add("one", leaf), add("two", leaf)])["refs"]
        one, two = placed["one"], placed["two"]
        runtime.executions, runtime.entered, runtime.finish = [], Event(), Event()
        history = RunHistory(runtime.workspace)
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(submit_port, runtime, one, "run", "running")
            try:
                assert runtime.entered.wait(10)
                running = runtime.executions[0]
                snapshot = runtime.inspect(running)
                assert snapshot["body"]["status"] == "running"
                quick = submit_port(runtime, two, "run", "quick")
                submit_port(runtime, one, "Run", "other-action")
                before = durable_rows(runtime.workspace.database)
                effects = (tmp_path / "effects.txt").read_bytes()
                initial = history.page(limit=1, target_port="run", parent="root")
                assert [record["ref"] for record in initial["records"]] == [quick]
                cursor = json.loads(json.dumps(initial["next_cursor"]))
                assert durable_rows(runtime.workspace.database) == before
                assert (tmp_path / "effects.txt").read_bytes() == effects
                runtime.finish.set()
                assert future.result(timeout=10) == running
                newer = submit_port(runtime, one, "run", "later")
            finally:
                runtime.finish.set()
        continuation = history.page(limit=2, cursor=cursor, target_port="run", parent="root")
        assert continuation["through"] == initial["through"]
        assert continuation["next_cursor"] is None
        assert [record["ref"] for record in initial["records"] + continuation["records"]] == [quick, running]
        assert_snapshot(continuation["records"][0], snapshot)
        fresh = history.page(target_port="run", parent="root")
        assert [record["ref"] for record in fresh["records"]] == [newer, quick, running]
        assert fresh["records"][-1]["status"] == "succeeded"
        assert fresh["records"][-1]["revision"] != snapshot["revision"]
        assert history.page(target_port="run", status="running")["records"] == []
        old_first = history.page(limit=1, target=one, target_port="Run")
        assert old_first["next_cursor"] is None
        submit_port(runtime, one, "Run", "other-action-2")
        old_first = history.page(limit=1, target=one, target_port="Run")
        old_cursor = json.loads(json.dumps(old_first["next_cursor"]))
        old_continued = history.page(cursor=old_cursor, target=one, target_port="Run")
        assert [record["command_id"] for record in old_first["records"] + old_continued["records"]] == [
            "other-action-2", "other-action"]
        replacement = action_pair(runtime, second="replacement")
        # No settings edit: adoption explicitly removes Run from this instance.
        edit(runtime, owner, [{"kind": "adopt", "child": "one", "definition": replacement}])
        replaced = submit_port(runtime, one, "replacement", "replacement")
        before = durable_rows(runtime.workspace.database)
        effects = (tmp_path / "effects.txt").read_bytes()
        old = history.page(target=one, target_port="Run")
        assert [record["command_id"] for record in old["records"]] == ["other-action-2", "other-action"]
        assert all(record["definition"] == leaf for record in old["records"])
        assert history.page(cursor=old_cursor, target=one, target_port="Run") == old_continued
        assert [record["ref"] for record in history.page(target=one, target_port="replacement")["records"]] == [replaced]
        assert history.page(cursor=cursor, target_port="run", parent="root") == continuation
        assert durable_rows(runtime.workspace.database) == before
        assert (tmp_path / "effects.txt").read_bytes() == effects
    with open_workspace(tmp_path) as runtime:
        history = RunHistory(runtime.workspace)
        before = durable_rows(runtime.workspace.database)
        assert history.page(cursor=cursor, target_port="run", parent="root") == continuation
        assert history.page(target=one, target_port="Run")["records"] == old["records"]
        assert history.page(cursor=old_cursor, target=one, target_port="Run") == old_continued
        assert durable_rows(runtime.workspace.database) == before
        assert (tmp_path / "effects.txt").read_bytes() == effects


def test_port_cursor_refusals_preserve_saved_cursor_and_legacy_meaning(tmp_path):
    with open_workspace(tmp_path) as runtime:
        leaf = action_pair(runtime)
        wrapper = action_composition(runtime, leaf, "Run")
        group = edit(runtime, page(runtime), [add("group", wrapper)])["refs"]["group"]
        root = submit_port(runtime, group, "start", "group")
        history = RunHistory(runtime.workspace)
        children = history.page(parent=root)["records"]
        child_node = children[0]["target"]["node"]
        selection = {"status": "succeeded", "target": child_node, "parent": root, "target_port": "run"}
        cursor = history.page(limit=1, **selection)["next_cursor"]
        assert set(cursor) == {"version", "workspace", "through", "before", "status", "target", "parent", "target_port"}
        assert cursor["version"] == 3
        before = durable_rows(runtime.workspace.database)
        effects = (tmp_path / "effects.txt").read_bytes()
        expected = history.page(cursor=cursor, **selection)
        malformed = [{key: value for key, value in cursor.items() if key != field} for field in cursor]
        malformed += [{**cursor, key: value} for key, value in (
            ("version", 1), ("version", 2), ("version", 4), ("version", True),
            ("workspace", "foreign"), ("through", cursor["through"] + 100),
            ("through", 2**63), ("before", -1), ("before", True), ("before", 1.5),
            ("before", "1"), ("before", cursor["through"] + 1), ("through", False),
            ("target_port", None), ("target_port", ""), ("target_port", []), ("target_port", "\ud800"),
            ("parent", []), ("target", {}), ("status", []), ("extra", "private-test-value"))]
        cases = [{**selection, "cursor": invalid} for invalid in malformed]
        cases += [{**selection, "cursor": cursor, key: value} for key, value in (
            ("target_port", None), ("target_port", "Run"), ("status", "failed"),
            ("target", None), ("parent", None), ("parent", "root"))]
        for args in cases:
            untouched = deepcopy(args)
            with pytest.raises(ApiError) as caught:
                history.page(**args)
            assert caught.value.error["code"] == "invalid_selection"
            assert "private-test-value" not in json.dumps(caught.value.error)
            assert args == untouched
            assert durable_rows(runtime.workspace.database) == before
        # Saved old-format fixtures retain all ports, even on the same node.
        base = {key: value for key, value in cursor.items() if key not in ("parent", "target_port")}
        base.update(version=1, status=None, target=child_node, before=cursor["through"])
        v2 = {**base, "version": 2, "parent": root}
        for legacy, parent in ((base, None), (v2, root)):
            records = history.page(cursor=legacy, target=child_node, parent=parent)["records"]
            assert [record["ref"] for record in records] == [record["ref"] for record in children]
            assert [record["target"]["port"] for record in records] == ["Run", "run", "run"]
            with pytest.raises(ApiError) as caught:
                history.page(cursor=legacy, target=child_node, parent=parent, target_port="run")
            assert caught.value.error["code"] == "invalid_selection"
        assert history.page(cursor=cursor, **selection) == expected
        assert len(history.page(**selection)["records"]) == 2
        assert (tmp_path / "effects.txt").read_bytes() == effects
        assert durable_rows(runtime.workspace.database) == before
    with open_workspace(tmp_path / "foreign") as runtime:
        with pytest.raises(ApiError) as caught:
            RunHistory(runtime.workspace).page(cursor=cursor, target_port="run")
        assert caught.value.error["code"] == "invalid_selection"


def test_invalid_port_text_fails_before_sql_and_native_failures_remain_visible(tmp_path, monkeypatch):
    class StringSubclass(str):
        pass

    with open_workspace(tmp_path) as runtime:
        history = RunHistory(runtime.workspace)
        before = durable_rows(runtime.workspace.database)

        def forbidden():
            pytest.fail("Invalid port text must fail before SQL")

        with monkeypatch.context() as patch:
            patch.setattr(runtime.workspace, "read", forbidden)
            for value in ("", True, False, 3, 1.5, [], {}, b"run", StringSubclass("run"), "\ud800"):
                with pytest.raises(ApiError) as caught:
                    history.page(target_port=value)
                assert caught.value.error["code"] == "invalid_selection"
                assert caught.value.error["refs"] == caught.value.error["evidence"] == []
            for value in ("x" * MAX_BYTES, "雪" * (MAX_BYTES // 3)):
                with pytest.raises(ApiError) as caught:
                    history.page(target_port=value)
                assert caught.value.error["code"] == "size_limit"
        assert history.page(target_port="unknown")["records"] == []
        assert durable_rows(runtime.workspace.database) == before
        # A real SQLite connection failure, not a fake empty history result.
        database = runtime.workspace.database
        runtime.workspace.database = tmp_path / "missing-directory" / "workspace.sqlite3"
        try:
            with pytest.raises(sqlite3.OperationalError):
                history.page(target_port="run")
        finally:
            runtime.workspace.database = database
    with pytest.raises(ApiError) as caught:
        history.page(target_port="run")
    assert caught.value.error["code"] == "interrupted"


def test_empty_history_and_edits_do_not_create_executions(tmp_path):
    with open_workspace(tmp_path) as runtime:
        history = RunHistory(runtime.workspace)
        assert history.page()["records"] == []
        output = node(runtime)
        assert runtime.evaluate({"node": output, "port": "value"})["error"]["code"] == "activation_required"
        snapshot = runtime.inspect(output)
        receipt = command(runtime, "object.rename", {"target": output,
            "expected_revision": snapshot["body"]["metadata_revision"], "name": "Renamed"}, "edit-only")
        assert history.page() == {"records": [], "next_cursor": None,
                                  "through": receipt["cursor"]}
        assert history.receipt("edit-only")["disposition"] == "accepted"
        assert history.receipt("not-recorded") is None


def test_summaries_match_persisted_execution_and_replay_is_not_another_run(tmp_path):
    with open_workspace(tmp_path) as runtime:
        history = RunHistory(runtime.workspace)
        output = node(runtime, '''
from pathlib import Path
def execute(context, inputs):
    path = Path(context.runtime.workspace.path) / "effects.txt"
    with path.open("a", encoding="utf-8") as stream: stream.write("effect\\n")
    return {"value":{"kind":"text","value":"sensitive-test-payload" * 10000}}
''', effects=["local_commit"])
        receipt = submit(runtime, output, "play-1")
        execution = receipt["refs"]["execution"]
        snapshot = runtime.inspect(execution)
        before = durable_rows(runtime.workspace.database)
        record = history.get(execution)
        assert record["execution_id"] == execution["object"]
        assert record["ref"] == execution
        assert record["revision"] == snapshot["revision"]
        for key in ("command_id", "target", "definition", "parent", "status", "dispatch"):
            assert record[key] == snapshot["body"][key]
        assert record["status"] == "succeeded"
        assert record["dispatch"] == "observed"
        assert record["error_code"] is None
        assert record["receipt"] == {"command_id": "play-1", "disposition": "accepted",
            "refs": {"execution": execution}, "cursor": receipt["cursor"], "error_code": None}
        assert record["timings"] == {"accepted_at": None, "started_at": None,
                                    "finished_at": None, "duration_ms": None}
        assert record["created_sequence"] < record["observed_sequence"]
        result = history.page()
        assert result["records"] == [record]
        assert result["next_cursor"] is None
        exported = json.dumps(result, allow_nan=False)
        assert "sensitive-test-payload" not in exported
        assert len(exported) < 3000
        assert durable_rows(runtime.workspace.database) == before
        record["receipt"]["refs"].clear()
        record["target"]["port"] = "changed locally"
        assert history.get(execution) == result["records"][0]
        assert submit(runtime, output, "play-1") == receipt
        assert len(history.page()["records"]) == 1
        assert (tmp_path / "effects.txt").read_text() == "effect\n"


def test_failed_and_rejected_commands_keep_acceptance_separate_from_outcome(tmp_path):
    with open_workspace(tmp_path) as runtime:
        history = RunHistory(runtime.workspace)
        output = node(runtime, 'def execute(context, inputs): return {"undeclared":{"kind":"text","value":"x"}}')
        accepted = submit(runtime, output, "bad-result")
        failed = history.get(accepted["refs"]["execution"])
        assert failed["status"] == "failed"
        assert failed["error_code"] == "invalid_result"
        assert failed["receipt"]["disposition"] == "accepted"
        rejected = runtime.invoke({"id": "bad-port", "op": "execution.submit", "args": {
            "target": {"node": output, "port": "absent"},
            "expected_definition": runtime.inspect(output)["body"]["definition"]["revision"],
            "inputs": {}, "parent": None}})
        assert rejected["disposition"] == "rejected"
        assert history.receipt("bad-port") == {"command_id": "bad-port", "disposition": "rejected",
            "refs": {}, "cursor": rejected["cursor"], "error_code": "missing_port"}
        assert history.page(status="failed")["records"] == [failed]
        assert history.page(status="succeeded")["records"] == []
        assert len(history.page()["records"]) == 1


def test_pages_are_bounded_newest_first_filtered_and_stable_after_new_runs(tmp_path):
    with open_workspace(tmp_path) as runtime:
        history = RunHistory(runtime.workspace)
        first, second = node(runtime), node(runtime)
        expected = [submit(runtime, first if index % 2 else second, f"play-{index}")["refs"]["execution"]
                    for index in range(7)]
        first_page = history.page(limit=2)
        cursor = json.loads(json.dumps(first_page["next_cursor"]))
        assert [item["ref"] for item in first_page["records"]] == expected[-1:-3:-1]
        newer = submit(runtime, first, "newer")["refs"]["execution"]
        records = list(first_page["records"])
        while cursor is not None:
            result = history.page(limit=2, cursor=cursor)
            assert result["through"] == first_page["through"]
            assert len(result["records"]) <= 2
            records.extend(result["records"])
            cursor = result["next_cursor"]
        assert [item["ref"] for item in records] == expected[::-1]
        assert history.page(limit=1)["records"][0]["ref"] == newer
        selected = history.page(limit=1, status="succeeded", target=second)
        found = list(selected["records"])
        while selected["next_cursor"] is not None:
            selected = history.page(limit=1, cursor=selected["next_cursor"], status="succeeded", target=second)
            found.extend(selected["records"])
        assert [item["ref"] for item in found] == expected[::2][::-1]


def test_composition_children_keep_their_own_execution_ids_and_parent_slots(tmp_path):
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
        receipt = submit(runtime, root, "root-run")
        child, parent = RunHistory(runtime.workspace).page()["records"]
        assert parent["ref"] == receipt["refs"]["execution"]
        assert parent["parent"] is None
        assert parent["definition"] == wrapper
        assert child["execution_id"] != parent["execution_id"]
        assert child["parent"] == {"execution": parent["ref"], "edge": "visit", "iteration": 0}
        assert child["definition"] == leaf
        assert child["status"] == parent["status"] == "succeeded"
        assert child["created_sequence"] > parent["created_sequence"]
        assert parent["observed_sequence"] > child["observed_sequence"]
        # Creation order stays stable even though the enclosing run finishes last.
        assert child == RunHistory(runtime.workspace).get(child["ref"])


def test_root_and_direct_child_filters_use_captured_occurrences_and_repeat_slots(tmp_path, monkeypatch):
    with open_workspace(tmp_path) as runtime:
        snapshots = capture_executions(runtime, monkeypatch)
        sink = tmp_path / "body.txt"
        output = repeat_graph(runtime, runtime.sources, sink)
        roots = [submit(runtime, output, f"repeat-{index}",
                        {"seed": {"kind": "json", "value": {}}})["refs"]["execution"] for index in range(2)]
        assert len(snapshots) == 10  # Each root has two bodies, each with one leaf.
        before = durable_rows(runtime.workspace.database)
        sentinel = sink.read_bytes()
        assert sink.read_text() == "body\n" * 4
        history = RunHistory(runtime.workspace)

        def browse(expected, **filters):
            result = history.page(limit=1, **filters)
            records = list(result["records"])
            through = result["through"]
            while result["next_cursor"] is not None:
                if filters.get("parent") is None:
                    assert result["next_cursor"]["version"] == 1
                    assert "parent" not in result["next_cursor"]
                else:
                    assert result["next_cursor"]["version"] == 2
                    assert result["next_cursor"]["parent"] == filters["parent"]
                result = history.page(limit=1, cursor=json.loads(json.dumps(result["next_cursor"])), **filters)
                assert result["through"] == through
                assert len(result["records"]) <= 1
                records.extend(result["records"])
            assert [record["ref"] for record in records] == expected
            for record in records:
                assert_snapshot(record, snapshots[record["execution_id"]])
            return records

        browse(roots[::-1], parent="root")
        browse(roots[::-1], parent="root", status="failed", target=output)
        browse([], parent="root", status="succeeded")
        creation_order = []
        for root in roots:
            bodies = [snapshot for snapshot in snapshots.values()
                      if snapshot["body"]["parent"] is not None
                      and snapshot["body"]["parent"]["execution"] == root]
            assert [body["body"]["parent"] for body in bodies] == [
                {"execution": root, "edge": "body", "iteration": index} for index in range(2)]
            body_refs = [body["ref"] for body in bodies]
            browse(body_refs[::-1], parent=root)
            body_target = bodies[0]["body"]["target"]["node"]
            assert bodies[1]["body"]["target"]["node"] == body_target
            browse(body_refs[::-1], parent=root, target=body_target, status="succeeded")
            browse([], parent=root, target=body_target, status="failed")
            browse([], parent=root, target=output)
            creation_order.append(root)
            for index, body in enumerate(bodies):
                leaves = [snapshot for snapshot in snapshots.values()
                          if snapshot["body"]["parent"] is not None
                          and snapshot["body"]["parent"]["execution"] == body["ref"]]
                assert len(leaves) == 1
                leaf = leaves[0]
                assert leaf["body"]["parent"] == {
                    "execution": body["ref"], "edge": "step", "iteration": index}
                browse([leaf["ref"]], parent=body["ref"])
                browse([], parent=leaf["ref"])
                creation_order.extend([body["ref"], leaf["ref"]])
        browse(creation_order[::-1])
        browse(creation_order[::-1], parent=None)
        assert durable_rows(runtime.workspace.database) == before
        assert sink.read_bytes() == sentinel


def test_parent_cursor_keeps_revisions_during_child_completion_new_occurrence_and_reopen(tmp_path):
    with open_workspace(tmp_path) as runtime:
        leaf = definition(runtime, runtime.sources, '''
def execute(context, inputs):
    context.runtime.executions.append(context.execution)
    if len(context.runtime.executions) == 1:
        context.runtime.entered.set()
        if not context.runtime.finish.wait(10): raise RuntimeError("test deadline")
    return {}
''', [port("run", "in", action=True)], "explicit")
        wrapper = composition(runtime, [("first", leaf), ("second", leaf)])
        output = edit(runtime, page(runtime), [add("wrapper", wrapper)])["refs"]["wrapper"]
        runtime.executions, runtime.entered, runtime.finish = [], Event(), Event()
        history = RunHistory(runtime.workspace)
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(submit, runtime, output, "paused-root")
            try:
                assert runtime.entered.wait(10)
                first = runtime.executions[0]
                root = runtime.inspect(first)["body"]["parent"]["execution"]
                # Fill the other valid direct slot through the public command
                # boundary while the first leaf is running. The composition's
                # later visit uses this same idempotent child command identity.
                second_node = runtime.inspect(output)["body"]["children"]["second"]
                second = submit(runtime, second_node, f"{root['object']}:second:0",
                    parent={"execution": root, "edge": "second", "iteration": 0})["refs"]["execution"]
                assert runtime.executions == [first, second]
                snapshots = [runtime.inspect(ref) for ref in (first, second)]
                assert snapshots[1]["body"]["parent"]["execution"] == root
                assert snapshots[0]["body"]["status"] == "running"
                assert snapshots[1]["body"]["status"] == "succeeded"
                initial = history.page(limit=1, parent=root)
                assert_snapshot(initial["records"][0], snapshots[1])
                # This filtered traversal must retain its running revision too.
                selected_target = snapshots[0]["body"]["target"]["node"]
                running = history.page(parent=root, status="running", target=selected_target)
                assert [record["ref"] for record in running["records"]] == [first]
                cursor = json.loads(json.dumps(initial["next_cursor"]))
                root_initial = history.page(limit=1, parent="root")
                assert [record["ref"] for record in root_initial["records"]] == [root]
                # A new occurrence of the same composition has separate children.
                newer = submit(runtime, output, "new-root")["refs"]["execution"]
                runtime.finish.set()
                assert future.result(timeout=10)["refs"]["execution"] == root
            finally:
                runtime.finish.set()
        before = durable_rows(runtime.workspace.database)
        continuation = history.page(limit=1, cursor=cursor, parent=root)
        assert continuation["next_cursor"] is None
        assert continuation["through"] == initial["through"]
        assert_snapshot(continuation["records"][0], snapshots[0])
        combined = initial["records"] + continuation["records"]
        assert [record["ref"] for record in combined] == [second, first]
        fresh = history.page(parent=root)
        assert [record["ref"] for record in fresh["records"]] == [second, first]
        for record in fresh["records"]:
            assert_snapshot(record, runtime.inspect(record["ref"]))
        assert fresh["records"][1]["status"] == "succeeded"
        assert fresh["records"][1]["revision"] != combined[1]["revision"]
        assert history.page(parent=root, status="running", target=selected_target)["records"] == []
        assert [record["ref"] for record in history.page(parent="root")["records"]] == [newer, root]
        assert durable_rows(runtime.workspace.database) == before
    with open_workspace(tmp_path) as runtime:
        before = durable_rows(runtime.workspace.database)
        assert RunHistory(runtime.workspace).page(limit=1, cursor=cursor, parent=root) == continuation
        assert durable_rows(runtime.workspace.database) == before


def test_active_statuses_and_page_snapshot_survive_later_completion(tmp_path, monkeypatch):
    with open_workspace(tmp_path) as runtime:
        history = RunHistory(runtime.workspace)
        output = node(runtime, '''
def execute(context, inputs):
    context.runtime.entered.set()
    if not context.runtime.finish.wait(10): raise RuntimeError("test deadline")
    return {"value":{"kind":"text","value":"done"}}
''')
        runtime.entered, runtime.finish = Event(), Event()
        accepted, start = Event(), Event()
        original_run = runtime._run

        def pause_after_acceptance(*args):
            accepted.set()
            assert start.wait(10), "test did not release accepted execution"
            return original_run(*args)

        monkeypatch.setattr(runtime, "_run", pause_after_acceptance)
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(submit, runtime, output, "active")
            try:
                assert accepted.wait(10)
                ref = history.receipt("active")["refs"]["execution"]
                assert history.get(ref)["status"] == "accepted"
                start.set()
                assert runtime.entered.wait(10)
                assert history.get(ref)["status"] == "running"
                # Add a later completed run without blocking the ordinary leaf.
                quick = node(runtime)
                monkeypatch.setattr(runtime, "_run", original_run)
                submit(runtime, quick, "quick")
                old = history.page(limit=1)
                running = history.page(status="running")
                assert [item["ref"] for item in running["records"]] == [ref]
                runtime.finish.set()
                assert future.result(timeout=10)["disposition"] == "accepted"
                assert history.get(ref)["status"] == "succeeded"
                continuation = history.page(limit=1, cursor=old["next_cursor"])
                assert continuation["records"][0]["ref"] == ref
                assert continuation["records"][0]["status"] == "running"
                assert history.page(status="running")["records"] == []
            finally:
                start.set()
                runtime.finish.set()


def test_reopen_preserves_records_cursors_and_queries_do_not_replay(tmp_path):
    with open_workspace(tmp_path) as runtime:
        output = node(runtime)
        refs = [submit(runtime, output, f"run-{index}")["refs"]["execution"] for index in range(3)]
        history = RunHistory(runtime.workspace)
        initial = history.page(limit=1)
        expected = history.page(limit=2, cursor=initial["next_cursor"])
        receipt = history.receipt("run-0")
    with open_workspace(tmp_path) as runtime:
        history = RunHistory(runtime.workspace)
        before = durable_rows(runtime.workspace.database)
        assert history.page(limit=2, cursor=initial["next_cursor"]) == expected
        assert history.receipt("run-0") == receipt
        assert history.get(refs[0])["status"] == "succeeded"
        assert durable_rows(runtime.workspace.database) == before


@pytest.mark.parametrize("filters", [(), ("status",), ("target",), ("status", "target")])
def test_all_parent_pages_preserve_version_one_cursor_contract(tmp_path, filters):
    with open_workspace(tmp_path) as runtime:
        output = node(runtime)
        refs = [submit(runtime, output, f"run-{index}")["refs"]["execution"] for index in range(3)]
        selection = {key: value for key, value in {"status": "succeeded", "target": output}.items()
                     if key in filters}
        history = RunHistory(runtime.workspace)
        before = durable_rows(runtime.workspace.database)
        first = history.page(limit=1, **selection)
        assert first == history.page(limit=1, parent=None, **selection)
        cursor = first["next_cursor"]
        assert cursor["version"] == 1
        assert set(cursor) == {"version", "workspace", "through", "before", "status", "target"}
        with pytest.raises(ApiError) as caught:
            history.page(cursor={**cursor, "version": 2}, **selection)
        assert caught.value.error["code"] == "invalid_selection"
        continued = history.page(limit=1, cursor=cursor, **selection)
        assert [record["ref"] for record in continued["records"]] == [refs[1]]
        assert continued["through"] == first["through"]
        assert continued["next_cursor"]["version"] == 1
        assert "parent" not in continued["next_cursor"]
        assert durable_rows(runtime.workspace.database) == before


def test_legacy_cursor_keeps_all_occurrences_and_original_status_target_filters(tmp_path):
    with open_workspace(tmp_path) as runtime:
        leaf = definition(runtime, runtime.sources, 'def execute(context, inputs): return {}',
                          [port("run", "in", action=True)], "explicit")
        wrapper = composition(runtime, [("leaf", leaf)])
        output = edit(runtime, page(runtime), [add("wrapper", wrapper)])["refs"]["wrapper"]
        roots = [submit(runtime, output, f"root-{index}")["refs"]["execution"] for index in range(3)]
        with closing(sqlite3.connect(runtime.workspace.database)) as connection:
            children = [runtime.workspace.ref(connection.execute(
                "SELECT child FROM slots WHERE parent=?", (root["object"],)).fetchone()[0]) for root in roots]
        history = RunHistory(runtime.workspace)
        start = history.page(limit=1)
        # Version 1 has no parent field, including when status/target are used.
        legacy = {key: value for key, value in start["next_cursor"].items() if key != "parent"}
        legacy["version"] = 1
        selected = history.page(limit=1, status="succeeded", target=output)
        filtered = {key: value for key, value in selected["next_cursor"].items() if key != "parent"}
        filtered["version"] = 1
        expected = [roots[2], children[1], roots[1], children[0], roots[0]]
        snapshots = {ref["object"]: runtime.inspect(ref) for ref in expected}
    with open_workspace(tmp_path) as runtime:
        before = durable_rows(runtime.workspace.database)
        history = RunHistory(runtime.workspace)
        continued = history.page(cursor=legacy)
        assert [record["ref"] for record in continued["records"]] == expected
        for record in continued["records"]:
            assert_snapshot(record, snapshots[record["execution_id"]])
        assert [record["ref"] for record in history.page(
            cursor=filtered, status="succeeded", target=output)["records"]] == roots[1::-1]
        for cursor in (legacy, filtered):
            filters = {"status": cursor["status"], "target": cursor["target"]}
            for parent in ("root", roots[0]):
                with pytest.raises(ApiError) as caught:
                    history.page(cursor=cursor, parent=parent, **filters)
                assert caught.value.error["code"] == "invalid_selection"
        assert durable_rows(runtime.workspace.database) == before


def test_parent_selections_and_changed_cursors_fail_without_writes(tmp_path):
    with open_workspace(tmp_path) as runtime:
        output = repeat_graph(runtime, runtime.sources, tmp_path / "body.txt")
        roots = [submit(runtime, output, f"repeat-{index}",
                        {"seed": {"kind": "json", "value": {}}})["refs"]["execution"] for index in range(2)]
        with closing(sqlite3.connect(runtime.workspace.database)) as connection:
            body_id = connection.execute("SELECT child FROM slots WHERE parent=? LIMIT 1",
                                         (roots[0]["object"],)).fetchone()[0]
        body_target = runtime.inspect(runtime.workspace.ref(body_id))["body"]["target"]["node"]
        history = RunHistory(runtime.workspace)
        before = durable_rows(runtime.workspace.database)
        sentinel = (tmp_path / "body.txt").read_bytes()
        malformed = [True, False, 0, 1.5, float("nan"), "", "children", [], (), set(), object(),
                     {}, {"workspace": runtime.workspace.id}, {"workspace": 4, "object": "id"},
                     {**roots[0], "object": ""}, {**roots[0], "extra": "private-test-value"},
                     {**roots[0], "object": object()}, {**roots[0], "object": "\ud800"}]
        cases = [(dict(parent=parent), "invalid_selection") for parent in malformed]
        cases.extend((dict(parent=ref), "missing_reference") for ref in (
            {**roots[0], "workspace": "foreign-workspace"}, runtime.workspace.ref("missing"), output))
        root_cursor = history.page(limit=1, parent="root")["next_cursor"]
        child_cursor = history.page(limit=1, parent=roots[0], status="succeeded",
                                    target=body_target)["next_cursor"]
        assert root_cursor is not None and child_cursor is not None
        assert root_cursor["version"] == child_cursor["version"] == 2
        cases.extend((args, "invalid_selection") for args in (
            {"cursor": root_cursor}, {"cursor": root_cursor, "parent": roots[0]},
            {"cursor": child_cursor, "parent": roots[1], "status": "succeeded", "target": body_target},
            {"cursor": child_cursor, "parent": roots[0], "status": "failed", "target": body_target},
            {"cursor": child_cursor, "parent": roots[0], "status": "succeeded", "target": output},
            {"cursor": child_cursor, "parent": roots[0], "status": "succeeded"}))
        for invalid in ({}, {"version": 2}, {**root_cursor, "version": 3},
                        {**root_cursor, "version": 1}, {**root_cursor, "parent": []},
                        {**root_cursor, "parent": {**roots[0], "extra": "private-test-value"}},
                        {key: value for key, value in root_cursor.items() if key != "parent"}):
            cases.append(({"cursor": invalid, "parent": "root"}, "invalid_selection"))
        for args, code in cases:
            with pytest.raises(ApiError) as caught:
                history.page(**args)
            assert caught.value.error["code"] == code
            assert "private-test-value" not in json.dumps(caught.value.error)
            assert durable_rows(runtime.workspace.database) == before
        assert (tmp_path / "body.txt").read_bytes() == sentinel


def test_parent_browsing_projects_in_sql_without_loading_payloads_or_replaying_effects(tmp_path, monkeypatch):
    with open_workspace(tmp_path) as runtime:
        snapshots = capture_executions(runtime, monkeypatch)
        leaf = definition(runtime, runtime.sources, '''
from pathlib import Path

def execute(context, inputs):
    with (Path(context.runtime.workspace.path) / "effects.txt").open("a") as stream:
        stream.write("effect\\n")
    return {"value":{"kind":"text","value":"retained-private-payload" * 10000}}
''', [port("run", "in", action=True), port("value")], "explicit", ["local_commit"])
        wrapper = composition(runtime, [("first", leaf), ("second", leaf)], effects=["local_commit"])
        output = edit(runtime, page(runtime), [add("wrapper", wrapper)])["refs"]["wrapper"]
        root = submit(runtime, output, "effect-root")["refs"]["execution"]
        children = [snapshot["ref"] for snapshot in snapshots.values() if snapshot["body"]["parent"] is not None]
        assert len(children) == 2
        before = durable_rows(runtime.workspace.database)
        sentinel = (tmp_path / "effects.txt").read_bytes()
        assert (tmp_path / "effects.txt").read_text() == "effect\n" * 2
        from plaina.api import decode
        decoded = []

        def summary_only(data):
            assert b"retained-private-payload" not in data
            value = decode(data)
            assert not {"inputs", "outputs", "closure"}.intersection(value)
            decoded.append(value)
            return value

        def forbid_body_decode(data):
            pytest.fail("Browsing must not load canonical bodies through Workspace")

        monkeypatch.setattr("plaina.run_history.decode", summary_only)
        monkeypatch.setattr("plaina.workspace.decode", forbid_body_decode)
        history = RunHistory(runtime.workspace)
        assert_snapshot(history.page(parent="root")["records"][0], snapshots[root["object"]])
        initial = history.page(limit=1, parent=root)
        continued = history.page(cursor=initial["next_cursor"], parent=root)
        records = initial["records"] + continued["records"]
        assert [record["ref"] for record in records] == children[::-1]
        for record in records:
            assert_snapshot(record, snapshots[record["execution_id"]])
        for child in children:
            assert history.page(parent=child)["records"] == []
        assert decoded
        assert durable_rows(runtime.workspace.database) == before
        assert (tmp_path / "effects.txt").read_bytes() == sentinel


def test_real_process_crash_remains_interrupted_with_unknown_dispatch(tmp_path):
    with open_workspace(tmp_path) as runtime:
        output = node(runtime, '''
from pathlib import Path
import os
def execute(context, inputs):
    path = Path(context.runtime.workspace.path) / "effects.txt"
    with path.open("a", encoding="utf-8") as stream:
        stream.write("attempted\\n")
        stream.flush()
        os.fsync(stream.fileno())
    os._exit(23)
''', effects=["local_commit"])
        leaf = runtime.inspect(output)["body"]["definition"]
        wrapper = composition(runtime, [("effect", leaf)], effects=["local_commit"])
        output = edit(runtime, page(runtime), [add("wrapper", wrapper)])["refs"]["wrapper"]
        request = {"id": "crash", "op": "execution.submit", "args": {
            "target": {"node": output, "port": "run"},
            "expected_definition": runtime.inspect(output)["body"]["definition"]["revision"],
            "inputs": {}, "parent": None}}
    script = '''
import json, sys
from plaina.runtime import open_workspace
with open_workspace(sys.argv[1]) as runtime: runtime.invoke(json.loads(sys.argv[2]))
'''
    result = subprocess.run([sys.executable, "-c", script, str(tmp_path), json.dumps(request)],
                            capture_output=True, text=True, timeout=20,
                            creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0)
    assert result.returncode == 23, result.stderr
    with open_workspace(tmp_path) as runtime:
        history = RunHistory(runtime.workspace)
        with closing(sqlite3.connect(runtime.workspace.database)) as connection:
            root = json.loads(connection.execute("SELECT body FROM receipts WHERE id='crash'").fetchone()[0])[
                "refs"]["execution"]
            child = runtime.workspace.ref(connection.execute(
                "SELECT child FROM slots WHERE parent=?", (root["object"],)).fetchone()[0])
        snapshot = runtime.inspect(child)
        before = durable_rows(runtime.workspace.database)
        sentinel = (tmp_path / "effects.txt").read_bytes()
        record = history.page(parent=root)["records"][0]
        assert_snapshot(record, snapshot)
        assert history.page(parent=root, target_port="run")["records"] == [record]
        assert history.page(parent=root, target_port="Run")["records"] == []
        assert record["status"] == "interrupted"
        assert record["dispatch"] == "unknown"
        assert record["error_code"] == "dispatch_unknown"
        assert record["receipt"]["disposition"] == "accepted"
        assert history.get(record["ref"]) == record
        roots = history.page(parent="root")["records"]
        assert [record["ref"] for record in roots] == [root]
        assert roots[0]["status"] == "interrupted"
        assert history.page(parent=child)["records"] == []
        assert history.page(status="succeeded")["records"] == []
        assert history.page(status="succeeded", target_port="run")["records"] == []
        assert durable_rows(runtime.workspace.database) == before
        assert (tmp_path / "effects.txt").read_bytes() == sentinel
    assert (tmp_path / "effects.txt").read_text() == "attempted\n"


@pytest.mark.parametrize("limit", [0, -1, 1001, True, 1.5, "10", None])
def test_invalid_page_limits_fail_explicitly(tmp_path, limit):
    with open_workspace(tmp_path) as runtime:
        with pytest.raises(ApiError) as caught:
            RunHistory(runtime.workspace).page(limit=limit)
        assert caught.value.error["code"] == "invalid_selection"


def test_invalid_filters_references_cursors_and_closed_owner_are_visible(tmp_path):
    with open_workspace(tmp_path) as runtime:
        history = RunHistory(runtime.workspace)
        output = node(runtime)
        for index in range(2):
            submit(runtime, output, f"play-{index}")
        cursor = history.page(limit=1)["next_cursor"]
        invalid_cursors = ["not-a-cursor", {}, {**cursor, "version": True},
            {**cursor, "workspace": "elsewhere"}, {**cursor, "before": -1},
            {**cursor, "before": True}, {**cursor, "through": 2**63},
            {**cursor, "through": "9" * 5000}, {**cursor, "through": cursor["through"] + 100},
            {**cursor, "before": cursor["through"] + 1}, {**cursor, "extra": 1}]
        for invalid in invalid_cursors:
            with pytest.raises(ApiError) as caught:
                history.page(cursor=invalid)
            assert caught.value.error["code"] == "invalid_selection"
        for args in ({"status": "complete"}, {"status": []}, {"target": {}},
                     {"cursor": cursor, "status": "succeeded"},
                     {"cursor": cursor, "target": output}):
            with pytest.raises(ApiError) as caught:
                history.page(**args)
            assert caught.value.error["code"] == "invalid_selection"
        foreign = {**output, "workspace": "elsewhere"}
        for ref in (foreign, runtime.workspace.ref("absent"), output):
            with pytest.raises(ApiError) as caught:
                history.get(ref)
            assert caught.value.error["code"] == "missing_reference"
        with pytest.raises(ApiError) as caught:
            history.page(target=foreign)
        assert caught.value.error["code"] == "missing_reference"
        for command_id in (None, "", [], True):
            with pytest.raises(ApiError) as caught:
                history.receipt(command_id)
            assert caught.value.error["code"] == "invalid_selection"
    with pytest.raises(ApiError) as caught:
        history.page()
    assert caught.value.error["code"] == "interrupted"
