"""Discover direct capture contributors through retained graphs and real loopback HTTP."""

from hashlib import sha256
from http.server import BaseHTTPRequestHandler
from pathlib import Path

import pytest

from plaina import capture_nodes, node_library, sources
import plaina.text as text_module
from plaina.api import ApiError
from plaina.definitions import text_definition
from plaina.sources import SourceError, capture_catalog_definition
from test_capture_catalog import expected_capture, measured
from test_file_catalog import execution_count, rows
from test_host import api, command, inspect, serving
from test_runtime import EMPTY_STATE, add, binding, port


@pytest.fixture
def requests(monkeypatch):
    recorded = []
    log = BaseHTTPRequestHandler.log_request

    def record(handler, code="-", size="-"):
        recorded.append((handler.command, handler.path, code))
        log(handler, code, size)

    monkeypatch.setattr(BaseHTTPRequestHandler, "log_request", record)
    return recorded


def publish(server, root, module, entrypoint, declare):
    artifact = api(server)["artifact_sha256"]
    assert artifact is not None, "Requires the installed candidate wheel"
    path = Path(module.__file__)
    file = command(server, "file.reference", {"owner": root, "path": str(path)})["refs"]["file"]
    capture = command(server, "source.capture", {"file": file})["refs"]["capture"]
    code = {"source": capture, "sha256": sha256(path.read_bytes()).hexdigest(),
            "artifact_sha256": artifact, "entrypoint": entrypoint}
    return put(server, declare(code))


def put(server, body):
    ref = command(server, "definition.put", {"body": body})["refs"]["definition"]
    snapshot = inspect(server, ref)
    assert snapshot["body"] == body
    return {"ref": ref, "revision": snapshot["revision"]}


def place(server, root, edits):
    return command(server, "graph.edit", {"composition": root, "edits": edits,
        "expected_revision": inspect(server, root)["body"]["graph_revision"]})["refs"]


def catalogue(server, root):
    return publish(server, root, sources, "execute_capture_catalog",
                   lambda code: capture_catalog_definition(code, include_derived_from=True))


def evaluate(server, node):
    return api(server, "POST", "/api/evaluate", {"port": {"node": node, "port": "value"}, "frame": None})


def selection(manifest, offset=0):
    return {"kind": "json", "value": {"derived_from": manifest, "offset": offset, "limit": 1}}


def test_find_direct_derivatives_after_reopen(tmp_path, monkeypatch, requests):
    workspace = tmp_path / "workspace"
    path = tmp_path / "manifest.txt"
    path.write_bytes(b"manifest")
    with serving(workspace) as server:
        root = command(server, "composition.create", {"name": "Direct inputs"})["refs"]["composition"]
        file = command(server, "file.reference", {"owner": root, "path": str(path)})["refs"]["file"]
        manifest = command(server, "source.capture", {"file": file})["refs"]["capture"]
        store = server.runtime.sources
        other = store.retain(b"other manifest")
        same_bytes = store.retain(b"manifest")
        store.retain(b"parent only", file=file, parent=manifest)
        first = store.retain(b"first request", derived_from=[manifest, manifest])
        second = store.retain(b"second request", file=file, parent=manifest, derived_from=[other, manifest])
        store.retain(b"grandchild", derived_from=[first])
        first_entry = expected_capture(store, first, b"first request", lineage=[manifest, manifest])
        second_entry = expected_capture(store, second, b"second request", file=file,
                                        parent=manifest, lineage=[other, manifest])
        expected = sorted([first_entry, second_entry], key=lambda entry: entry["ref"]["object"])
        catalog = catalogue(server, root)
        nodes = place(server, root, [add(key, catalog, {"request": selection(manifest, offset)})
                                     for offset, key in enumerate(("first", "second"))])
        path.unlink()

    with serving(workspace) as reopened:
        store = reopened.runtime.sources
        before = rows(store)
        with measured(store, monkeypatch, [path]) as counts:
            assert store.query_captures(file=file, parent=manifest, derived_from=manifest) == {
                "entries": [second_entry], "total": 1, "offset": 0, "limit": 50}
            assert store.query_captures(derived_from=same_bytes)["total"] == 0
            assert store.query_captures(derived_from={**manifest, "object": "unknown"})["total"] == 0
            assert store.query_captures(derived_from=manifest, file={**file, "object": "absent"})["total"] == 0
            assert store.query_captures(derived_from=manifest, parent=other)["total"] == 0
            assert counts["begin"] == 5
            for invalid, error in (({**manifest, "workspace": "foreign"}, "missing_reference"),
                                   ({"workspace": store.workspace}, "invalid_command"),
                                   ({**manifest, "object": ""}, "invalid_command"),
                                   ({**manifest, "extra": 1}, "invalid_command")):
                with pytest.raises(SourceError) as failure:
                    store.query_captures(derived_from=invalid)
                assert failure.value.error["code"] == error
            assert counts["begin"] == 5
        start = len(requests)
        pages = [evaluate(reopened, nodes[key])["value"] for key in ("first", "second")]
        assert requests[start:] == [("POST", "/api/evaluate", 200)] * 2
        assert len({page["value"]["entries"][0]["ref"]["object"] for page in pages}) == 2
        assert pages == [{"kind": "json", "value": {"entries": [entry], "total": 2,
                          "offset": offset, "limit": 1}} for offset, entry in enumerate(expected)]
        assert rows(store) == before


