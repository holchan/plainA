"""Follow retained contributors through the loopback host and reopen the evidence."""

from contextlib import closing
import sqlite3
from unittest.mock import call, patch

import pytest

from plaina import capture_ancestry, node_library
from test_capture_catalog import expected_capture, measured
from test_capture_derivation import capture_source, evaluate, place, publish, requests
from test_host import api, command, inspect, play, serving
from test_runtime import add, binding


def trace_node(server, root):
    definition = publish(server, root, capture_ancestry, "execute_capture_ancestry",
                         capture_ancestry.capture_ancestry_definition)
    body = inspect(server, definition["ref"])["body"]
    assert body["execution"] == {"behavior": "read", "effects": ["local_read"]}
    return definition


def settings(ref):
    return {"capture": {"kind": "capture", "value": ref}}


def choose(server, root, ref):
    place(server, root, [{"kind": "settings", "child": "trace", "settings": settings(ref)}])


def refused(server, node, status, code):
    response = api(server, "POST", "/api/evaluate", {
        "port": {"node": node, "port": "value"}, "frame": None}, expected=status)
    assert set(response) == {"error"}
    assert response["error"]["code"] == code


def test_reopen_multihop_request_contributors(tmp_path, monkeypatch, requests):
    workspace = tmp_path / "workspace"
    path = tmp_path / "manifest.txt"
    original = "αlpha\nbeta\ngamma".encode()
    selection = {"start": 6, "end": 10}
    path.write_bytes(original)
    with serving(workspace) as server:
        root = command(server, "composition.create", {"name": "Review request"})["refs"]["composition"]
        file = command(server, "file.reference", {"owner": root, "path": str(path)})["refs"]["file"]
        manifest = command(server, "source.capture", {"file": file, "selection": selection})["refs"]["capture"]
        store = server.runtime.sources
        parent = store.retain(b"prior", file=file)
        equal = store.retain(original, file=file, parent=parent)
        prefix = store.retain(b"Review:")
        joined = store.retain(b"Review:beta", derived_from=[prefix, manifest])
        prepared = b"Review:beta" + original + b"Review:beta"
        final = store.retain(prepared, derived_from=[joined, equal, joined])
        expected = [
            expected_capture(store, final, prepared, lineage=[joined, equal, joined]),
            expected_capture(store, joined, b"Review:beta", lineage=[prefix, manifest]),
            expected_capture(store, equal, original, file=file, parent=parent),
            expected_capture(store, prefix, b"Review:"),
            expected_capture(store, manifest, original, file=file, selection=selection),
        ]
        trace = trace_node(server, root)
        select = publish(server, root, node_library, "execute_select",
                         lambda code: node_library.node_definition(code, "select"))
        nodes = place(server, root, [
            add("trace", trace, settings({**final, "object": "missing"})),
            add("pick", select, {"path": {"kind": "json", "value": ["vertices", 4, "ref"]}}),
            binding(("trace", "value"), ("pick", "input"))])
        count = store.query_captures()["total"]
        path.unlink()

    with serving(workspace) as server:
        store = server.runtime.sources
        refused(server, nodes["trace"], 404, "capture_missing")
        choose(server, root, {**final, "workspace": "foreign"})
        refused(server, nodes["trace"], 404, "missing_reference")
        choose(server, root, file)
        refused(server, nodes["trace"], 404, "capture_missing")
        choose(server, root, final)
        start = len(requests)
        with measured(store, monkeypatch, [path]) as counts:
            observation = evaluate(server, nodes["trace"])
            assert counts["begin"] == 5
            picked = evaluate(server, nodes["pick"])
            assert counts["begin"] == 10
        ancestry = observation["value"]["value"]
        assert ancestry == {"root": final, "vertex_count": 5, "edge_count": 5, "vertices": expected,
                            "edges": [
                                {"consumer": final, "contributor": joined, "index": 0},
                                {"consumer": final, "contributor": equal, "index": 1},
                                {"consumer": final, "contributor": joined, "index": 2},
                                {"consumer": joined, "contributor": prefix, "index": 0},
                                {"consumer": joined, "contributor": manifest, "index": 1}]}
        assert observation["sources"] == [capture_source(final, prepared), {"kind": "definition", **trace}]
        assert picked["value"] == {"kind": "json", "value": manifest}
        assert api(server, "POST", "/api/read", {"kind": "capture", "capture": picked["value"]["value"]}) == {
            "value": {"kind": "text", "value": "beta"},
            "sources": [capture_source(manifest, original, selection=selection)]}
        assert requests[start:] == [("POST", "/api/evaluate", 200)] * 2 + [("POST", "/api/read", 200)]
        assert store.query_captures()["total"] == count

        execution = play(server, nodes["trace"], "retain-ancestry")["refs"]["execution"]
        terminal = inspect(server, execution)["body"]
        assert terminal["status"] == "succeeded" and terminal["definition"] == trace
        assert terminal["inputs"] == {"capture": {"value": settings(final)["capture"], "sources": []}}
        assert terminal["outputs"] == {"value": observation}
        newer = store.retain(b"newer", derived_from=[final])
        choose(server, root, newer)

    with serving(workspace) as server:
        start = len(requests)
        current = evaluate(server, nodes["trace"])["value"]["value"]
        assert current["root"] == newer and current["vertices"][1:] == expected
        assert inspect(server, execution)["body"] == terminal
        assert api(server, "POST", "/api/read", {
            "kind": "execution_output", "execution": execution, "port": "value"}) == observation
        assert not any(route == "/api/command" for _, route, _ in requests[start:])
        assert server.runtime.sources.query_captures()["total"] == count + 1


