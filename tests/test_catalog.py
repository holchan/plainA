"""Catalog observations cross real definition admission and SQLite persistence."""

from contextlib import closing
import hashlib
import sqlite3

import pytest

from plaina.api import ApiError, DefinitionRef
from plaina.catalog import DefinitionCatalog
from plaina.runtime import open_workspace
from test_runtime import EMPTY_STATE, TEXT, add, command, edit, page, port, put


def persist_leaf(runtime, owner, path, name="render_text", *, behavior="pure", effects=(),
                 schema=TEXT):
    # Both module import and invocation have independently observable effects.
    source = (f"from pathlib import Path\n"
              f"Path({str(path / 'imported')!r}).write_text('imported')\n"
              f"def {name}(context, inputs):\n"
              f"    Path({str(path / 'executed')!r}).write_text('executed')\n"
              f"    return {{'result': {{'kind': 'text', 'value': 'observed'}}}}\n")
    file = command(runtime, "file.create", {"owner": owner, "relative_path": name + ".py",
        "content": source, "encoding": "utf-8", "immutable": True})["refs"]["file"]
    capture = command(runtime, "source.capture", {"file": file})["refs"]["capture"]
    body = {"ports": [port("items", "in", many=True),
                      port("run", "in", action=True), port("result", schema=schema)],
            "defaults": {}, "state": EMPTY_STATE,
            "execution": {"behavior": behavior, "effects": list(effects)},
            "implementation": {"kind": "python", "code": {
                "source": capture, "sha256": hashlib.sha256(source.encode()).hexdigest(),
                "artifact_sha256": runtime.describe()["artifact_sha256"] or "a" * 64,
                "entrypoint": name}}}
    return put(runtime, body), body


