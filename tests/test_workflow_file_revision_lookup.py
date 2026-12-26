"""Recover an earlier manifest excerpt from File evidence, not its current path."""

import sys
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace

import pytest

from plaina import sources
from plaina.api import ApiError
from plaina.runtime import open_workspace
from test_capture_catalog import expected_capture, measured
from test_capture_derivation import evaluate, requests
from test_file_catalog import execution_count, rows
from test_host import api, serving
from test_runtime import add, command, edit, page, put, submit


def place_catalog(runtime, root, evidence):
    data = Path(sources.__file__).read_bytes()
    artifact = runtime.describe()["artifact_sha256"]
    assert artifact is not None, "Requires the installed candidate wheel"
    code = {"source": runtime.sources.retain(data), "sha256": sha256(data).hexdigest(),
            "artifact_sha256": artifact, "entrypoint": "execute_capture_catalog"}
    catalog = put(runtime, sources.capture_catalog_definition(code, include_file_source=True))
    edits = []
    for offset, key in enumerate(("first", "second")):
        criteria = {"file_source": evidence, "limit": 1, "offset": offset}
        edits.append(add(key, catalog, {"request": {"kind": "json", "value": criteria}}))
    return edit(runtime, root, edits)["refs"]


def test_recover_matching_file_sources(tmp_path, monkeypatch, requests):
    workspace = tmp_path / "workspace"
    path = tmp_path / "manifest.txt"
    copy = tmp_path / "copy.txt"
    original = b"alpha-v1"
    digest = sha256(original).hexdigest()
    excerpt = {"start": 0, "end": 5}
    path.write_bytes(original)
    copy.write_bytes(original)
    with serving(workspace) as server:
        runtime = server.runtime
        store = runtime.sources
        root = page(runtime)
        file, other = [command(runtime, "file.reference", {"owner": root, "path": str(item)})["refs"]["file"]
                       for item in (path, copy)]
        observed = api(server, "POST", "/api/read", {
            "kind": "file_current", "file": file, "selection": excerpt})
        evidence, = observed["sources"]
        assert evidence == {"kind": "file", "ref": file, "sha256": digest, "revision": digest,
                            "encoding": "utf-8", "selection": excerpt}
        first = observed["value"]["value"]
        second = command(runtime, "source.capture", {"file": file, "selection": excerpt})["refs"]["capture"]
        assert first != second
        whole = command(runtime, "source.capture", {"file": file})["refs"]["capture"]
        command(runtime, "source.capture", {"file": file, "selection": {"start": 0, "end": 8}})
        command(runtime, "source.capture", {"file": other, "selection": excerpt})
        path.write_bytes(b"alpha-v2")
        command(runtime, "source.capture", {"file": file, "selection": excerpt})
        path.unlink()
        copy.unlink()
        expected = [expected_capture(store, ref, original, file=file, selection=excerpt)
                    for ref in sorted([first, second], key=lambda ref: ref["object"])]
        nodes = place_catalog(runtime, root, evidence)
        before = rows(store)
        with measured(store, monkeypatch, [path, copy]) as counts:
            pages = [evaluate(server, nodes[key])["value"] for key in ("first", "second")]
            assert counts["query"] == 2
            assert pages == [{"kind": "json", "value": {"entries": [entry], "total": 2,
                              "offset": offset, "limit": 1}} for offset, entry in enumerate(expected)]
            full_source = {key: value for key, value in evidence.items() if key != "selection"}
            matches = store.query_captures(file_source=full_source)
            assert matches["total"] == 1 and matches["entries"][0]["ref"] == whole
            unmatched = {**evidence, "sha256": "0" * 64, "revision": "0" * 64}
            assert store.query_captures(file_source=unmatched) == {
                "entries": [], "total": 0, "offset": 0, "limit": 50}
        for result in pages:
            selected = result["value"]["entries"][0]["ref"]
            assert api(server, "POST", "/api/read", {"kind": "capture", "capture": selected}) == {
                "value": {"kind": "text", "value": "alpha"},
                "sources": [{**evidence, "kind": "capture", "ref": selected}]}
        assert rows(store) == before
        receipt = submit(runtime, nodes["first"], "save-page")
        read_saved = {"kind": "execution_output", "execution": receipt["refs"]["execution"], "port": "value"}
        saved = api(server, "POST", "/api/read", read_saved)
        assert saved["value"] == pages[0]
        later = store.retain(original, file=file, selection=excerpt, parent=whole, derived_from=[first, first])

    with serving(workspace) as reopened:
        store = reopened.runtime.sources
        before = rows(store)
        start = len(requests)
        with measured(store, monkeypatch, [path, copy]) as counts:
            assert api(reopened, "POST", "/api/read", read_saved) == saved
            assert counts["query"] == 0
            filtered = store.query_captures(file_source=evidence, file=file, parent=whole, derived_from=first)
            assert filtered["total"] == 1 and filtered["entries"][0]["ref"] == later
            assert store.query_captures(file_source=evidence, parent=first)["total"] == 0
            assert store.query_captures(file_source=evidence, derived_from=whole)["total"] == 0
            assert evaluate(reopened, nodes["first"])["value"]["value"]["total"] == 3
            assert api(reopened, "POST", "/api/read", read_saved) == saved
        assert requests[start:] == [("POST", "/api/read", 200), ("POST", "/api/evaluate", 200),
                                    ("POST", "/api/read", 200)]
        assert all(route != "/api/command" for method, route, status in requests)
        assert rows(store) == before and execution_count(reopened.runtime) == 1