def assert_ordered_report(server, node, vertices, edges):
    with patch.object(server.runtime, "inspect", wraps=server.runtime.inspect) as inspected:
        report = evaluate(server, node)["value"]["value"]
    assert inspected.call_args_list == [call(ref) for ref in vertices]
    assert report["root"] == vertices[0]
    assert report["vertex_count"] == len(vertices)
    assert [item["ref"] for item in report["vertices"]] == vertices
    assert report["edge_count"] == len(edges)
    assert report["edges"] == edges


def test_vertex_limit_and_no_partial_report(tmp_path):
    """Keep the WAL open without a transaction to isolate Windows last-close churn."""
    with serving(tmp_path) as server:
        root = command(server, "composition.create", {"name": "Vertices"})["refs"]["composition"]
        store = server.runtime.sources
        uri = store.database.as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, autocommit=True)) as peer:
            assert peer.execute("PRAGMA journal_mode").fetchone() == ("wal",)
            assert not peer.in_transaction
            leaves = [store.retain(b"same") for _ in range(127)]
            wide = store.retain(b"wide", derived_from=leaves)
            overflow = store.retain(b"overflow", derived_from=[wide])
            node = place(server, root, [add("trace", trace_node(server, root), settings(overflow))])["trace"]
            refused(server, node, 413, "size_limit")
            choose(server, root, wide)
            assert_ordered_report(server, node, [wide, *leaves], [
                {"consumer": wide, "contributor": leaf, "index": index}
                for index, leaf in enumerate(leaves)])


def test_edge_limit_and_no_partial_report(tmp_path):
    with serving(tmp_path) as server:
        root = command(server, "composition.create", {"name": "Edges"})["refs"]["composition"]
        store = server.runtime.sources
        leaf = store.retain(b"same")
        shared = store.retain(b"shared", derived_from=[leaf] * 256)
        inputs = [shared] * 255 + [leaf]
        dense = store.retain(b"dense", derived_from=inputs)
        overflow = store.retain(b"overflow", derived_from=[dense])
        node = place(server, root, [add("trace", trace_node(server, root), settings(overflow))])["trace"]
        refused(server, node, 413, "size_limit")
        choose(server, root, dense)
        edges = [{"consumer": dense, "contributor": ref, "index": index} for index, ref in enumerate(inputs)]
        edges.extend({"consumer": shared, "contributor": leaf, "index": index} for index in range(256))
        assert len(edges) == 512
        assert_ordered_report(server, node, [dense, shared, leaf], edges)


def test_refuse_corrupt_contributors_and_selection(tmp_path, monkeypatch):
    with serving(tmp_path) as server:
        root = command(server, "composition.create", {"name": "Integrity"})["refs"]["composition"]
        store = server.runtime.sources
        leaf = store.retain(b"input")
        joined = store.retain(b"joined", derived_from=[leaf])
        final = store.retain(b"final", derived_from=[leaf, joined])
        node = place(server, root, [add("trace", trace_node(server, root), settings(final))])["trace"]
        original = server.runtime.inspect

        def inspect_with_fault(ref):
            snapshot = original(ref)
            if ref == leaf:
                snapshot["body"].update(fault)
            return snapshot

        monkeypatch.setattr(server.runtime, "inspect", inspect_with_fault)
        for fault, status, code in (
            ({"derived_from": [joined]}, 400, "integrity_error"),
            ({"derived_from": [{**leaf, "object": "missing"}]}, 404, "capture_missing"),
            ({"derived_from": [{**leaf, "workspace": "foreign"}]}, 404, "missing_reference"),
            ({"derived_from": [{"object": "incomplete"}]}, 400, "integrity_error"),
            ({"file": joined}, 400, "integrity_error"),
            ({"selection": {"start": 4, "end": 2}}, 400, "integrity_error"),
            ({"sha256": "0" * 64}, 400, "integrity_error"),
        ):
            refused(server, node, status, code)


