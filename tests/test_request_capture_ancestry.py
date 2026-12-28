"""Follow retained contributors through the loopback host and reopen the evidence."""

from hashlib import sha256
from pathlib import Path

from plaina import capture_ancestry, node_library
from test_capture_catalog import expected_capture, measured
from test_capture_derivation import capture_source, evaluate, place, put, requests
from test_host import api, command, inspect, play, serving
from test_runtime import add, binding


def publish(server, root, module, declare):
    path = Path(module.__file__)
    file = command(server, "file.reference", {"owner": root, "path": str(path)})["refs"]["file"]
    capture = command(server, "source.capture", {"file": file})["refs"]["capture"]
    digest = sha256(path.read_bytes()).hexdigest()
    code = {"source": capture, "sha256": digest, "artifact_sha256": api(server)["artifact_sha256"] or digest}
    return put(server, declare(code))


def trace_node(server, root):
    definition = publish(server, root, capture_ancestry, capture_ancestry.capture_ancestry_definition)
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
        select = publish(server, root, node_library, lambda code: node_library.node_definition(code, "select"))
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


def test_inclusive_bounds_and_no_partial_report(tmp_path):
    with serving(tmp_path) as server:
        root = command(server, "composition.create", {"name": "Limits"})["refs"]["composition"]
        store = server.runtime.sources
        leaves = [store.retain(b"same") for _ in range(127)]
        wide = store.retain(b"wide", derived_from=leaves)
        node = place(server, root, [add("trace", trace_node(server, root), settings(wide))])["trace"]
        assert [item["ref"] for item in evaluate(server, node)["value"]["value"]["vertices"]] == [wide, *leaves]
        choose(server, root, store.retain(b"overflow", derived_from=[wide]))
        refused(server, node, 413, "size_limit")
        shared = store.retain(b"shared", derived_from=leaves[:1] * 256)
        dense = store.retain(b"dense", derived_from=[shared] * 255 + leaves[:1])
        choose(server, root, dense)
        report = evaluate(server, node)["value"]["value"]
        assert len(report["vertices"]) == 3 and len(report["edges"]) == 512
        choose(server, root, store.retain(b"overflow", derived_from=[dense]))
        refused(server, node, 413, "size_limit")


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
            ({"selection": {"start": 4, "end": 2}}, 400, "integrity_error"),
            ({"sha256": "0" * 64}, 400, "integrity_error"),
        ):
            refused(server, node, status, code)
