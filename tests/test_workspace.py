import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing

import pytest

from plaina.api import ApiError
from plaina.runtime import open_workspace
from test_runtime import (JSON, MemorySources, add, command, core, definition, edit,
                          page, port, saved, submit)


def test_state_cas_name_and_draft_revisions_are_independent(tmp_path):
    sources = MemorySources()
    with open_workspace(tmp_path / "w", sources=sources) as runtime:
        root, refs = core(runtime, sources, tmp_path / "sink.txt")
        before = runtime.inspect(root)
        command(runtime, "object.rename", {"target": root,
            "expected_revision": before["body"]["metadata_revision"], "name": "Board research"})
        assert runtime.inspect(root)["body"]["name"] == "Board research"
        assert runtime.inspect(root)["body"]["graph_revision"] == before["body"]["graph_revision"]
        assert runtime.read({"kind": "state_current", "instance": refs["a"]})["value"]["value"] == {"text": "alpha"}
        request = {"id": "draft", "op": "state.compare_set", "args": {
            "instance": refs["a"], "expected_revision": "s0", "value": {"text": "Unsent name"}}}
        accepted = runtime.invoke(request)
        assert accepted["error"] is None
        request["id"] = "stale-draft"
        assert runtime.invoke(request)["error"]["code"] == "conflict"
        request["id"] = "invalid-draft"
        request["args"]["expected_revision"] = runtime.inspect(refs["a"])["body"]["state_revision"]
        request["args"]["value"] = {"wrong": 1}
        assert runtime.invoke(request)["error"]["code"] == "invalid_state"
        assert runtime.read({"kind": "state_current", "instance": refs["a"]})["value"]["value"] == {"text": "Unsent name"}
        assert not (tmp_path / "sink.txt").exists()


def test_two_cas_writers_publish_exactly_one_value(tmp_path):
    sources = MemorySources()
    with open_workspace(tmp_path / "w", sources=sources) as runtime:
        _, refs = core(runtime, sources, tmp_path / "sink.txt")
        requests = [{"id": value, "op": "state.compare_set", "args": {
            "instance": refs["a"], "expected_revision": "s0", "value": {"text": value}}}
            for value in ("first", "second")]
        with ThreadPoolExecutor(max_workers=2) as executor:
            receipts = list(executor.map(runtime.invoke, requests))
        assert sorted(receipt["disposition"] for receipt in receipts) == ["accepted", "rejected"]
        winner = next(receipt["command_id"] for receipt in receipts if receipt["error"] is None)
        assert runtime.read({"kind": "state_current", "instance": refs["a"]})["value"]["value"] == {"text": winner}


def test_changes_are_bounded_hints_and_snapshots_are_detached(tmp_path):
    with open_workspace(tmp_path) as runtime:
        root = page(runtime)
        snapshot = runtime.inspect(root)
        snapshot["body"]["name"] = "local mutation"
        assert runtime.inspect(root)["body"]["name"] == "Research"
        command(runtime, "object.rename", {"target": root, "expected_revision": snapshot["body"]["metadata_revision"], "name": "Renamed"})
        hints = runtime.changes(snapshot["cursor"], 1)
        assert len(hints["changes"]) == 1
        assert hints["changes"][0]["ref"] == root
        assert hints["changes"][0]["kind"] == "instance"
        assert runtime.changes("another-workspace:1")["reset"] is True
        assert runtime.changes(runtime.workspace.id + ":999999")["reset"] is True
        assert runtime.changes(None, 0)["error"]["code"] == "invalid_command"


@pytest.mark.parametrize("suffix", ["\u00b2", "\u0661", "\uff11", "9" * 4500, "0" * 4500,
                                   "999999999999999999999", "", "-1", "+1", "1.0"],
                         ids=["superscript", "arabic", "fullwidth", "oversized-nines", "oversized-zeros",
                              "future", "empty", "negative", "positive-sign", "decimal"])