def capture_source(ref, data, **fields):
    digest = sha256(data).hexdigest()
    return {"kind": "capture", "ref": ref, "revision": digest, "sha256": digest,
            "encoding": "utf-8", **fields}


def test_manifest_join_operation_derivation_survives_http_reopen_and_replay(tmp_path, requests):
    workspace = tmp_path / "workspace"
    path = tmp_path / "manifest.txt"
    original = "head\r\nbeta \u03a9\r\ntail".encode()
    path.write_bytes(original)
    excerpt = {"start": 6, "end": 12}
    prepared = "Review: beta \u03a9".encode()
    effect = workspace / "requests.txt"
    with serving(workspace) as server:
        root = command(server, "composition.create", {"name": "Prepare a request"})["refs"]["composition"]
        file = command(server, "file.reference", {"owner": root, "path": str(path)})["refs"]["file"]
        manifest = command(server, "source.capture", {"file": file, "selection": excerpt})["refs"]["capture"]
        prefix = command(server, "file.create", {"owner": root, "relative_path": "prefix.txt",
            "content": "Review:", "encoding": "utf-8", "immutable": True})["refs"]["capture"]
        reader = publish(server, root, capture_nodes, "execute_text",
                         lambda code: capture_nodes.capture_definition(code, "text"))
        join = publish(server, root, text_module, "plaina.text:join", lambda code: text_definition(code, "join"))
        catalog = catalogue(server, root)
        select = publish(server, root, node_library, "execute_select",
                         lambda code: node_library.node_definition(code, "select"))
        operation_source = (
            'def execute(context, inputs):\n'
            '    request = inputs["request"]["value"]\n'
            '    with (context.runtime.workspace.path / "requests.txt").open("ab") as stream:\n'
            '        stream.write(request["value"].encode("utf-8"))\n'
            '    return {"value": request}\n')
        code_ref = command(server, "file.create", {"owner": root, "relative_path": "prepare.py",
            "content": operation_source, "encoding": "utf-8", "immutable": True})["refs"]["capture"]
        code = {"source": code_ref, "sha256": sha256(operation_source.encode()).hexdigest(),
                "entrypoint": "execute", "artifact_sha256": api(server)["artifact_sha256"]}
        operation = put(server, {"ports": [port("request", "in"), port("run", "in", action=True), port("value")],
            "defaults": {}, "state": EMPTY_STATE, "execution": {"behavior": "explicit", "effects": ["local_commit"]},
            "implementation": {"kind": "python", "code": code}})
        nodes = place(server, root, [
            add("prefix", reader, {"capture": {"kind": "capture", "value": prefix}}),
            add("manifest", reader, {"capture": {"kind": "capture", "value": manifest}}),
            add("join", join, {"separator": " "}), add("operation", operation),
            add("catalog", catalog, {"request": selection(manifest)}),
            add("select", select, {"path": {"kind": "json", "value": ["entries", 0]}}),
            binding(("manifest", "value"), ("join", "parts"), 1),
            binding(("prefix", "value"), ("join", "parts"), 0),
            binding(("join", "value"), ("operation", "request")),
            binding(("catalog", "value"), ("select", "input"))])
        assert not effect.exists()
        args = {"target": {"node": nodes["operation"], "port": "run"}, "inputs": {},
                "parent": None, "expected_definition": operation["revision"]}
        receipt = command(server, "execution.submit", args, "prepare-once")
        execution = receipt["refs"]["execution"]
        terminal = inspect(server, execution)["body"]
        assert terminal["status"] == "succeeded" and terminal["definition"] == operation
        closure = inspect(server, terminal["closure"])["body"]
        captured = closure["nodes"][nodes["operation"]["object"]]
        assert captured["definition"]["implementation"]["code"] == code
        assert captured["instance"]["definition"] == operation
        retained = terminal["inputs"]["request"]["sources"][-1]["ref"]
        text = {"kind": "text", "value": prepared.decode()}
        manifest_source = capture_source(manifest, original, selection=excerpt)
        retained_source = capture_source(retained, prepared)
        assert terminal["inputs"] == {"request": {"value": text, "sources": [
            capture_source(prefix, b"Review:"), {"kind": "definition", **reader}, manifest_source,
            {"kind": "definition", **join}, retained_source]}}
        assert effect.read_bytes() == prepared
        entry = expected_capture(server.runtime.sources, retained, prepared, lineage=[prefix, manifest])
        path.unlink()

    with serving(workspace) as reopened:
        assert inspect(reopened, execution)["body"] == terminal
        assert api(reopened, "POST", "/api/read", {"kind": "capture", "capture": manifest}) == {
            "value": {"kind": "text", "value": "beta \u03a9"}, "sources": [manifest_source]}
        before = rows(reopened.runtime.sources)
        selected = evaluate(reopened, nodes["select"])
        assert selected == {"value": {"kind": "json", "value": entry},
                            "sources": [{"kind": "definition", **catalog}, {"kind": "definition", **select}]}
        assert rows(reopened.runtime.sources) == before
        assert api(reopened, "POST", "/api/read", {"kind": "capture", "capture": selected["value"]["value"]["ref"]}) == {
            "value": text, "sources": [retained_source]}
        page_args = {"target": {"node": nodes["catalog"], "port": "run"}, "inputs": {},
                     "parent": None, "expected_definition": catalog["revision"]}
        page_receipt = command(reopened, "execution.submit", page_args, "retain-page")
        page_ref = page_receipt["refs"]["execution"]
        page_run = inspect(reopened, page_ref)["body"]
        assert page_run["status"] == "succeeded" and page_run["definition"] == catalog
        assert page_run["inputs"] == {"request": {"value": selection(manifest), "sources": []}}
        read_page = {"kind": "execution_output", "execution": page_ref, "port": "value"}
        saved = api(reopened, "POST", "/api/read", read_page)
        assert saved["value"] == {"kind": "json", "value": {
            "entries": [entry], "total": 1, "offset": 0, "limit": 1}}
        later = reopened.runtime.sources.retain(b"later request", derived_from=[manifest])
        late_entry = expected_capture(reopened.runtime.sources, later, b"later request", lineage=[manifest])

    with serving(workspace) as reopened:
        before = rows(reopened.runtime.sources)
        assert execution_count(reopened.runtime) == 2
        start = len(requests)
        assert command(reopened, "execution.submit", args, "prepare-once") == receipt
        assert command(reopened, "execution.submit", page_args, "retain-page") == page_receipt
        assert requests[start:] == [("POST", "/api/command", 200)] * 2
        assert execution_count(reopened.runtime) == 2
        assert effect.read_bytes() == prepared
        assert inspect(reopened, execution)["body"] == terminal
        assert inspect(reopened, terminal["closure"])["body"] == closure
        assert inspect(reopened, page_ref)["body"] == page_run
        assert api(reopened, "POST", "/api/read", {"kind": "capture", "capture": retained}) == {
            "value": text, "sources": [retained_source]}
        assert api(reopened, "POST", "/api/read", read_page) == saved
        assert evaluate(reopened, nodes["catalog"])["value"]["value"] == {
            "total": 2, "offset": 0, "limit": 1,
            "entries": [min((entry, late_entry), key=lambda item: item["ref"]["object"])]}
        assert rows(reopened.runtime.sources) == before


def test_capture_catalog_derivation_filter_is_opt_in():
    code = {"source": {"workspace": "w", "object": "c"}, "sha256": "0" * 64,
            "artifact_sha256": "1" * 64, "entrypoint": "execute_capture_catalog"}
    default = capture_catalog_definition(code)
    parent = capture_catalog_definition(code, include_parent=True)
    derived = capture_catalog_definition(code, include_derived_from=True)
    parent_and_derived = capture_catalog_definition(
        code, include_parent=True, include_derived_from=True)

    def fields(definition):
        return set(definition["ports"][1]["type"]["properties"]["value"]["properties"])

    assert fields(default) == {"file", "offset", "limit"}
    assert fields(parent) == {"file", "offset", "limit", "parent"}
    assert fields(derived) == {"file", "offset", "limit", "derived_from"}
    assert fields(parent_and_derived) == {"file", "offset", "limit", "parent", "derived_from"}
    with pytest.raises(ApiError) as invalid:
        capture_catalog_definition(code, include_derived_from=1)
    assert invalid.value.error["code"] == "invalid_declaration"
