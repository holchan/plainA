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


def database_contents(database):
    """Observe storage independently, closing SQLite before reading main-file bytes."""
    with closing(sqlite3.connect(database)) as db:
        version = db.execute("PRAGMA user_version").fetchone()[0]
        journal_mode = db.execute("PRAGMA journal_mode").fetchone()[0]
        schema = db.execute("SELECT * FROM sqlite_master ORDER BY type,name").fetchall()
        rows = {}
        for name, in db.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"):
            quoted = '"' + name.replace('"', '""') + '"'
            rows[name] = db.execute(f"SELECT * FROM {quoted} ORDER BY rowid").fetchall()
    return {"version": version, "journal_mode": journal_mode, "schema": schema,
            "rows": rows, "bytes": database.read_bytes()}


@pytest.mark.parametrize("version,message", [
    (0, "Unversioned workspace records require their original reader"),
    (99, "Unsupported workspace format"),
])
def test_incompatible_existing_database_is_preserved(tmp_path, version, message):
    directory = tmp_path / ".plaina"
    directory.mkdir()
    database = directory / "workspace.sqlite3"
    with closing(sqlite3.connect(database)) as db:
        assert db.execute("PRAGMA journal_mode=DELETE").fetchone()[0] == "delete"
        db.execute("CREATE TABLE original(value TEXT)")
        db.execute("INSERT INTO original VALUES('retain this')")
        db.execute(f"PRAGMA user_version={version}")
        db.commit()
    before = database_contents(database)
    assert before["version"] == version
    assert before["journal_mode"] == "delete"
    assert before["rows"] == {"original": [("retain this",)]}
    for _ in range(2):
        with pytest.raises(ApiError) as refused:
            open_workspace(tmp_path)
        assert refused.value.error["code"] == "invalid_version"
        assert str(refused.value) == message
        assert database_contents(database) == before
    with closing(sqlite3.connect(database)) as db:
        assert db.execute("SELECT value FROM original").fetchall() == [("retain this",)]
        assert db.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall() == [("original",)]