def create_file(server, root, name):
    return command(server, "file.create", {
        "owner": root, "relative_path": name, "content": "same", "encoding": "utf-8",
        "immutable": True})["refs"]


def test_validate_parent_links_only_between_contributors(tmp_path, monkeypatch):
    with serving(tmp_path) as server:
        root = command(server, "composition.create", {"name": "History"})["refs"]["composition"]
        first = create_file(server, root, "first.txt")
        second = create_file(server, root, "second.txt")
        store = server.runtime.sources
        prior = first["capture"]
        other = second["capture"]
        detached = store.retain(b"same")
        revision = store.retain(b"revision", file=first["file"], parent=prior, derived_from=[prior])
        final = store.retain(b"request", derived_from=[revision, other, detached])
        node = place(server, root, [add("trace", trace_node(server, root), settings(final))])["trace"]
        report = evaluate(server, node)["value"]["value"]
        assert [vertex["ref"] for vertex in report["vertices"]] == [final, revision, other, detached, prior]
        assert report["vertices"][1]["body"]["parent"] == prior
        assert report["edge_count"] == 4
        assert report["edges"][-1] == {"consumer": revision, "contributor": prior, "index": 0}

        original = server.runtime.inspect

        def corrupt_history(ref):
            snapshot = original(ref)
            if ref == child:
                snapshot["body"]["parent"] = parent
            return snapshot

        monkeypatch.setattr(server.runtime, "inspect", corrupt_history)
        for child, parent in ((revision, other), (revision, detached), (prior, revision)):
            refused(server, node, 400, "integrity_error")
            execution = play(server, node, "invalid-history-" + parent["object"])["refs"]["execution"]
            terminal = inspect(server, execution)["body"]
            assert terminal["status"] == "failed" and terminal["outputs"] is None
            assert terminal["error"]["code"] == "integrity_error"


def test_matching_siblings_do_not_expand_history(tmp_path, monkeypatch):
    with serving(tmp_path) as server:
        root = command(server, "composition.create", {"name": "Siblings"})["refs"]["composition"]
        refs = create_file(server, root, "original.txt")
        store = server.runtime.sources
        children = [store.retain(data, file=refs["file"], parent=refs["capture"])
                    for data in (b"first", b"second")]
        request = store.retain(b"both", derived_from=children)
        node = place(server, root, [add("trace", trace_node(server, root), settings(request))])["trace"]
        with measured(store, monkeypatch, []) as counts:
            report = evaluate(server, node)["value"]["value"]
            assert counts["begin"] == 3
        assert [vertex["ref"] for vertex in report["vertices"]] == [request, *children]
        assert [edge["contributor"] for edge in report["edges"]] == children
        assert all(child["body"]["parent"] == refs["capture"] for child in report["vertices"][1:])


@pytest.mark.parametrize("conflict", ["different_file", "no_file", "file_as_parent"])
def test_reject_contradictory_parent_only_claims(tmp_path, monkeypatch, conflict):
    with serving(tmp_path) as server:
        root = command(server, "composition.create", {"name": "Parent claims"})["refs"]["composition"]
        first = create_file(server, root, "first.txt")
        store = server.runtime.sources
        parent = first["capture"]
        child = store.retain(b"child", file=first["file"], parent=parent)
        invalid = {**child, "object": "capture-conflict"}
        file_id = None
        if conflict == "different_file":
            file_id = create_file(server, root, "second.txt")["file"]["object"]
        parent_id = parent["object"]
        with closing(sqlite3.connect(store.database)) as database, database:
            database.execute("PRAGMA foreign_keys=ON")
            insert = """INSERT INTO source_captures (id, file_id, digest, parent, derivation)
                        SELECT ?, ?, digest, ?, '[]' FROM source_captures WHERE id=?"""
            if conflict == "file_as_parent":
                file_id = parent_id = first["file"]["object"]
                database.execute(insert, (parent_id, file_id, None, parent["object"]))
            database.execute(insert, (invalid["object"], file_id, parent_id, parent["object"]))
            assert not database.execute("PRAGMA foreign_key_check").fetchall()
        request = invalid if conflict == "file_as_parent" else store.retain(b"both", derived_from=[invalid, child])
        node = place(server, root, [add("trace", trace_node(server, root), settings(request))])["trace"]
        with measured(store, monkeypatch, []) as counts:
            refused(server, node, 400, "integrity_error")
            assert counts["begin"] == (1 if conflict == "file_as_parent" else 3)
        execution = play(server, node, "invalid-parent")["refs"]["execution"]
        terminal = inspect(server, execution)["body"]
        assert terminal["status"] == "failed" and terminal["outputs"] is None
        assert terminal["error"]["code"] == "integrity_error"
    with serving(tmp_path) as server:
        assert inspect(server, execution)["body"] == terminal