def test_invalid_change_cursors_reset_without_conversion_errors(tmp_path, suffix):
    with open_workspace(tmp_path) as runtime:
        root = page(runtime)
        current = runtime.inspect(root)["cursor"]
        assert runtime.changes(runtime.workspace.id + ":" + suffix) == {
            "changes": [], "cursor": current, "reset": True}
        assert runtime.changes(current) == {"changes": [], "cursor": current, "reset": False}


def test_reopen_decodes_only_unfinished_executions_as_history_grows(tmp_path, monkeypatch):
    import plaina.workspace as workspace_module
    from plaina.api import decode as original_decode

    sources = MemorySources()
    terminal = {}
    for count in (8, 32):
        with open_workspace(tmp_path, sources=sources) as runtime:
            if count == 8:
                leaf = definition(runtime, sources,
                    'def execute(context, inputs): return {"value":{"kind":"text","value":"x" * 65536}}',
                    [port("run", "in", action=True), port("value")], "explicit")
                node = edit(runtime, page(runtime), [add("large", leaf)])["refs"]["large"]
            for index in range(len(terminal), count):
                ref = submit(runtime, node, f"history-{index}")["refs"]["execution"]
                terminal[ref["object"]] = runtime.inspect(ref)["body"]
            database = runtime.workspace.database
        with closing(sqlite3.connect(database)) as db:
            before = db.execute("SELECT * FROM revisions ORDER BY object_id,kind,revision").fetchall()
            original_rows = db.execute("SELECT * FROM objects WHERE kind='execution' ORDER BY id").fetchall()
        decoded = []

        def observe(data):
            value = original_decode(data)
            if isinstance(value, dict) and value.get("kind") == "execution":
                decoded.append(value["status"])
            return value

        with monkeypatch.context() as patch:
            patch.setattr(workspace_module, "decode", observe)
            with open_workspace(tmp_path, sources=sources):
                pass
        assert decoded == []
        with closing(sqlite3.connect(database)) as db:
            assert db.execute("SELECT * FROM objects WHERE kind='execution' ORDER BY id").fetchall() == original_rows
            assert db.execute("SELECT * FROM revisions ORDER BY object_id,kind,revision").fetchall() == before

    # Simulate lost-host states through the same transactional record writer.
    with open_workspace(tmp_path, sources=sources) as runtime:
        ids = list(terminal)[:2]
        with runtime.workspace.write() as db:
            for ident, status, dispatch in zip(ids, ("accepted", "running"), ("not_dispatched", "unknown")):
                runtime.workspace.put(db, ident, "execution", {**terminal[ident], "status": status,
                    "dispatch": dispatch, "outputs": None})
    decoded.clear()
    with monkeypatch.context() as patch:
        patch.setattr(workspace_module, "decode", observe)
        with open_workspace(tmp_path, sources=sources) as runtime:
            # Opening recovers precisely the two unfinished records.
            assert sorted(decoded) == ["accepted", "running"]
            recovered = [runtime.inspect(runtime.workspace.ref(ident))["body"] for ident in ids]
            assert [body["status"] for body in recovered] == ["interrupted", "interrupted"]
            assert [body["error"]["code"] for body in recovered] == ["interrupted", "dispatch_unknown"]


