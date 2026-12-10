"""Catalog observations cross real definition admission and SQLite persistence."""

from contextlib import closing
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import shutil
import sqlite3
from types import SimpleNamespace

import pytest

from plaina.api import ApiError, DefinitionRef, MAX_BYTES
from plaina import catalog as catalog_module, node_library
from plaina.catalog import DefinitionCatalog, catalog_definition, execute_query
from plaina.runtime import open_workspace
from plaina.sources import FileStore
from test_runtime import (EMPTY_STATE, JSON, TEXT, add, binding, command, edit, page,
                          port, put, saved, submit)


class StringSelection(str):
    pass


@pytest.mark.parametrize("value,code", [
    ("", "invalid_selection"), (True, "invalid_selection"), (False, "invalid_selection"),
    (1, "invalid_selection"), (1.5, "invalid_selection"), ([], "invalid_selection"),
    ({"private-marker": 1}, "invalid_selection"), (("run",), "invalid_selection"),
    ({"run"}, "invalid_selection"), (b"run", "invalid_selection"),
    (StringSelection("run"), "invalid_selection"),
    ("private-marker\ud800", "invalid_selection"), ("\udfff", "invalid_selection"),
    pytest.param("é" * (MAX_BYTES // 2), "size_limit", id="codec-size-bound"),
])
def test_invalid_port_id_is_sanitized_before_workspace_or_query_access(value, code, monkeypatch):
    with pytest.raises(ApiError) as failure:
        DefinitionCatalog(None).query(port_id=value)
    assert failure.value.error["code"] == code
    assert "private-marker" not in json.dumps(failure.value.error)

    def forbidden_query(*args, **kwargs):
        pytest.fail("Malformed port ID reached DefinitionCatalog.query")

    monkeypatch.setattr(DefinitionCatalog, "query", forbidden_query)
    with pytest.raises(ApiError) as failure:
        execute_query(SimpleNamespace(), {"request": {"value": {
            "kind": "json", "value": {"port_id": value}}, "sources": []}})
    assert failure.value.error["code"] == code
    assert "private-marker" not in json.dumps(failure.value.error)


@pytest.mark.parametrize("value", [
    True, False, 1, 0.5, "", "ONE", "private-marker", ["private-marker"],
    {"private-marker": "many"}, ("many",), {"many"}, b"many",
    StringSelection("one"), StringSelection("many"),
])
def test_invalid_cardinality_is_sanitized_before_workspace_access(value):
    with pytest.raises(ApiError) as failure:
        DefinitionCatalog(None).query(cardinality=value)
    assert failure.value.error["code"] == "invalid_selection"
    assert "private-marker" not in json.dumps(failure.value.error)


def persist_leaf(runtime, owner, path, name="render_text", *, behavior="pure", effects=(),
                 schema=TEXT, declared_ports=None):
    # Both module import and invocation have independently observable effects.
    source = (f"from pathlib import Path\n"
              f"Path({str(path / 'imported')!r}).write_text('imported')\n"
              f"def {name}(context, inputs):\n"
              f"    Path({str(path / 'executed')!r}).write_text('executed')\n"
              + (f"    Path({str(path / 'committed')!r}).write_text('committed')\n"
                 if "local_commit" in effects else "") +
              f"    return {{'result': {{'kind': 'text', 'value': 'observed'}}}}\n")
    file = command(runtime, "file.create", {"owner": owner, "relative_path": name + ".py",
        "content": source, "encoding": "utf-8", "immutable": True})["refs"]["file"]
    capture = command(runtime, "source.capture", {"file": file})["refs"]["capture"]
    body = {"ports": declared_ports if declared_ports is not None else [
                port("items", "in", many=True), port("run", "in", action=True),
                port("result", schema=schema)],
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
        assert (tmp_path / "committed").read_text() == "committed"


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


def retained_module(runtime, root, module):
    """Retain actual installed bytes and require this candidate's wheel identity."""
    assert isinstance(runtime.sources, FileStore)
    artifact = runtime.describe()["artifact_sha256"]
    assert artifact is not None, "Install the candidate wheel into an isolated target"
    path = Path(module.__file__).resolve()
    source = path.read_bytes()
    assert source == (Path(__file__).resolve().parents[1] / "src/plaina" / path.name).read_bytes()
    file = command(runtime, "file.reference", {"owner": root, "path": str(path)})["refs"]["file"]
    capture = command(runtime, "source.capture", {"file": file})["refs"]["capture"]
    observation = runtime.read({"kind": "capture", "capture": capture})
    assert observation["value"]["value"].encode("utf-8") == source
    digest = hashlib.sha256(source).hexdigest()
    assert observation["sources"][0]["sha256"] == digest
    return {"source": capture, "sha256": digest,
            "artifact_sha256": artifact, "entrypoint": "replaced"}


@pytest.fixture(scope="module")
def published_query_workspace(tmp_path_factory):
    """Publish installed candidate sources once, then close before copying."""
    template = tmp_path_factory.mktemp("published-catalog")
    with open_workspace(template) as runtime:
        root = page(runtime)
        code = retained_module(runtime, root, catalog_module)
        definition = put(runtime, catalog_definition(code))
        consumer = put(runtime, node_library.node_definition(
            retained_module(runtime, root, node_library), "select"))
        expected = records(runtime.workspace.database)
        assert expected["executions"] == []
    return template, (root, code, definition, consumer), expected


@pytest.fixture
def query_host(tmp_path, published_query_workspace):
    template, declarations, expected = published_query_workspace
    # Every case owns its files, SQLite connections and host. Only the closed
    # publication setup is reused; validation and execution remain native.
    shutil.copytree(template, tmp_path, dirs_exist_ok=True)
    with open_workspace(tmp_path) as runtime:
        assert records(runtime.workspace.database) == expected
        yield runtime, *deepcopy(declarations)
    assert records(template / ".plaina/workspace.sqlite3") == expected


def place_query(host, request, key="query"):
    runtime, root, _, definition, consumer = host
    refs = edit(runtime, root, [
        add(key, definition, {"request": request}),
        add(key + "-consumer", consumer, {"path": {"kind": "json", "value": []}}),
        binding((key, "value"), (key + "-consumer", "input")),
    ])["refs"]
    return refs[key], refs[key + "-consumer"]


def expected_leaf(definition, name, behavior, effects):
    # Independently authored declarations, rather than the catalog's projection
    # or the body returned by persist_leaf, establish exact metadata/port oracles.
    return {"definition": definition, "label": name, "label_source": "python_entrypoint",
            "implementation_kind": "python", "capabilities": None,
            "execution": {"behavior": behavior, "effects": effects},
            "ports": [
                {"id": "items", "direction": "in", "type": TEXT,
                 "cardinality": "many", "mode": "value"},
                {"id": "run", "direction": "in", "type": {"type": "null"},
                 "cardinality": "one", "mode": "action"},
                {"id": "result", "direction": "out", "type": TEXT,
                 "cardinality": "one", "mode": "value"}]}


def canonical_page(database, entries, *, total=None, offset=0):
    """Verify authored entries against raw canonical records and an SQL cursor."""
    with closing(sqlite3.connect(database)) as connection:
        for entry in entries:
            revision, encoded = connection.execute(
                "SELECT revision,body FROM objects WHERE id=? AND kind='definition'",
                (entry["definition"]["ref"]["object"],)).fetchone()
            body = json.loads(encoded)
            assert revision == entry["definition"]["revision"]
            assert body["ports"] == entry["ports"]
            assert body["execution"] == entry["execution"]
            if entry["implementation_kind"] == "python":
                assert body["implementation"]["code"]["entrypoint"] == entry["label"]
            else:
                assert body["implementation"]["kind"] == entry["label"]
        workspace = connection.execute("SELECT value FROM meta WHERE key='workspace'").fetchone()[0]
        sequence = connection.execute("SELECT COALESCE(MAX(seq),0) FROM events").fetchone()[0]
    return {"entries": entries, "total": len(entries) if total is None else total,
            "offset": offset, "cursor": f"{workspace}:{sequence}"}


def assert_no_discovered_effects(path):
    assert not (path / "imported").exists()
    assert not (path / "executed").exists()
    assert not (path / "committed").exists()


def test_exact_port_ids_match_complete_published_entries_and_one_port_shape(tmp_path):
    with open_workspace(tmp_path) as runtime:
        root = page(runtime)
        catalog = DefinitionCatalog(runtime.workspace)
        entries = {}
        declarations = {}
        shapes = {
            "action": [port("run", "in", action=True), port("result")],
            "value": [port("run", "in", many=True), port("Run"), port("rerun"),
                      port("résumé/東京.*?"), port(" run "), port("e\u0301")],
            "split": [port("run"), port("items", "in", many=True)],
            "rerun_metadata": [port("rerun"), port("Run")],
        }
        for key, ports in shapes.items():
            behavior = "explicit" if key == "action" else "pure"
            effects = ["local_commit"] if key == "action" else []
            ref, body = persist_leaf(runtime, root, tmp_path, "exact_" + key,
                declared_ports=ports, behavior=behavior, effects=effects)
            declarations[key] = (ref, deepcopy(body))
            entries[key] = {"definition": ref, "label": "exact_" + key,
                "label_source": "python_entrypoint", "implementation_kind": "python",
                "ports": deepcopy(ports), "execution": {"behavior": behavior, "effects": effects},
                "capabilities": None}

        # A real composition exposes literal names without executing its child.
        ports = [port("run", "in", many=True), port("Run"), port("rerun"),
                 port("résumé/東京.*?")]
        body = {"ports": ports, "defaults": {}, "state": deepcopy(EMPTY_STATE),
            "execution": {"behavior": "pure", "effects": []},
            "implementation": {"kind": "composition", "children": [{"key": "child",
                "definition": declarations["value"][0], "settings": {}}],
                "bindings": [], "actions": [], "exposed": {
                    name: [{"source": {"child": "child", "port": name},
                            "read": "current", "gate": None}]
                    for name in ("run", "Run", "rerun", "résumé/東京.*?")}}}
        ref = put(runtime, body)
        declarations["composition"] = (ref, deepcopy(body))
        entries["composition"] = {"definition": ref, "label": "composition",
            "label_source": "implementation_kind", "implementation_kind": "composition",
            "ports": deepcopy(ports), "execution": {"behavior": "pure", "effects": []},
            "capabilities": None}

        # Expected membership is enumerated, never derived from a port predicate.
        cases = [
            ({"port_id": "run"}, ["action", "value", "split", "composition"]),
            ({"port_id": "Run"}, ["value", "rerun_metadata", "composition"]),
            ({"port_id": "rerun"}, ["value", "rerun_metadata", "composition"]),
            ({"port_id": "résumé/東京.*?"}, ["value", "composition"]),
            ({"port_id": " run "}, ["value"]),
            ({"port_id": "e\u0301"}, ["value"]),
            ({"port_id": "é"}, []),
            ({"port_id": "RUN"}, []),
            ({"port_id": "r.*"}, []),
            ({"port_id": "résumé/東京"}, []),
            ({"port_id": "missing"}, []),
            ({"port_id": "run", "mode": "action"}, ["action"]),
            ({"port_id": "run", "direction": "in", "mode": "value",
              "cardinality": "many", "port_type": TEXT}, ["value", "composition"]),
            ({"port_id": "Run", "direction": "in", "cardinality": "many"}, []),
            ({"port_id": "run", "direction": "out", "mode": "value",
              "cardinality": "one", "port_type": TEXT}, ["split"]),
            ({"port_id": "run", "implementation_kind": "composition",
              "behavior": "pure"}, ["composition"]),
            ({"port_id": "run", "implementation_kind": "python", "behavior": "explicit",
              "effect": "local_commit", "direction": "in", "mode": "action",
              "cardinality": "one", "port_type": {"type": "null"}}, ["action"]),
            ({"port_id": "run", "text": "rerun_metadata"}, []),
            ({"port_id": "run", "text": "EXACT_VALUE"}, ["value"]),
        ]
        ordered = sorted([entries[key] for key in ("action", "value", "split", "composition")],
                         key=lambda entry: entry["definition"]["ref"]["object"])
        for offset in range(5):
            cases.append(({"port_id": "run", "offset": offset, "limit": 1}, None))
        for filters, keys in cases:
            expected = (ordered[filters["offset"]:filters["offset"] + 1] if keys is None else
                        sorted([entries[key] for key in keys],
                               key=lambda entry: entry["definition"]["ref"]["object"]))
            before = records(runtime.workspace.database)
            assert catalog.query(**filters) == canonical_page(runtime.workspace.database, expected,
                total=4 if keys is None else len(expected), offset=filters.get("offset", 0))
            for ref, declaration in declarations.values():
                assert catalog.inspect(ref)["body"] == declaration
            assert records(runtime.workspace.database) == before
            assert_no_discovered_effects(tmp_path)

        # Retain this candidate's actual module and use the existing JSON consumer.
        code = retained_module(runtime, root, catalog_module)
        query_definition = put(runtime, catalog_definition(code))
        consumer_definition = put(runtime, node_library.node_definition(
            retained_module(runtime, root, node_library), "select"))
        host = runtime, root, code, query_definition, consumer_definition
        node, consumer = place_query(host, {"kind": "json", "value": {}})
        for filters, keys in cases:
            if keys is None or filters == {"port_id": "run"}:
                continue  # Newly published query/consumer also declare run.
            # Queries for action run must exclude the two read/pure infrastructure leaves.
            if filters == {"port_id": "run", "mode": "action"}:
                filters = {**filters, "behavior": "explicit"}
            expected = sorted([entries[key] for key in keys],
                              key=lambda entry: entry["definition"]["ref"]["object"])
            # Selection cases need fresh requests, not a growing ownership tree.
            edit(runtime, root, [{"kind": "settings", "child": "query", "settings": {
                "request": {"kind": "json", "value": filters}}}])
            before = records(runtime.workspace.database)
            answer = canonical_page(runtime.workspace.database, expected)
            assert runtime.evaluate({"node": node, "port": "value"})["value"]["value"] == answer
            assert runtime.evaluate({"node": consumer, "port": "value"})["value"]["value"] == answer
            assert records(runtime.workspace.database) == before
            assert before["executions"] == []
            assert_no_discovered_effects(tmp_path)

        ordered = sorted([entries["value"], entries["composition"]],
                         key=lambda entry: entry["definition"]["ref"]["object"])
        for offset in range(3):
            edit(runtime, root, [{"kind": "settings", "child": "query", "settings": {
                "request": {"kind": "json", "value": {
                    "port_id": "résumé/東京.*?", "offset": offset, "limit": 1}}}}])
            before = records(runtime.workspace.database)
            expected = canonical_page(runtime.workspace.database, ordered[offset:offset + 1],
                                      total=2, offset=offset)
            assert runtime.evaluate({"node": consumer, "port": "value"})["value"]["value"] == expected
            assert records(runtime.workspace.database) == before
            assert_no_discovered_effects(tmp_path)

        assert runtime.inspect(root)["body"]["children"] == {
            "query": node, "query-consumer": consumer}


def test_cardinality_filters_real_leaves_and_compositions_on_the_same_port(query_host, tmp_path):
    runtime, root, _, _, _ = query_host
    catalog = DefinitionCatalog(runtime.workspace)
    entries = {}
    declarations = {}
    for shape in ("one", "many", "decoy"):
        declared_ports = [
            {"id": "shape_items", "direction": "in", "mode": "value",
             "cardinality": "many" if shape == "many" else "one", "type": deepcopy(TEXT)},
            {"id": "result", "direction": "out", "mode": "value",
             "cardinality": "one", "type": deepcopy(TEXT)},
            {"id": "run", "direction": "in", "mode": "action",
             "cardinality": "one", "type": {"type": "null"}},
            {"id": "finished", "direction": "out", "mode": "action",
             "cardinality": "one", "type": {"type": "null"}},
        ]
        if shape == "decoy":
            # A legal cross-port decoy: its many input has a different schema.
            declared_ports.append({"id": "batches", "direction": "in", "mode": "value",
                                   "cardinality": "many", "type": deepcopy(JSON)})
        ref, body = persist_leaf(runtime, root, tmp_path, "shape_" + shape,
                                 declared_ports=declared_ports)
        declarations[shape] = (ref, deepcopy(body))
        entries[shape] = {"definition": ref, "label": "shape_" + shape,
            "label_source": "python_entrypoint", "implementation_kind": "python",
            "ports": deepcopy(declared_ports), "execution": {"behavior": "pure", "effects": []},
            "capabilities": None}

    for shape in ("one", "many"):
        child = declarations[shape][0]
        body = {"ports": [port("shape_items", "in", many=shape == "many"), port("result")],
            "defaults": {}, "state": deepcopy(EMPTY_STATE),
            "execution": {"behavior": "pure", "effects": []},
            "implementation": {"kind": "composition", "children": [
                {"key": "leaf", "definition": child, "settings": {}}],
                "bindings": [], "actions": [], "exposed": {
                    key: [{"source": {"child": "leaf", "port": key},
                           "read": "current", "gate": None}]
                    for key in ("shape_items", "result")}}}
        ref = put(runtime, body)
        key = "composition_" + shape
        declarations[key] = (ref, deepcopy(body))
        entries[key] = {"definition": ref, "label": "composition",
            "label_source": "implementation_kind", "implementation_kind": "composition",
            "ports": [port("shape_items", "in", many=shape == "many"), port("result")],
            "execution": {"behavior": "pure", "effects": []}, "capabilities": None}

    cases = [
        ({}, ["one", "many", "decoy", "composition_one", "composition_many"]),
        ({"cardinality": None}, ["one", "many", "decoy", "composition_one", "composition_many"]),
        ({"cardinality": "one"}, ["one", "many", "decoy", "composition_one", "composition_many"]),
        ({"cardinality": "many"}, ["many", "decoy", "composition_many"]),
        ({"cardinality": "one", "direction": "in", "mode": "value", "port_type": TEXT},
         ["one", "decoy", "composition_one"]),
        ({"cardinality": "many", "direction": "in", "mode": "value", "port_type": TEXT},
         ["many", "composition_many"]),
        ({"cardinality": "many", "direction": "in", "port_type": JSON}, ["decoy"]),
        ({"cardinality": "many", "direction": "out"}, []),
        ({"cardinality": "one", "direction": "out", "mode": "value", "port_type": TEXT},
         ["one", "many", "decoy", "composition_one", "composition_many"]),
        ({"cardinality": "many", "mode": "action"}, []),
        ({"cardinality": "one", "direction": "in", "mode": "action", "port_type": {"type": "null"}},
         ["one", "many", "decoy"]),
        ({"cardinality": "one", "direction": "out", "mode": "action"}, ["one", "many", "decoy"]),
        ({"cardinality": "many", "mode": "action", "port_type": TEXT}, []),
        ({"cardinality": "many", "direction": "in", "port_type": {}}, []),
        ({"cardinality": "many", "port_type": TEXT, "implementation_kind": "composition",
          "behavior": "pure"}, ["composition_many"]),
        ({"cardinality": "many", "port_type": TEXT, "implementation_kind": "python"}, ["many"]),
        ({"cardinality": "many", "behavior": "explicit"}, []),
        ({"cardinality": "many", "effect": "local_read"}, []),
    ]
    many = sorted([entries[key] for key in ("many", "decoy", "composition_many")],
                  key=lambda entry: entry["definition"]["ref"]["object"])
    for offset in range(4):
        cases.append(({"cardinality": "many", "offset": offset, "limit": 1},
                      [key for key, entry in entries.items() if entry in many[offset:offset + 1]]))
    for filters, keys in cases:
        expected = sorted([entries[key] for key in keys],
                          key=lambda entry: entry["definition"]["ref"]["object"])
        before = records(runtime.workspace.database)
        total = 3 if "offset" in filters else len(expected)
        assert catalog.query("shape_", **filters) == canonical_page(
            runtime.workspace.database, expected, total=total, offset=filters.get("offset", 0))
        for ref, body in declarations.values():
            assert catalog.inspect(ref)["body"] == body
        assert records(runtime.workspace.database) == before
        assert before["executions"] == []
        assert_no_discovered_effects(tmp_path)

    node, consumer = place_query(query_host, {"kind": "json", "value": {
        "text": "shape_", "direction": "in", "mode": "value", "cardinality": "many",
        "port_type": deepcopy(TEXT)}}, "many-shapes")
    expected = sorted([entries["many"], entries["composition_many"]],
                      key=lambda entry: entry["definition"]["ref"]["object"])
    before = records(runtime.workspace.database)
    answer = canonical_page(runtime.workspace.database, expected)
    result = runtime.evaluate({"node": node, "port": "value"})
    assert result["value"] == {"kind": "json", "value": answer}
    result["value"]["value"]["entries"][0]["ports"].clear()
    assert runtime.evaluate({"node": consumer, "port": "value"})["value"] == {
        "kind": "json", "value": answer}
    assert records(runtime.workspace.database) == before
    assert before["executions"] == []
    assert_no_discovered_effects(tmp_path)

    # Keep the native publication boundary: many outputs cannot be admitted yet.
    unsupported = deepcopy(declarations["decoy"][1])
    unsupported["ports"][-1]["direction"] = "out"
    before = records(runtime.workspace.database)
    refused = runtime.invoke({"id": "many-output-decoy", "op": "definition.put",
                              "args": {"body": unsupported}})
    assert refused["error"]["code"] == "unsupported_operation"
    after = records(runtime.workspace.database)
    for table in ("objects", "code", "executions"):
        assert after[table] == before[table]
    assert_no_discovered_effects(tmp_path)


def test_composed_catalog_reads_exact_records_filters_unicode_and_bounded_pages(query_host, tmp_path):
    runtime, root, code, definition, _ = query_host
    original = deepcopy(code)
    declaration = catalog_definition(code)
    assert code == original
    assert declaration["execution"] == {"behavior": "read", "effects": ["local_read"]}
    assert declaration["state"] == EMPTY_STATE
    assert declaration["defaults"] == {}
    assert declaration["ports"][0] == port("run", "in", action=True)
    assert declaration["ports"][1]["id"] == "request"
    assert declaration["ports"][1]["cardinality"] == "one"
    assert declaration["ports"][1]["direction"] == "in"
    assert declaration["ports"][2] == port("value", schema=JSON)
    declaration["implementation"]["code"]["source"]["object"] = "local-edit"
    declaration["ports"][1]["type"]["properties"]["value"]["properties"].clear()
    assert catalog_definition(code)["implementation"]["code"]["source"] == code["source"]
    assert runtime.inspect(definition["ref"])["body"] == catalog_definition(code)

    first, _ = persist_leaf(runtime, root, tmp_path, "Straße_render", behavior="read",
                            effects=("local_read",))
    second, _ = persist_leaf(runtime, root, tmp_path, "Straße_commit", behavior="explicit",
                             effects=("local_commit", "local_read"))
    expected = sorted([
        expected_leaf(first, "Straße_render", "read", ["local_read"]),
        expected_leaf(second, "Straße_commit", "explicit", ["local_commit", "local_read"]),
    ], key=lambda entry: entry["definition"]["ref"]["object"])
    requests = [
        ({"text": "STRASSE"}, expected, 2),
        ({"text": "STRASSE", "implementation_kind": "python", "behavior": "explicit",
          "effect": "local_commit", "direction": "in", "mode": "action",
          "port_type": {"type": "null"}}, [expected_leaf(
              second, "Straße_commit", "explicit", ["local_commit", "local_read"])], 1),
        ({"text": "STRASSE", "direction": "out", "mode": "action"}, [], 0),
        ({"text": "STRASSE", "direction": "in", "mode": "value", "port_type": {}}, [], 0),
        ({"text": "STRASSE", "offset": 0, "limit": 1}, expected[:1], 2),
        ({"text": "STRASSE", "offset": 1, "limit": 1}, expected[1:], 2),
        ({"text": "STRASSE", "offset": 2, "limit": 1000}, [], 2),
        ({"text": "no matches"}, [], 0),
    ]
    query, consumer = place_query(query_host, {"kind": "json", "value": {}})
    for request, entries, total in requests:
        edit(runtime, root, [{"kind": "settings", "child": "query", "settings": {
            "request": {"kind": "json", "value": request}}}])
        before = records(runtime.workspace.database)
        answer = canonical_page(runtime.workspace.database, entries, total=total,
                                offset=request.get("offset", 0))
        for node in (query, consumer):
            observation = runtime.evaluate({"node": node, "port": "value"})
            assert observation["value"] == {"kind": "json", "value": answer}, observation
        assert records(runtime.workspace.database) == before
        assert before["executions"] == []
        assert_no_discovered_effects(tmp_path)

    assert runtime.inspect(root)["body"]["children"] == {
        "query": query, "query-consumer": consumer}

    # Explicit {} uses the direct API defaults, including all persisted graph definitions.
    node, _ = place_query(query_host, {"kind": "json", "value": {}}, "defaults")
    before = records(runtime.workspace.database)
    observed = runtime.evaluate({"node": node, "port": "value"})
    assert observed["value"]["value"] == DefinitionCatalog(runtime.workspace).query()
    observed["value"]["value"]["entries"].clear()
    assert runtime.evaluate({"node": node, "port": "value"})["value"]["value"]["entries"]
    assert records(runtime.workspace.database) == before
    assert_no_discovered_effects(tmp_path)


def test_query_occurrence_keeps_original_result_across_live_changes_reopen_and_replay(query_host, tmp_path,
                                                                                   monkeypatch):
    runtime, root, _, definition, _ = query_host
    first, _ = persist_leaf(runtime, root, tmp_path, "retained_match")
    expected = [expected_leaf(first, "retained_match", "pure", [])]
    persist_leaf(runtime, root, tmp_path, "retained_match_single", declared_ports=[
        port("items", "in"), port("run", "in", action=True), port("result")])
    request = {"kind": "json", "value": {"text": "retained_match", "port_id": "items", "cardinality": "many",
               "direction": "in", "mode": "value", "port_type": deepcopy(TEXT)}}
    original_request = deepcopy(request)
    query, consumer = place_query(query_host, request)
    request["value"]["cardinality"] = "one"
    request["value"]["port_id"] = "run"
    request["value"]["port_type"].clear()
    database = runtime.workspace.database
    assert records(database)["executions"] == []
    before = records(database)
    assert runtime.evaluate({"node": consumer, "port": "value"})["value"]["value"] == canonical_page(database, expected)
    assert records(database) == before

    accepted = {"id": "one-query", "op": "execution.submit", "args": {
        "target": {"node": query, "port": "run"},
        "expected_definition": definition["revision"], "inputs": {}, "parent": None}}
    receipt = runtime.invoke(accepted)
    assert receipt["disposition"] == "accepted", receipt
    terminal = runtime.inspect(receipt["refs"]["execution"])["body"]
    assert terminal["status"] == "succeeded", terminal
    assert terminal["dispatch"] == "not_dispatched"
    assert terminal["inputs"]["request"]["value"] == original_request
    original = saved(runtime, receipt)
    assert original["value"]["value"]["entries"] == expected
    assert original["value"]["value"]["total"] == 1
    assert {"kind": "definition", **definition} in original["sources"]
    assert len(records(database)["executions"]) == 1
    assert records(database) != before  # Only this explicit occurrence may persist evidence.
    assert_no_discovered_effects(tmp_path)
    changed = saved(runtime, receipt)
    changed["value"]["value"]["entries"][0]["ports"].clear()
    assert saved(runtime, receipt) == original

    second, _ = persist_leaf(runtime, root, tmp_path, "retained_match_later")
    expected.append(expected_leaf(second, "retained_match_later", "pure", []))
    expected.sort(key=lambda entry: entry["definition"]["ref"]["object"])
    before = records(database)
    fresh = runtime.evaluate({"node": consumer, "port": "value"})["value"]["value"]
    assert fresh == canonical_page(database, expected)
    assert fresh["cursor"] != original["value"]["value"]["cursor"]
    assert saved(runtime, receipt) == original
    assert records(database) == before
    assert_no_discovered_effects(tmp_path)

    runtime.close()
    with open_workspace(tmp_path) as reopened:
        assert records(database) == before

        def forbidden_leaf(*args, **kwargs):
            pytest.fail("Reading saved output or replaying a command invoked a leaf")

        with monkeypatch.context() as replay:
            replay.setattr(reopened, "_leaf", forbidden_leaf)
            assert saved(reopened, receipt) == original
            assert reopened.inspect(receipt["refs"]["execution"])["body"] == terminal
            assert reopened.invoke(accepted) == receipt
        assert reopened.evaluate({"node": consumer, "port": "value"})["value"]["value"] == canonical_page(database, expected)
        assert records(database) == before
        assert len(before["executions"]) == 1
        assert_no_discovered_effects(tmp_path)


@pytest.mark.parametrize("invalid_request,code", [
    ({"kind": "text", "value": "private-marker"}, "invalid_result"),
    ({"kind": "json"}, "invalid_command"),
    ({"kind": "json", "value": {}, "private-marker": 1}, "invalid_command"),
    ({"kind": "json", "value": []}, "invalid_result"),
    ({"kind": "json", "value": {"private-marker": 1}}, "invalid_result"),
    ({"kind": "json", "value": {"text": None}}, "invalid_selection"),
    ({"kind": "json", "value": {"behavior": ["private-marker"]}}, "invalid_selection"),
    ({"kind": "json", "value": {"effect": ""}}, "invalid_selection"),
    ({"kind": "json", "value": {"implementation_kind": 5}}, "invalid_selection"),
    ({"kind": "json", "value": {"direction": "private-marker"}}, "invalid_selection"),
    ({"kind": "json", "value": {"mode": "private-marker"}}, "invalid_selection"),
    ({"kind": "json", "value": {"cardinality": "private-marker"}}, "invalid_selection"),
    ({"kind": "json", "value": {"cardinality": True}}, "invalid_selection"),
    ({"kind": "json", "value": {"cardinality": ["private-marker"]}}, "invalid_selection"),
    ({"kind": "json", "value": {"cardinality": {"private-marker": "many"}}}, "invalid_selection"),
    ({"kind": "json", "value": {"port_type": True}}, "invalid_selection"),
    ({"kind": "json", "value": {"offset": True}}, "invalid_selection"),
    ({"kind": "json", "value": {"limit": 1001}}, "invalid_selection"),
    ({"kind": "json", "value": {"port_type": {"format": "private-marker"}}}, "unsupported_schema"),
    ({"kind": "json", "value": {"text": "private-marker" * 6000}}, "size_limit"),
])
def test_query_errors_are_sanitized_read_only_and_correctable(query_host, tmp_path, invalid_request, code):
    runtime, _, _, _, _ = query_host
    node, _ = place_query(query_host, invalid_request)
    before = records(runtime.workspace.database)
    failure = runtime.evaluate({"node": node, "port": "value"})
    assert failure["error"]["code"] == code, failure
    assert "private-marker" not in json.dumps(failure)
    assert records(runtime.workspace.database) == before
    assert_no_discovered_effects(tmp_path)
    # Override the invalid authored input on the same ordinary node at Play.
    receipt = submit(runtime, node, "corrected", {"request": {"kind": "json", "value": {
        "text": "no matching definition"}}})
    assert saved(runtime, receipt)["value"]["value"]["entries"] == []
    assert runtime.inspect(receipt["refs"]["execution"])["body"]["status"] == "succeeded"
    assert_no_discovered_effects(tmp_path)


@pytest.mark.parametrize("value,code", [
    ({"kind": "json", "value": {"private-marker": 1}}, "invalid_selection"),
    ({"kind": "text", "value": "private-marker"}, "invalid_selection"),
    ({"kind": "json"}, "invalid_selection"),
    ({"kind": "json", "value": {"limit": True}}, "invalid_selection"),
    ({"kind": "json", "value": {"cardinality": "private-marker"}}, "invalid_selection"),
    ({"kind": "json", "value": {"cardinality": False}}, "invalid_selection"),
    ({"kind": "json", "value": {"cardinality": ["private-marker"]}}, "invalid_selection"),
    ({"kind": "json", "value": {"port_type": {"format": "private-marker"}}}, "unsupported_schema"),
    ({"kind": "json", "value": {"text": "private-marker" * 6000}}, "size_limit"),
])
def test_complete_request_validation_precedes_workspace_access(value, code):
    # A context without a runtime makes accidental workspace access observable.
    with pytest.raises(ApiError) as failure:
        execute_query(SimpleNamespace(), {"request": {"value": value, "sources": []}})
    assert failure.value.error["code"] == code
    assert "private-marker" not in json.dumps(failure.value.error)


def test_leaf_detaches_request_before_observing_workspace(query_host):
    runtime, _, _, _, _ = query_host
    request = {"text": "no matching definition", "port_id": "run", "port_type": {"type": "null"},
               "cardinality": "many"}

    class WorkspaceBoundary:
        @property
        def workspace(self):
            request["text"] = ""
            request["port_id"] = ""
            request["cardinality"] = "invalid"
            request["port_type"]["format"] = "unsupported"
            return runtime.workspace

    before = records(runtime.workspace.database)
    result = execute_query(SimpleNamespace(runtime=WorkspaceBoundary()), {
        "request": {"value": {"kind": "json", "value": request}, "sources": []}})
    assert result["value"]["value"] == canonical_page(runtime.workspace.database, [])
    assert records(runtime.workspace.database) == before


def test_malformed_cardinality_never_reaches_query_boundary(query_host, monkeypatch):
    runtime, _, _, _, _ = query_host

    def forbidden_query(*args, **kwargs):
        pytest.fail("Malformed request reached DefinitionCatalog.query")

    monkeypatch.setattr(DefinitionCatalog, "query", forbidden_query)
    before = records(runtime.workspace.database)
    for value in ("private-marker", True, [], {"private-marker": 1}):
        with pytest.raises(ApiError) as failure:
            execute_query(SimpleNamespace(runtime=runtime), {"request": {
                "value": {"kind": "json", "value": {"cardinality": value}}, "sources": []}})
        assert failure.value.error["code"] == "invalid_selection"
        assert "private-marker" not in json.dumps(failure.value.error)
    assert records(runtime.workspace.database) == before


@pytest.mark.parametrize("field,corrected_value", [("cardinality", "many"), ("port_id", "missing")])
def test_failed_selection_occurrence_remains_evidence_after_correction(query_host, tmp_path,
                                                                     field, corrected_value, monkeypatch):
    runtime, _, _, definition, _ = query_host
    code = runtime.inspect(definition["ref"])["body"]["implementation"]["code"]
    query_class = runtime._leaf(code).__globals__["DefinitionCatalog"]
    original_query = query_class.query
    calls = []

    def observed_query(catalog, *args, **kwargs):
        calls.append(deepcopy(kwargs))
        return original_query(catalog, *args, **kwargs)

    monkeypatch.setattr(query_class, "query", observed_query)
    request = {"kind": "json", "value": {field: "private-marker" if field == "cardinality" else ""}}
    node, _ = place_query(query_host, request)
    before = records(runtime.workspace.database)
    assert runtime.evaluate({"node": node, "port": "value"})["error"]["code"] == "invalid_selection"
    assert calls == []
    assert records(runtime.workspace.database) == before
    accepted = {"id": "failed-selection", "op": "execution.submit", "args": {
        "target": {"node": node, "port": "run"}, "expected_definition": definition["revision"],
        "inputs": {}, "parent": None}}
    failed = runtime.invoke(accepted)
    assert failed["disposition"] == "accepted", failed
    original = runtime.inspect(failed["refs"]["execution"])["body"]
    assert original["status"] == "failed"
    assert original["error"]["code"] == "invalid_selection"
    assert calls == []
    corrected = submit(runtime, node, "fresh-selection", {
        "request": {"kind": "json", "value": {field: corrected_value}}})
    assert saved(runtime, corrected)["value"]["value"]["total"] == 0
    assert calls == [{field: corrected_value}]
    assert runtime.inspect(failed["refs"]["execution"])["body"] == original
    assert runtime.invoke(accepted) == failed
    assert calls == [{field: corrected_value}]
    assert len(records(runtime.workspace.database)["executions"]) == 2
    assert_no_discovered_effects(tmp_path)


def test_legacy_query_refuses_port_id_until_explicit_adoption_preserving_identity(query_host, tmp_path):
    runtime, root, code, current, _ = query_host
    previous = catalog_definition(code)
    del previous["ports"][1]["type"]["properties"]["value"]["properties"]["port_id"]
    old = put(runtime, previous)
    node = edit(runtime, root, [add("legacy", old, {"request": {
        "kind": "json", "value": {}}})])["refs"]["legacy"]
    assert runtime.inspect(old["ref"])["body"] == previous
    before = records(runtime.workspace.database)
    default = runtime.evaluate({"node": node, "port": "value"})
    assert "error" not in default
    assert DefinitionCatalog(runtime.workspace).query(port_id=None) == default["value"]["value"]
    assert records(runtime.workspace.database) == before

    inputs = {"request": {"kind": "json", "value": {"port_id": "missing"}}}
    refused_command = {"id": "legacy-selector", "op": "execution.submit", "args": {
        "target": {"node": node, "port": "run"}, "expected_definition": old["revision"],
        "inputs": inputs, "parent": None}}
    refused = runtime.invoke(refused_command)
    assert refused["disposition"] == "rejected"
    assert refused["error"]["code"] == "invalid_command"
    assert records(runtime.workspace.database)["executions"] == []
    assert runtime.inspect(node)["body"]["definition"] == old
    # Editing retains an unsent draft; the old schema refuses it at the read boundary.
    edit(runtime, root, [{"kind": "settings", "child": "legacy", "settings": inputs}])
    before = records(runtime.workspace.database)
    assert runtime.evaluate({"node": node, "port": "value"})["error"]["code"] == "invalid_result"
    assert records(runtime.workspace.database) == before
    assert before["executions"] == []
    assert runtime.inspect(old["ref"])["body"] == previous
    edit(runtime, root, [{"kind": "adopt", "child": "legacy", "definition": current},
                         {"kind": "settings", "child": "legacy", "settings": inputs}])
    assert runtime.inspect(root)["body"]["children"]["legacy"] == node
    assert runtime.inspect(node)["body"]["definition"] == current
    assert runtime.inspect(old["ref"])["body"] == previous
    before = records(runtime.workspace.database)
    assert runtime.evaluate({"node": node, "port": "value"})["value"]["value"] == canonical_page(
        runtime.workspace.database, [])
    assert records(runtime.workspace.database) == before
    receipt = submit(runtime, node, "adopted-selector")
    assert saved(runtime, receipt)["value"]["value"]["entries"] == []
    assert runtime.invoke(refused_command) == refused
    assert len(records(runtime.workspace.database)["executions"]) == 1
    assert_no_discovered_effects(tmp_path)


def test_exact_selector_preserves_native_storage_failures(query_host, tmp_path):
    runtime, _, _, _, _ = query_host
    database = runtime.workspace.database
    before = records(database)
    runtime.workspace.database = tmp_path / "absent-directory" / "workspace.sqlite3"
    try:
        with pytest.raises(sqlite3.OperationalError, match="unable to open database"):
            DefinitionCatalog(runtime.workspace).query(port_id="run")
        with pytest.raises(sqlite3.OperationalError, match="unable to open database"):
            execute_query(SimpleNamespace(runtime=runtime), {"request": {"value": {
                "kind": "json", "value": {"port_id": "missing"}}, "sources": []}})
    finally:
        runtime.workspace.database = database
    assert records(database) == before
    assert_no_discovered_effects(tmp_path)


def test_additive_cardinality_field_keeps_persisted_query_declarations(query_host):
    runtime, root, code, _, _ = query_host
    previous = catalog_definition(code)
    del previous["ports"][1]["type"]["properties"]["value"]["properties"]["cardinality"]
    old = put(runtime, previous)
    node = edit(runtime, root, [add("old-query", old, {"request": {
        "kind": "json", "value": {}}})])["refs"]["old-query"]
    published = put(runtime, catalog_definition(code))
    assert old["revision"] != published["revision"]
    assert runtime.inspect(old["ref"])["body"] == previous
    assert "error" not in runtime.evaluate({"node": node, "port": "value"})
    assert "cardinality" in runtime.inspect(published["ref"])["body"]["ports"][1][
        "type"]["properties"]["value"]["properties"]
    null_node, _ = place_query(query_host, {"kind": "json", "value": {"cardinality": None}}, "null")
    before = records(runtime.workspace.database)
    assert runtime.evaluate({"node": null_node, "port": "value"})["value"] == runtime.evaluate(
        {"node": node, "port": "value"})["value"]
    assert records(runtime.workspace.database) == before


@pytest.mark.parametrize("field,error_code", [
    ("sha256", "integrity_error"), ("artifact_sha256", "invalid_version"),
])
def test_query_publication_rejects_incorrect_capture_and_artifact_pins(query_host, field, error_code):
    runtime, _, code, _, _ = query_host
    changed = {**code, field: "0" * 64}
    before = records(runtime.workspace.database)
    receipt = runtime.invoke({"id": "invalid-publication", "op": "definition.put",
                              "args": {"body": catalog_definition(changed)}})
    assert receipt["disposition"] == "rejected"
    assert receipt["error"]["code"] == error_code
    after = records(runtime.workspace.database)
    # A rejected command has a receipt; it admits neither definition nor code.
    for table in ("objects", "code", "executions"):
        assert after[table] == before[table]


@pytest.mark.parametrize("field", ["text", "port_id"])
def test_request_utf8_byte_boundary_and_missing_input(query_host, field):
    runtime, root, _, definition, _ = query_host
    node = edit(runtime, root, [add("missing", definition)])["refs"]["missing"]
    before = records(runtime.workspace.database)
    assert runtime.evaluate({"node": node, "port": "value"})["error"]["code"] == "missing_port"
    assert records(runtime.workspace.database) == before
    base = {"kind": "json", "value": {field: ""}}
    overhead = len(json.dumps(base, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
    payload_bytes = 65536 - overhead
    base["value"][field] = "é" * (payload_bytes // 2) + "x" * (payload_bytes % 2)
    node, _ = place_query(query_host, base, "byte-bound")
    before = records(runtime.workspace.database)
    assert runtime.evaluate({"node": node, "port": "value"})["value"]["value"] == canonical_page(
        runtime.workspace.database, [])
    assert records(runtime.workspace.database) == before
    base["value"][field] += "x"
    node, _ = place_query(query_host, base, "over-bound")
    before = records(runtime.workspace.database)
    assert runtime.evaluate({"node": node, "port": "value"})["error"]["code"] == "size_limit"
    assert records(runtime.workspace.database) == before


def test_composed_catalog_guide_runs_against_installed_wheel(tmp_path, monkeypatch):
    guide = (Path(__file__).resolve().parents[1] / "docs/catalog.md").read_text(encoding="utf-8")
    example = guide.split("## Querying through a node", 1)[1].split("```python\n", 1)[1].split("```", 1)[0]
    monkeypatch.chdir(tmp_path)
    exec(compile(example, "docs/catalog.md", "exec"), {})
    with closing(sqlite3.connect(tmp_path / "workspace/.plaina/workspace.sqlite3")) as connection:
        assert connection.execute("SELECT COUNT(*) FROM executions").fetchone()[0] == 0
