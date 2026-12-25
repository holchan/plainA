"""Discover a path, register its File and independently capture the report."""

from contextlib import closing
import os
import sqlite3

import pytest

from plaina.api import ApiError
from plaina.capture_nodes import capture_definition
from plaina.directories import directory_tree_definition, find_unique_file, unique_file_definition
from plaina.saved_outputs import saved_output_definition
from plaina.sources import reference_definition
from test_capture_nodes import installed_code, request
from test_directories import native_observer
from test_file_reference_action import output, registered_file, registrations, submit, traffic
from test_host import api, inspect, serving
from test_runtime import add, binding, edit, page, put


def settings(root, **options):
    return {"request": {"kind": "json", "value": {"path": str(root), "max_entries": 512, **options}}}


def preview(server, node, status=200):
    return api(server, "POST", "/api/evaluate", {
        "port": {"node": node, "port": "value"}, "frame": None}, expected=status)


def counts(server):
    with closing(sqlite3.connect(server.runtime.workspace.database)) as database:
        return database.execute("""
            SELECT (SELECT count(*) FROM source_files), (SELECT count(*) FROM source_captures),
                   (SELECT count(*) FROM objects WHERE kind = 'execution')
        """).fetchone()


def test_unique_manifest_before_registration(tmp_path, monkeypatch, traffic):
    workspace = tmp_path / "workspace"
    reports = tmp_path / "reports"
    incoming = reports / "incoming"
    incoming.mkdir(parents=True)
    manifest = incoming / "manifest.json"
    manifest.write_bytes(b'{"ticket":17}')
    for index in range(400):
        (reports / (f"{index:03}-" + "unrelated" * 7 + ".bin")).touch()
    expected = {"kind": "text", "value": str(manifest)}
    with serving(workspace) as server:
        runtime = server.runtime
        root = page(runtime)
        code = installed_code(runtime, root, "plaina.directories")
        tree = put(runtime, directory_tree_definition(code))
        finder = put(runtime, unique_file_definition(code))
        register = put(runtime, reference_definition(installed_code(runtime, root, "plaina.sources")))
        reader = put(runtime, saved_output_definition(installed_code(runtime, root, "plaina.saved_outputs"), "json"))
        capture = put(runtime, capture_definition(installed_code(runtime, root, "plaina.capture_nodes"), "capture"))
        nodes = edit(runtime, root, [
            add("tree", tree, settings(reports)),
            add("find", finder, settings(reports, basename=manifest.name)),
            add("register", register), binding(("find", "value"), ("register", "path")),
        ])["refs"]
        before = counts(server)
        traffic.clear()
        with native_observer(monkeypatch, reports) as scans:
            overflow = preview(server, nodes["tree"], 413)["error"]
            assert overflow["code"] == "size_limit" and "codec" in overflow["message"]
            assert scans["children"] == 402
        with native_observer(monkeypatch, reports) as scans:
            original = preview(server, nodes["find"])
            assert original["value"] == expected
            assert scans["children"] == 402 and scans["closed"] == 2

        def refused(status, code):
            result = preview(server, nodes["find"], status)
            assert set(result) == {"error"} and result["error"]["code"] == code
            assert str(reports) not in str(result)
            assert counts(server) == before and not traffic

        moved = manifest.rename(incoming / "Manifest.other")
        refused(404, "missing_reference")
        moved.rename(manifest)
        denied = incoming / "branch"
        denied.mkdir()
        scandir = os.scandir

        def deny_branch(path):
            if path == str(denied):
                raise PermissionError(str(denied))
            return scandir(path)

        with monkeypatch.context() as patch:
            patch.setattr(os, "scandir", deny_branch)
            refused(409, "conflict")
        for index in range(110):
            (denied / str(index)).touch()
        with native_observer(monkeypatch, reports) as scans:
            refused(413, "size_limit")
            assert scans["children"] == 513 and scans["closed"] == 3
        denied.rename(tmp_path / "removed")
        other = reports / "archive"
        other.mkdir()
        (other / manifest.name).write_bytes(b'{"ticket":99}')
        refused(409, "conflict")
        duplicate = request(runtime, nodes["register"], "ambiguous")
        rejection = api(server, "POST", "/api/command", duplicate, expected=409)
        assert rejection["error"]["code"] == "conflict" and traffic == [duplicate]
        assert counts(server) == before

        edit(runtime, root, [{"kind": "settings", "child": "find",
                             "settings": settings(incoming, basename=manifest.name)}])
        traffic.clear()
        narrowed = preview(server, nodes["find"])
        assert narrowed["value"] == expected and not traffic and counts(server) == before
        registration = request(runtime, nodes["register"], "register")
        receipt = submit(server, registration)
        file = registered_file(server, receipt, manifest, nodes["register"])
        execution = receipt["refs"]["execution"]
        consumed = inspect(server, execution)["body"]["inputs"]["path"]
        assert consumed["value"] == expected and consumed["sources"][:-1] == narrowed["sources"]
        path_capture = {"kind": "capture", "capture": consumed["sources"][-1]["ref"]}
        selection = {"kind": "json", "value": {"execution": execution, "port": "value"}}
        actions = edit(runtime, root, [
            add("saved", reader, {"request": selection}), add("capture", capture),
            binding(("saved", "value"), ("capture", "request")),
        ])["refs"]
        assert traffic == [registration]
        take = request(runtime, actions["capture"], "capture")
        retained = output(server, submit(server, take))["value"]
        assert traffic == [registration, take] and registrations(server, manifest) == [(file["object"], 1)]
        after = counts(server)
    manifest.rename(tmp_path / "moved.json")
    traffic.clear()
    with native_observer(monkeypatch, reports) as scans, serving(workspace) as reopened:
        assert inspect(reopened, execution)["body"]["inputs"]["path"] == consumed
        assert api(reopened, "POST", "/api/read", path_capture)["value"] == expected
        result = api(reopened, "POST", "/api/read", {"kind": "capture", "capture": retained})
        assert result["value"] == {"kind": "text", "value": '{"ticket":17}'}
        assert counts(reopened) == after and not traffic and not scans["scans"]


def test_literal_regular_basename_and_depth(tmp_path, monkeypatch):
    name = "input[1].txt"
    folder = tmp_path / name
    folder.mkdir()
    (folder / "input1.txt").touch()
    (folder / name.upper()).touch()
    with pytest.raises(ApiError) as missing:
        find_unique_file(str(tmp_path), name)
    assert missing.value.error["code"] == "missing_reference"
    selected = tmp_path / "nested" / name
    selected.parent.mkdir()
    selected.touch()
    with pytest.raises(ApiError) as depth:
        find_unique_file(str(tmp_path), name, max_depth=1)
    assert depth.value.error["code"] == "size_limit"
    assert find_unique_file(str(tmp_path), name, max_depth=2, max_entries=5) == str(selected)
    with native_observer(monkeypatch, tmp_path) as scans:
        for invalid in ("", ".", "..", "child/file", "file\x00", None):
            with pytest.raises(ApiError) as failure:
                find_unique_file(str(tmp_path), invalid)
            assert failure.value.error["code"] == "invalid_command"
        assert not scans["scans"]