def test_version_one_migration_recovers_in_batches_and_preserves_completed_evidence(tmp_path, monkeypatch):
    import plaina.workspace as workspace_module
    from plaina.api import decode as original_decode

    sources = MemorySources()
    with open_workspace(tmp_path, sources=sources) as runtime:
        leaf = definition(runtime, sources, 'def execute(context, inputs): return {}',
                          [port("run", "in", action=True)], "explicit")
        node = edit(runtime, page(runtime), [add("leaf", leaf)])["refs"]["leaf"]
        refs = [submit(runtime, node, f"occurrence-{index}")["refs"]["execution"] for index in range(36)]
        with runtime.workspace.write() as db:
            for index, ref in enumerate(refs[:-1]):
                body = runtime.workspace.get(db, ref, "execution")["body"]
                body.update(status="accepted" if index % 2 == 0 else "running", outputs=None,
                            dispatch="not_dispatched" if index % 2 == 0 else "unknown")
                runtime.workspace.put(db, ref["object"], "execution", body)
        database = runtime.workspace.database
    with closing(sqlite3.connect(database)) as db:
        # The v1 layout differs only by the absent derived recovery index/version.
        db.execute("DROP TABLE pending_executions")
        db.execute("PRAGMA user_version=1")
        terminal = db.execute("SELECT * FROM objects WHERE id=?", (refs[-1]["object"],)).fetchall()
        history = db.execute("SELECT * FROM revisions ORDER BY object_id,kind,revision").fetchall()
        db.commit()

    batch_decodes = []
    decoded = []
    original_connect = workspace_module.Workspace._connect

    def connect(workspace):
        db = original_connect(workspace)

        def trace(sql):
            if sql == "BEGIN IMMEDIATE":
                batch_decodes.append(0)

        db.set_trace_callback(trace)
        return db

    def observe(data):
        value = original_decode(data)
        if isinstance(value, dict) and value.get("kind") == "execution":
            decoded.append(value["status"])
            batch_decodes[-1] += 1
        return value

    with monkeypatch.context() as patch:
        patch.setattr(workspace_module.Workspace, "_connect", connect)
        patch.setattr(workspace_module, "decode", observe)
        with open_workspace(tmp_path, sources=sources):
            pass
    assert len(decoded) == 35
    assert set(decoded) == {"accepted", "running"}
    assert max(batch_decodes) <= 32
    with closing(sqlite3.connect(database)) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 2
        assert db.execute("SELECT count(*) FROM pending_executions").fetchone()[0] == 0
        assert db.execute("SELECT * FROM objects WHERE id=?", (refs[-1]["object"],)).fetchall() == terminal
        retained = db.execute("SELECT * FROM revisions ORDER BY object_id,kind,revision").fetchall()
        assert set(history) <= set(retained)
        assert len(retained) == len(history) + 35
        assert all(json.loads(row[0])["status"] == "interrupted" for row in db.execute(
            "SELECT body FROM objects WHERE kind='execution' AND id != ?", (refs[-1]["object"],)))


def test_unsupported_clear_preserves_draft_and_command_conflict_precedes_reads(tmp_path):
    sources = MemorySources()
    with open_workspace(tmp_path / "w", sources=sources) as runtime:
        _, refs = core(runtime, sources, tmp_path / "sink.txt")
        snapshot = runtime.inspect(refs["output"])
        args = {"target": {"node": refs["output"], "port": "run"},
            "expected_definition": snapshot["body"]["definition"]["revision"], "inputs": {}, "parent": None}
        assert runtime.invoke({"id": "clear", "op": "execution.submit", "args": {
            **args, "clear_draft": {"instance": refs["a"], "expected_revision": "s0"}}})["error"]["code"] == "unsupported_operation"
        assert runtime.inspect(refs["a"])["body"]["state"] == {"text": "alpha"}
        submit(runtime, refs["output"], "p1")
        before = sources.reads
        args["inputs"] = {"input": {"kind": "text", "value": "changed"}}
        assert runtime.invoke({"id": "p1", "op": "execution.submit", "args": args})["error"]["code"] == "command_conflict"
        assert sources.reads == before


def test_workspace_exclusive_host_and_format_refusal(tmp_path):
    with open_workspace(tmp_path) as runtime:
        with pytest.raises(ApiError, match="foreground host"):
            open_workspace(tmp_path)
        database = runtime.workspace.database
    with closing(sqlite3.connect(database)) as db:
        db.execute("PRAGMA user_version=99")
    with pytest.raises(ApiError, match="Unsupported workspace format"):
        open_workspace(tmp_path)