def records(database):
    """Read every persistent table independently of the catalog's projection."""
    with closing(sqlite3.connect(database)) as connection:
        tables = [row[0] for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")]
        return {name: connection.execute(f'SELECT * FROM "{name}" ORDER BY rowid').fetchall()
                for name in tables}


def test_persisted_definitions_are_inspectable_after_reopen_without_loading_code(tmp_path):
    with open_workspace(tmp_path) as runtime:
        root = page(runtime)
        leaf, body = persist_leaf(runtime, root, tmp_path,
                                  behavior="explicit", effects=("local_commit",))
        # A placed name is deliberately different from its definition's label.
        node = edit(runtime, root, [add("Authored placement", leaf)])["refs"]["Authored placement"]
        expected = {"definition": leaf, "label": "render_text",
                    "label_source": "python_entrypoint", "implementation_kind": "python",
                    "ports": body["ports"],
                    "execution": {"behavior": "explicit", "effects": ["local_commit"]},
                    "capabilities": None}
        database = runtime.workspace.database
        before = records(database)
        catalog = DefinitionCatalog(runtime.workspace)
        result = catalog.query("RENDER_TEXT", direction="out", port_type=TEXT)
        assert result["entries"] == [expected]
        assert result["total"] == 1
        assert catalog.inspect(DefinitionRef(**leaf))["body"] == body
        assert catalog.query("Authored placement")["entries"] == []
        assert records(database) == before
    with open_workspace(tmp_path) as runtime:
        catalog = DefinitionCatalog(runtime.workspace)
        before = records(database)
        assert catalog.query("render_text")["entries"] == [expected]
        assert catalog.inspect(leaf) == {
            "ref": leaf["ref"], "revision": leaf["revision"], "body": body,
            "cursor": catalog.query()["cursor"]}
        assert records(database) == before
        assert not (tmp_path / "imported").exists()
        assert not (tmp_path / "executed").exists()
        # Positive control: the retained source really loads and executes at Play.
        receipt = command(runtime, "execution.submit", {"target": {"node": node, "port": "run"},
            "expected_definition": leaf["revision"], "inputs": {}, "parent": None})
        assert runtime.inspect(receipt["refs"]["execution"])["body"]["status"] == "succeeded"
        assert (tmp_path / "imported").read_text() == "imported"
        assert (tmp_path / "executed").read_text() == "executed"


def test_filters_preserve_effects_and_require_one_port_to_match_all_constraints(tmp_path):
    with open_workspace(tmp_path) as runtime:
        root = page(runtime)
        pure, _ = persist_leaf(runtime, root, tmp_path)
        explicit, body = persist_leaf(runtime, root, tmp_path, "publish_file",
            behavior="explicit", effects=("inference", "local_commit", "local_read"))
        catalog = DefinitionCatalog(runtime.workspace)
        result = catalog.query(implementation_kind="python", behavior="explicit", effect="inference",
                               direction="in", mode="action", port_type={"type": "null"})
        assert [entry["definition"] for entry in result["entries"]] == [explicit]
        assert result["entries"][0]["execution"] == body["execution"]
        assert result["entries"][0]["capabilities"] is None
        assert catalog.query(direction="out", mode="action")["entries"] == []
        assert catalog.query(direction="in", mode="value", port_type={})["entries"] == []
        assert catalog.query(effect="network_write")["total"] == 0
        assert catalog.query(implementation_kind="unavailable_provider")["total"] == 0
        assert catalog.query(pure["ref"]["object"])["entries"][0]["definition"] == pure
        # Search is a literal substring, never a regular expression or SQL clause.
        assert catalog.query(".*")["total"] == 0
        assert catalog.query("' OR 1=1 --")["total"] == 0


def test_live_queries_pagination_and_detachment_use_canonical_records(tmp_path):
    with open_workspace(tmp_path) as runtime:
        catalog = DefinitionCatalog(runtime.workspace)
        assert catalog.query()["total"] == 0
        root = page(runtime)
        leaf, body = persist_leaf(runtime, root, tmp_path)
        duplicate = put(runtime, body)
        assert duplicate["ref"] != leaf["ref"]
        assert duplicate["revision"] == leaf["revision"]
        all_entries = catalog.query()["entries"]
        assert len(all_entries) == 3  # Includes the real empty composition definition.
        assert [e["definition"]["ref"]["object"] for e in all_entries] == sorted(
            e["definition"]["ref"]["object"] for e in all_entries)
        composition = catalog.query(implementation_kind="composition")["entries"][0]
        assert composition["label"] == "composition"
        assert composition["label_source"] == "implementation_kind"
        assert composition["ports"] == []
        assert catalog.query(offset=1, limit=1)["entries"] == all_entries[1:2]
        assert catalog.query(offset=3)["entries"] == []
        assert catalog.query(offset=3)["total"] == 3
        selected = catalog.query("render_text")["entries"][0]
        selected["ports"][0]["type"]["properties"]["value"]["type"] = "number"
        selected["execution"]["effects"].append("local_commit")
        inspected = catalog.inspect(leaf)
        inspected["body"]["defaults"]["draft"] = "local change"
        assert catalog.inspect(leaf)["body"] == body
        assert catalog.query("render_text")["entries"][0]["execution"]["effects"] == []


@pytest.mark.parametrize("query", [
    {"text": None}, {"behavior": []}, {"effect": ""}, {"implementation_kind": 5},
    {"direction": "input"}, {"mode": "stream"}, {"port_type": True},
    {"offset": -1}, {"offset": True}, {"limit": 0}, {"limit": 1001}, {"limit": True},
])
def test_invalid_filters_are_visible_and_never_change_workspace(tmp_path, query):
    with open_workspace(tmp_path) as runtime:
        before = records(runtime.workspace.database)
        with pytest.raises(ApiError) as error:
            DefinitionCatalog(runtime.workspace).query(**query)
        assert error.value.error["code"] == "invalid_selection"
        assert records(runtime.workspace.database) == before


def test_schema_filter_preserves_json_distinctions_and_rejects_unsupported_schemas(tmp_path):
    with open_workspace(tmp_path) as runtime:
        root = page(runtime)
        leaf, _ = persist_leaf(runtime, root, tmp_path, schema={"const": True})
        catalog = DefinitionCatalog(runtime.workspace)
        assert catalog.query(direction="out", port_type={"const": 1})["total"] == 0
        assert catalog.query(direction="out", port_type={"const": True})["entries"][0]["definition"] == leaf
        with pytest.raises(ApiError) as error:
            catalog.query(port_type={"format": "custom"})
        assert error.value.error["code"] == "unsupported_schema"


def test_inspect_refuses_foreign_missing_stale_and_instance_references_and_closed_workspace(tmp_path):
    with open_workspace(tmp_path) as runtime:
        root = page(runtime)
        leaf, _ = persist_leaf(runtime, root, tmp_path)
        catalog = DefinitionCatalog(runtime.workspace)
        for target in (
            {**leaf, "revision": "stale"},
            {**leaf, "ref": {**leaf["ref"], "workspace": "foreign"}},
            {**leaf, "ref": {**leaf["ref"], "object": "missing"}},
            {**leaf, "ref": root},
        ):
            with pytest.raises(ApiError) as error:
                catalog.inspect(target)
            assert error.value.error["code"] == "missing_reference"
        with pytest.raises(ApiError):
            catalog.inspect(leaf["ref"])
    for call in (catalog.query, lambda: catalog.inspect(leaf)):
        with pytest.raises(ApiError) as error:
            call()
        assert error.value.error["code"] == "interrupted"
