"""Read-only composition identity pages for browser tab recovery."""

from contextlib import closing
import json
from pathlib import Path
import sqlite3

import pytest

from plaina.api import ApiError, MAX_BYTES
from plaina.runtime import open_workspace
from test_runtime import add, command, edit


def object_rows(database):
    with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as reader:
        workspace = reader.execute("SELECT value FROM meta WHERE key='workspace'").fetchone()[0]
        rows = reader.execute("SELECT id, revision, body FROM objects WHERE kind='instance'")
        entries = []
        for object_id, revision, encoded in rows:
            body = json.loads(encoded)
            if body["implementation_kind"] == "composition" and body.get("owner", False) is None:
                entries.append({"ref": {"workspace": workspace, "object": object_id},
                                "revision": revision, "name": body["name"],
                                "implementation_kind": body["implementation_kind"]})
        return sorted(entries, key=lambda entry: (entry["name"], entry["ref"]["object"]))


def storage_state(workspace):
    with workspace.read() as connection:
        cursor = workspace.cursor(connection)
    return cursor, workspace.database.read_bytes()


def create(runtime, name):
    return command(runtime, "composition.create", {"name": name})["refs"]["composition"]


def test_list_compositions_after_reopen(tmp_path, capsys, request):
    root = Path.cwd()
    standalone_export = (request.session.testscollected == 1
                         and root == Path(__file__).resolve().parents[1]
                         and not (root / ".git").exists())
    workspace_path = (root if standalone_export else tmp_path) / "workspace"
    workspace_path.mkdir()
    with open_workspace(workspace_path) as runtime:
        first = create(runtime, "Zeta")
        second = create(runtime, "Alpha")
        original = runtime.inspect(first)
        command(runtime, "object.rename", {
            "target": first, "expected_revision": original["body"]["metadata_revision"],
            "name": "Beta",
        })
        workspace = runtime.workspace
        expected = object_rows(workspace.database)
        assert [item["ref"] for item in expected] == [second, first]
        assert [item["name"] for item in expected] == ["Alpha", "Beta"]
        assert expected[1]["revision"] != original["revision"]
        before = storage_state(workspace)
        page = workspace.list_compositions(limit=1)
        assert page["compositions"] == expected[:1]
        assert page["next_cursor"] is not None
        assert storage_state(workspace) == before

    with open_workspace(workspace_path) as reopened:
        workspace = reopened.workspace
        assert object_rows(workspace.database) == expected
        before = storage_state(workspace)
        tail = workspace.list_compositions(cursor=page["next_cursor"], limit=1)
        assert tail == {"compositions": expected[1:], "next_cursor": None}
        catalogue = page["compositions"] + tail["compositions"]
        assert workspace.list_compositions() == {"compositions": catalogue, "next_cursor": None}
        catalogue[0]["ref"]["object"] = "detached"
        entries = workspace.list_compositions()["compositions"]
        assert entries == expected
        assert storage_state(workspace) == before
    revisions = {entry["revision"] for entry in entries}
    assert len(revisions) == 2
    with capsys.disabled():
        print(f"tabs={len(entries)} revisions={len(revisions)}", json.dumps(entries, sort_keys=True))
        print(f"database={workspace.database}")


def test_reject_invalid_selection_without_writes(tmp_path):
    with open_workspace(tmp_path / "other") as other:
        create(other, "Alpha")
        create(other, "Beta")
        foreign = other.workspace.list_compositions(limit=1)["next_cursor"]
    with open_workspace(tmp_path / "local") as runtime:
        create(runtime, "Alpha")
        create(runtime, "Beta")
        workspace = runtime.workspace
        before = storage_state(workspace)
        valid = workspace.list_compositions(limit=1)["next_cursor"]
        invalid = ["not-an-object", {}, {"version": 1}, foreign,
                   dict(valid, extra=True), dict(valid, version=True), dict(valid, version=1.0),
                   dict(valid, version=2), dict(valid, name=None), dict(valid, object=""),
                   dict(valid, name="\ud800"), dict(valid, name="x" * MAX_BYTES)]
        for cursor in invalid:
            with pytest.raises(ApiError) as error:
                workspace.list_compositions(cursor=cursor)
            assert error.value.error["code"] == "invalid_selection"
            assert storage_state(workspace) == before
        for limit in [0, 1001, True, 1.0]:
            with pytest.raises(ApiError) as error:
                workspace.list_compositions(limit=limit)
            assert error.value.error["code"] == "invalid_selection"
        assert storage_state(workspace) == before


def test_only_top_level_compositions_occupy_page_slots(tmp_path):
    with open_workspace(tmp_path) as runtime:
        assert runtime.workspace.list_compositions() == {"compositions": [], "next_cursor": None}
        parent = create(runtime, "Top")
        edit(runtime, parent, [add("Nested", runtime.inspect(parent)["body"]["definition"])])
        child = runtime.inspect(parent)["body"]["children"]["Nested"]
        assert runtime.inspect(child)["body"]["owner"] == parent
        with runtime.workspace.write() as connection:
            for kind in ("execution", "file", "definition", "instance"):
                runtime.workspace.put(connection, kind + "-test", kind, {
                    "name": "Ignored", "implementation_kind": "composition", "status": "succeeded",
                    **({"owner": None} if kind != "instance" else {}),
                })
    with open_workspace(tmp_path) as reopened:
        workspace = reopened.workspace
        expected = object_rows(workspace.database)
        assert [item["ref"] for item in expected] == [parent]
        assert workspace.list_compositions(limit=1) == {"compositions": expected, "next_cursor": None}


@pytest.mark.parametrize("version", [1, 2])
def test_existing_workspace_uses_metadata_index_for_all_pages(tmp_path, monkeypatch, version):
    with open_workspace(tmp_path) as runtime:
        for name in ("Same", "Later", "Same", "Zebra"):
            create(runtime, name)
        database = runtime.workspace.database
        expected = object_rows(database)
        before, _ = storage_state(runtime.workspace)
    with closing(sqlite3.connect(database)) as legacy:
        legacy.execute("DROP INDEX composition_catalog_name_id")
        if version == 1:
            legacy.execute("DROP TABLE pending_executions")
            legacy.execute("PRAGMA user_version=1")

    with open_workspace(tmp_path) as reopened:
        workspace = reopened.workspace
        state = storage_state(workspace)
        assert state[0] == before
        statements = []
        connect = workspace._connect

        def traced_connection():
            connection = connect()
            connection.set_trace_callback(statements.append)
            return connection

        monkeypatch.setattr(workspace, "_connect", traced_connection)
        cursor = None
        for entry in expected:
            page = workspace.list_compositions(cursor=cursor, limit=1)
            assert page["compositions"] == [entry]
            cursor = page["next_cursor"]
        assert cursor is None
        selects = [sql for sql in statements if sql.lstrip().upper().startswith("SELECT")]
        assert len(selects) >= len(expected)
        with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as reader:
            for index, sql in enumerate(selects):
                plan = [row[3] for row in reader.execute("EXPLAIN QUERY PLAN " + sql)]
                assert any("composition_catalog_name_id" in step for step in plan), plan
                assert not any("TEMP B-TREE" in step for step in plan), plan
                if index:
                    assert any("SEARCH" in step for step in plan), plan
                program = reader.execute("EXPLAIN " + sql)
                assert not any("json_" in str(row[5]) for row in program), sql
        assert storage_state(workspace) == state