def test_unversioned_existing_database_is_preserved(tmp_path):
    directory = tmp_path / ".plaina"
    directory.mkdir()
    database = directory / "workspace.sqlite3"
    with closing(sqlite3.connect(database)) as db:
        db.execute("CREATE TABLE original(value TEXT)")
        db.execute("INSERT INTO original VALUES('retain this')")
        db.commit()
    with pytest.raises(ApiError, match="original reader"):
        open_workspace(tmp_path)
    with closing(sqlite3.connect(database)) as db:
        assert db.execute("SELECT value FROM original").fetchall() == [("retain this",)]
        assert db.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall() == [("original",)]


def test_fresh_process_crash_retains_unknown_without_replay(tmp_path):
    sources = MemorySources()
    sink = tmp_path / "dispatch.txt"
    with open_workspace(tmp_path / "w", sources=sources) as runtime:
        leaf = definition(runtime, sources, '''
from pathlib import Path
import os
def execute(context, inputs):
    sink=context.runtime.inspect(context.instance)["body"]["settings"]["sink"]
    with Path(sink).open("a") as stream:
        stream.write("dispatched\\n")
        stream.flush()
        os.fsync(stream.fileno())
    os._exit(23)
''', [port("run", "in", action=True), port("value", schema=JSON)], "explicit", ["inference"])
        node = edit(runtime, page(runtime), [add("crash", leaf, {"sink": str(sink)})])["refs"]["crash"]
        request = {"id": "crashed", "op": "execution.submit", "args": {
            "target": {"node": node, "port": "run"}, "expected_definition": leaf["revision"],
            "inputs": {}, "parent": None}}
        database = runtime.workspace.database
    script = '''
import json, sys
from plaina.runtime import open_workspace
with open_workspace(sys.argv[1]) as runtime: runtime.invoke(json.loads(sys.argv[2]))
'''
    process = subprocess.run([sys.executable, "-c", script, str(tmp_path / "w"), json.dumps(request)],
                             capture_output=True, text=True, timeout=20)
    assert process.returncode == 23, process.stderr
    with closing(sqlite3.connect(database)) as db:
        before = json.loads(db.execute("SELECT body FROM objects WHERE kind='execution'").fetchone()[0])
        assert before["status"] == "running" and before["dispatch"] == "unknown"
        original = json.loads(db.execute("SELECT body FROM receipts WHERE id='crashed'").fetchone()[0])
    with open_workspace(tmp_path / "w") as runtime:
        assert runtime.invoke(request) == original
        after = runtime.inspect(original["refs"]["execution"])["body"]
        assert after["status"] == "interrupted" and after["dispatch"] == "unknown"
        assert after["outputs"] is None
        assert runtime.read({"kind": "execution_output", "execution": original["refs"]["execution"], "port": "value"})["error"]["code"] == "execution_unsuccessful"
    assert sink.read_text() == "dispatched\n"