@pytest.mark.parametrize("kind,name,sql,value", [
    ("view", "foreign_view", "CREATE VIEW foreign_view AS SELECT 'view literal' AS value", "view literal"),
    ("table", "sqliteBackup", "CREATE TABLE sqliteBackup(value TEXT);"
     "INSERT INTO sqliteBackup VALUES('backup literal')", "backup literal"),
    ("table", "SqLiTeBackup", "CREATE TABLE SqLiTeBackup(value TEXT);"
     "INSERT INTO SqLiTeBackup VALUES('mixed-case literal')", "mixed-case literal"),
], ids=["view-only", "sqlite-lookalike", "mixed-case-lookalike"])
def test_foreign_unversioned_schema_refusal_and_test_owned_recovery(tmp_path, kind, name, sql, value):
    directory = tmp_path / ".plaina"
    directory.mkdir()
    database = directory / "workspace.sqlite3"
    sink = tmp_path / "effects.txt"
    sink.write_bytes(b"existing scratch effect\n")
    sentinel = sink.read_bytes()
    with closing(sqlite3.connect(database)) as db:
        assert db.execute("PRAGMA journal_mode=DELETE").fetchone()[0] == "delete"
        db.executescript(sql)
        db.commit()
    before = database_contents(database)
    assert before["version"] == 0
    assert before["journal_mode"] == "delete"
    assert [row[:3] for row in before["schema"]] == [(kind, name, name)]
    with closing(sqlite3.connect(database)) as db:
        assert db.execute(f'SELECT value FROM "{name}"').fetchall() == [(value,)]

    # A real host lock still takes precedence over incompatible format admission.
    with (directory / "host.lock").open("w+b") as owner:
        owner.write(b"0")
        owner.flush()
        owner.seek(0)
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(owner.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(owner.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            with pytest.raises(ApiError, match="foreground host") as busy:
                with open_workspace(tmp_path):
                    pass
            assert busy.value.error["code"] == "conflict"
            assert database_contents(database) == before
            assert sink.read_bytes() == sentinel
        finally:
            owner.seek(0)
            if os.name == "nt":
                msvcrt.locking(owner.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(owner.fileno(), fcntl.LOCK_UN)

    for _ in range(2):
        with pytest.raises(ApiError) as refused:
            with open_workspace(tmp_path):
                pass
        assert refused.value.error["code"] == "invalid_version"
        assert str(refused.value) == "Unversioned workspace records require their original reader"
        assert refused.value.error["refs"] == []
        assert refused.value.error["evidence"] == []
        assert database_contents(database) == before
        with closing(sqlite3.connect(database)) as db:
            assert db.execute(f'SELECT value FROM "{name}"').fetchall() == [(value,)]
        assert sink.read_bytes() == sentinel

    # Only the test host removes its own scratch object; the product never repairs it.
    with closing(sqlite3.connect(database)) as db:
        db.execute(f'DROP {kind.upper()} "{name}"')
        db.commit()
        assert db.execute("SELECT * FROM sqlite_master").fetchall() == []
    with open_workspace(tmp_path) as runtime:
        workspace_id = runtime.workspace.id
        leaf = definition(runtime, runtime.sources, f'''
from pathlib import Path
sink = Path({str(sink)!r})
with sink.open("ab") as stream:
    stream.write(b"loaded\\n")

def execute(context, inputs):
    with sink.open("ab") as stream:
        stream.write(b"executed\\n")
    return {{}}
''', [port("run", "in", action=True)], "explicit", ["local_commit"],
            state={"schema": {"type": "object", "required": ["text"],
                   "additionalProperties": False, "properties": {"text": {"type": "string"}}},
                   "initial": {"text": "initial draft"}})
        root = page(runtime)
        node = edit(runtime, root, [add("writer", leaf)])["refs"]["writer"]
        command(runtime, "state.compare_set", {"instance": node, "expected_revision": "s0",
                "value": {"text": "persisted unsent draft"}}, "save-draft")
    assert sink.read_bytes() == sentinel
    with closing(sqlite3.connect(database)) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 2
        assert db.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        assert db.execute("SELECT count(*) FROM executions").fetchone()[0] == 0
    with open_workspace(tmp_path) as runtime:
        assert runtime.workspace.id == workspace_id
        assert runtime.inspect(root)["body"]["children"] == {"writer": node}
        assert runtime.inspect(node)["body"]["state"] == {"text": "persisted unsent draft"}
    assert sink.read_bytes() == sentinel


def test_unsupported_workspace_preserves_evidence_and_releases_host(tmp_path):
    sink = tmp_path / "effects.txt"
    with open_workspace(tmp_path) as runtime:
        workspace_id = runtime.workspace.id
        leaf = definition(runtime, runtime.sources, f'''
from pathlib import Path
sink = Path({str(sink)!r})
with sink.open("ab") as stream:
    stream.write(b"loaded\\n")

def execute(context, inputs):
    with sink.open("ab") as stream:
        stream.write(b"executed\\n")
    state = context.runtime.read({{"kind": "state_current", "instance": context.instance}})
    return {{"value": {{"kind": "text", "value": state["value"]["value"]["text"]}}}}
''', [port("run", "in", action=True), port("value")], "explicit", ["local_commit"],
            state={"schema": {"type": "object", "required": ["text"],
                   "additionalProperties": False, "properties": {"text": {"type": "string"}}},
                   "initial": {"text": "saved draft"}})
        node = edit(runtime, page(runtime), [add("writer", leaf)])["refs"]["writer"]
        receipt = submit(runtime, node, "completed")
        assert saved(runtime, receipt)["value"] == {"kind": "text", "value": "saved draft"}
        pending = submit(runtime, node, "lost-host")["refs"]["execution"]
        # Inject a lost-host record; refusal must not perform normal recovery.
        with runtime.workspace.write() as db:
            body = runtime.workspace.get(db, pending, "execution")["body"]
            body.update(status="running", dispatch="unknown", outputs=None)
            runtime.workspace.put(db, pending["object"], "execution", body)
        database = runtime.workspace.database
    sentinel = sink.read_bytes()
    assert sentinel.count(b"executed\n") == 2
    assert b"loaded\n" in sentinel
    with closing(sqlite3.connect(database)) as db:
        supported_version = db.execute("PRAGMA user_version").fetchone()[0]
        assert supported_version == 2
        db.execute("PRAGMA user_version=99")
        db.commit()
    before = database_contents(database)
    assert ("workspace", workspace_id) in before["rows"]["meta"]
    assert before["rows"]["cells"] and before["rows"]["code"]
    assert before["rows"]["receipts"] and before["rows"]["revisions"]
    assert before["rows"]["executions"] and before["rows"]["pending_executions"]
    assert any(row[1] == "definition" for row in before["rows"]["objects"])
    for _ in range(2):
        with pytest.raises(ApiError, match="^Unsupported workspace format$") as refused:
            open_workspace(tmp_path)
        assert refused.value.error["code"] == "invalid_version"
        assert database_contents(database) == before
        assert sink.read_bytes() == sentinel
        with closing(sqlite3.connect(database)) as db:
            assert db.execute("SELECT value FROM meta WHERE key='workspace'").fetchone()[0] == workspace_id
            retained = json.loads(db.execute("SELECT body FROM receipts WHERE id='completed'").fetchone()[0])
            assert retained == receipt
            execution = json.loads(db.execute("SELECT body FROM objects WHERE id=?",
                                             (receipt["refs"]["execution"]["object"],)).fetchone()[0])
            assert execution["status"] == "succeeded"
            assert execution["outputs"]["value"]["value"] == {"kind": "text", "value": "saved draft"}
    # Test-only version correction: no product downgrade or repair is performed.
    with closing(sqlite3.connect(database)) as db:
        db.execute(f"PRAGMA user_version={supported_version}")
        db.commit()
    with open_workspace(tmp_path) as runtime:
        assert runtime.workspace.id == workspace_id
        assert saved(runtime, receipt)["value"] == {"kind": "text", "value": "saved draft"}
        recovered = runtime.inspect(pending)["body"]
        assert recovered["status"] == "interrupted"
        assert recovered["error"]["code"] == "dispatch_unknown"
    assert sink.read_bytes() == sentinel


@pytest.mark.parametrize("database_kind", ["new", "empty-version-zero", "internal-only-version-zero"])
def test_workspace_creation_and_supported_reopen_use_wal(tmp_path, database_kind):
    database = tmp_path / ".plaina" / "workspace.sqlite3"
    if database_kind != "new":
        database.parent.mkdir()
        with closing(sqlite3.connect(database)) as db:
            assert db.execute("PRAGMA journal_mode=DELETE").fetchone()[0] == "delete"
            assert db.execute("PRAGMA user_version").fetchone()[0] == 0
            assert db.execute("SELECT * FROM sqlite_master").fetchall() == []
            if database_kind == "internal-only-version-zero":
                db.execute("CREATE TABLE scratch(id INTEGER PRIMARY KEY AUTOINCREMENT)")
                db.execute("DROP TABLE scratch")
                db.commit()
                assert db.execute("SELECT name FROM sqlite_master").fetchall() == [("sqlite_sequence",)]
    with open_workspace(tmp_path) as runtime:
        workspace_id = runtime.workspace.id
        root = page(runtime)
    with closing(sqlite3.connect(database)) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 2
        assert db.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    with open_workspace(tmp_path) as runtime:
        assert runtime.workspace.id == workspace_id
        assert runtime.inspect(root)["body"]["name"] == "Research"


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