def test_unmatchable_interval_respects_pending_publication(tmp_path, monkeypatch):
    path = tmp_path / "manifest.txt"
    path.write_bytes(b"alpha-v1")
    with open_workspace(tmp_path / "workspace") as runtime:
        store = runtime.sources
        root = page(runtime)
        file = command(runtime, "file.reference", {"owner": root, "path": str(path)})["refs"]["file"]
        evidence, = runtime.read({"kind": "file_current", "file": file})["sources"]
        guard = sys.get_int_max_str_digits()
        impossible = {**evidence, "selection": {"start": 0, "end": 10**4300}}
        with measured(store, monkeypatch, [path]):
            assert store.query_captures(file_source=impossible, offset=2, limit=1) == {
                "entries": [], "total": 0, "offset": 2, "limit": 1}
        assert sys.get_int_max_str_digits() == guard

        def interrupt(point):
            if point == "journaled":
                raise InterruptedError("Pending publication")

        with monkeypatch.context() as patch:
            patch.setattr(store, "checkpoint", interrupt)
            with pytest.raises(InterruptedError, match="Pending publication"):
                store.handle("file.create", {"owner": root, "relative_path": "pending.txt",
                             "content": "pending", "encoding": "utf-8", "immutable": True},
                             operation_id="pending")
        with pytest.raises(sources.SourceError) as failure:
            store.query_captures(file_source=impossible)
        assert failure.value.error["code"] == "conflict"
        store.recover()
        assert store.query_captures(file_source=impossible)["total"] == 0


def test_invalid_evidence_refused_before_catalogue_query(tmp_path, monkeypatch):
    with open_workspace(tmp_path / "workspace") as runtime:
        store = runtime.sources
        file = {"workspace": store.workspace, "object": "file"}
        evidence = {"kind": "file", "ref": file, "sha256": "a" * 64, "revision": "a" * 64,
                    "encoding": "utf-8"}
        invalid = [
            ({"kind": "capture"}, "invalid_selection"), ({"encoding": "utf-16"}, "invalid_selection"),
            ({"revision": "b" * 64}, "invalid_selection"),
            ({"revision": "A" * 64, "sha256": "A" * 64}, "invalid_selection"),
            ({"revision": "abc", "sha256": "abc"}, "invalid_selection"),
            ({"ref": {**file, "workspace": "elsewhere"}}, "missing_reference"),
            ({"ref": None}, "invalid_command"), ({"ref": {**file, "object": ""}}, "invalid_command"),
            ({"unexpected": 1}, "invalid_command"), ({"selection": None}, "invalid_selection"),
            ({"selection": {"start": 5, "end": 2}}, "invalid_selection"),
            ({"selection": {"start": False, "end": 5}}, "invalid_selection"),
        ]
        cases = [({"file_source": {**evidence, **changes}}, error) for changes, error in invalid]
        cases.append(({"file_source": evidence, "file": {**file, "object": "other"}}, "invalid_selection"))
        cases.append(({"file_source": {key: evidence[key] for key in evidence if key != "encoding"}},
                      "invalid_command"))
        with measured(store, monkeypatch) as counts:
            for criteria, error in cases:
                with pytest.raises(sources.SourceError) as failure:
                    store.query_captures(**criteria)
                assert failure.value.error["code"] == error
                inputs = {"request": {"value": {"kind": "json", "value": criteria}, "sources": []}}
                with pytest.raises(ApiError) as refused:
                    sources.execute_capture_catalog(SimpleNamespace(runtime=runtime), inputs)
                assert refused.value.error["code"] == error
            assert counts["query"] == len(cases) and counts["begin"] == 0