def test_real_file_binding_retained_selection_and_retry_after_fresh_process(tmp_path):
    import hashlib
    external = tmp_path / "external.txt"
    external.write_bytes("alpha\n\u03b2eta\n".encode("utf-8"))
    with open_workspace(tmp_path / "w") as runtime:
        assert runtime.sources.__class__.__name__ == "FileStore"
        root = page(runtime)
        observed = []
        def checkpoint(event):
            if event == "source_opened":
                # An independent connection can acquire a writer during OS I/O.
                with closing(sqlite3.connect(runtime.workspace.database, timeout=0.1)) as db:
                    db.execute("BEGIN IMMEDIATE")
                    db.rollback()
                observed.append(event)
        runtime.sources.checkpoint = checkpoint
        file = command(runtime, "file.reference", {"owner": root, "path": str(external)})["refs"]["file"]
        assert observed == []
        request = {"id": "capture-old", "op": "source.capture", "args": {"file": file}}
        receipt = runtime.invoke(request)
        assert receipt["error"] is None
        assert observed == ["source_opened"]
        capture = receipt["refs"]["capture"]
        passage = runtime.read({"kind": "capture", "capture": capture, "selection": {"start": 6, "end": 10}})
        assert passage["value"]["value"] == "\u03b2eta"
        assert passage["sources"][0]["sha256"] == hashlib.sha256(bytes.fromhex("616c7068610aceb26574610a")).hexdigest()
        external.write_bytes(b"beta\n")
        assert runtime.invoke(request) == receipt
        assert observed == ["source_opened"]
        latest = runtime.read({"kind": "file_current", "file": file})
        assert runtime.read({"kind": "capture", "capture": latest["value"]["value"]})["value"]["value"] == "beta\n"
        assert observed == ["source_opened", "source_opened"]
        with closing(sqlite3.connect(runtime.workspace.database)) as db:
            assert db.execute("SELECT workspace FROM source_schema").fetchone()[0] == runtime.workspace.id
        external.unlink()
    script = '''
import json, sys
from plaina.runtime import open_workspace
with open_workspace(sys.argv[1]) as runtime:
    result=runtime.read({"kind":"capture","capture":json.loads(sys.argv[2]),"selection":{"start":6,"end":10}})
    print(json.dumps(result, ensure_ascii=True))
'''
    process = subprocess.run([sys.executable, "-c", script, str(tmp_path / "w"), json.dumps(capture)],
                             capture_output=True, text=True, timeout=20)
    assert process.returncode == 0, process.stderr
    assert json.loads(process.stdout)["value"]["value"] == "\u03b2eta"


def test_real_package_text_adapter_and_generic_file_leaf(tmp_path):
    import hashlib
    import importlib
    from plaina.definitions import text_definition
    module = importlib.import_module("plaina.text")
    with open_workspace(tmp_path / "w") as runtime:
        artifact = runtime.describe()["artifact_sha256"]
        assert artifact is not None
        data = Path(module.__file__).read_bytes()
        code = {"source": runtime.sources.retain(data), "sha256": hashlib.sha256(data).hexdigest(),
                "entrypoint": "plaina.text:text", "artifact_sha256": artifact}
        from test_runtime import put, binding
        text = put(runtime, text_definition(code))
        join = put(runtime, text_definition(code, "join"))
        root = page(runtime)
        refs = edit(runtime, root, [add("a", text, initial={"text": "alpha"}),
            add("b", text, initial={"text": "beta"}), add("join", join),
            binding(("b", "value"), ("join", "parts"), 0),
            binding(("a", "value"), ("join", "parts"), 1)])["refs"]
        assert runtime.evaluate({"node": refs["join"], "port": "value"})["value"]["value"] == "betaalpha"
        external = tmp_path / "document.txt"
        external.write_bytes(b"alpha\n")
        file = command(runtime, "file.reference", {"owner": root, "path": str(external)})["refs"]["file"]
        read = definition(runtime, runtime.sources, '''
def execute(context, inputs):
    file=context.runtime.inspect(context.instance)["body"]["settings"]["file"]
    capture=context.runtime.read({"kind":"file_current","file":file})
    observation=context.runtime.read({"kind":"capture","capture":capture["value"]["value"]})
    return {"value":observation}
''', [port("run", "in", action=True), port("value")], "read", ["local_read"])
        node = edit(runtime, root, [add("read", read, {"file": file})])["refs"]["read"]
        receipt = submit(runtime, node, "actual-read")
        assert saved(runtime, receipt)["value"]["value"] == "alpha\n"
        external.write_bytes(b"beta\n")
        assert runtime.evaluate({"node": node, "port": "value"})["value"]["value"] == "beta\n"
        assert saved(runtime, receipt)["value"]["value"] == "alpha\n"
