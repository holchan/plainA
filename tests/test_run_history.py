"""History witnesses use real Runtime commands, SQLite commits and host reopen."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
import sqlite3
import subprocess
import sys
from threading import Event

import pytest

from plaina.api import ApiError
from plaina.run_history import RunHistory
from plaina.runtime import open_workspace
from test_runtime import EMPTY_STATE, add, command, definition, edit, page, port, put, submit


def node(runtime, source='def execute(context, inputs): return {"value":{"kind":"text","value":"done"}}',
         *, effects=()):
    leaf = definition(runtime, runtime.sources, source,
                      [port("run", "in", action=True), port("value")], "explicit", effects)
    return edit(runtime, page(runtime), [add("output", leaf)])["refs"]["output"]


def durable_rows(database):
    with closing(sqlite3.connect(database)) as connection:
        return list(connection.iterdump())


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
        before = durable_rows(runtime.workspace.database)
        record = history.page()["records"][0]
        assert record["status"] == "interrupted"
        assert record["dispatch"] == "unknown"
        assert record["error_code"] == "dispatch_unknown"
        assert record["receipt"]["disposition"] == "accepted"
        assert history.get(record["ref"]) == record
        assert history.page(status="succeeded")["records"] == []
        assert durable_rows(runtime.workspace.database) == before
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
