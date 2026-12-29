"""Compare regular paths, then register and capture only the selected report."""

import hashlib
import json
import os

import pytest

from plaina.api import ApiError
from plaina.capture_nodes import capture_definition
from plaina.directories import (directory_tree_definition, execute_file_candidates,
                                file_candidates_definition, find_file_candidates, unique_file_definition)
from plaina.node_library import node_definition
from plaina.saved_outputs import saved_output_definition
from plaina.sources import reference_definition
from plaina.value_adapters import adapter_definition
from test_capture_nodes import installed_code, request, source
from test_directories import json_value, native_observer
from test_file_reference_action import output, registered_file, registrations, submit, traffic
from test_host import api, inspect, serving
from test_runtime import add, binding, edit, page, put
from test_workflow_manifest_location import counts, preview, settings


def report_graph(runtime, reports):
    root = page(runtime)
    directories = installed_code(runtime, root, "plaina.directories")
    candidates = file_candidates_definition(directories)
    assert candidates["execution"] == {"behavior": "read", "effects": ["local_read"]}
    select = node_definition(installed_code(runtime, root, "plaina.node_library"), "select")
    text = adapter_definition(installed_code(runtime, root, "plaina.value_adapters"), "json_to_text")
    register = reference_definition(installed_code(runtime, root, "plaina.sources"))
    lookup = settings(reports, basename="manifest.json")
    nodes = edit(runtime, root, [
        add("tree", put(runtime, directory_tree_definition(directories)), settings(reports)),
        add("unique", put(runtime, unique_file_definition(directories)), lookup),
        add("paths", put(runtime, candidates), lookup),
        add("choose", put(runtime, select), {"path": json_value([1])}),
        add("text", put(runtime, text)), add("register", put(runtime, register)),
        binding(("paths", "value"), ("choose", "input")),
        binding(("choose", "value"), ("text", "input")),
        binding(("text", "value"), ("register", "path")),
    ])["refs"]
    return root, nodes


def capture_node(runtime, root, registration):
    reader = saved_output_definition(installed_code(runtime, root, "plaina.saved_outputs"), "json")
    capture = capture_definition(installed_code(runtime, root, "plaina.capture_nodes"), "capture")
    selection = json_value({"execution": registration["refs"]["execution"], "port": "value"})
    return edit(runtime, root, [
        add("saved", put(runtime, reader), {"request": selection}),
        add("capture", put(runtime, capture)), binding(("saved", "value"), ("capture", "request")),
    ])["refs"]["capture"]


def test_choose_between_two_manifest_paths(tmp_path, monkeypatch, traffic):
    workspace = tmp_path / "workspace"
    reports = tmp_path / "reports"
    incoming = reports / "incoming" / "manifest.json"
    archive = reports / "archive" / "manifest.json"
    incoming.parent.mkdir(parents=True)
    archive.parent.mkdir()
    incoming.write_bytes(b"incoming-17")
    archive.write_bytes(b"archive-99")
    for index in range(400):
        (reports / (f"{index:03}-" + "unrelated" * 7 + ".bin")).touch()
    ordered = json_value([str(archive), str(incoming)])
    chosen = {"kind": "text", "value": str(incoming)}
    with serving(workspace) as server:
        runtime = server.runtime
        root, nodes = report_graph(runtime, reports)
        before = counts(server)
        with native_observer(monkeypatch, reports) as scans:
            overflow = preview(server, nodes["tree"], 413)["error"]
            assert overflow["code"] == "size_limit" and "codec" in overflow["message"]
            assert scans["children"] == 404
            assert preview(server, nodes["unique"], 409)["error"]["code"] == "conflict"
        with native_observer(monkeypatch, reports) as scans:
            assert preview(server, nodes["paths"])["value"] == ordered
            assert scans["children"] == 404 and scans["closed"] == 3
            assert preview(server, nodes["choose"])["value"] == json_value(str(incoming))
            assert preview(server, nodes["text"])["value"] == chosen
            assert not traffic and counts(server) == before
            retain = request(runtime, nodes["paths"], "retain-paths")
            listing = submit(server, retain)
            assert output(server, listing) == ordered and traffic == [retain]
            assert not registrations(server, archive) and not registrations(server, incoming)
            register = request(runtime, nodes["register"], "register-incoming")
            registration = submit(server, register)
            file = registered_file(server, registration, incoming, nodes["register"])
            inputs = inspect(server, registration["refs"]["execution"])["body"]["inputs"]
            assert inputs["path"]["value"] == chosen
        capture = capture_node(runtime, root, registration)
        take = request(runtime, capture, "capture-incoming")
        retained = output(server, submit(server, take))["value"]
        assert traffic == [retain, register, take]
        assert registrations(server, incoming) == [(file["object"], 1)]
        assert not registrations(server, archive)
        after = counts(server)

    incoming.rename(tmp_path / "moved.json")
    traffic.clear()
    with native_observer(monkeypatch, reports) as scans, serving(workspace) as reopened:
        assert output(reopened, listing) == ordered
        digest = hashlib.sha256(b"incoming-17").hexdigest()
        assert inspect(reopened, retained)["body"]["file"] == file
        result = api(reopened, "POST", "/api/read", {"kind": "capture", "capture": retained})
        assert result == {"value": {"kind": "text", "value": "incoming-17"},
                          "sources": [source("capture", retained, digest, None)]}
        assert not scans["scans"] and not traffic
        assert preview(reopened, nodes["paths"])["value"] == json_value([str(archive)])
        assert preview(reopened, nodes["text"], 400)["error"]["code"] == "invalid_index"
        assert not traffic and counts(reopened) == after
        stale = request(reopened.runtime, nodes["register"], "stale-index")
        refused = api(reopened, "POST", "/api/command", stale, expected=400)
        assert refused["error"]["code"] == "invalid_index" and traffic == [stale]
        assert not registrations(reopened, archive) and counts(reopened) == after


def test_too_many_matches_is_not_a_shortlist(tmp_path, monkeypatch, traffic):
    reports = tmp_path / "reports"
    reports.mkdir()
    expected = []
    for index in range(65):
        manifest = reports / f"{index:02}" / "manifest.json"
        manifest.parent.mkdir()
        manifest.touch()
        expected.append(str(manifest))
    with serving(tmp_path / "workspace") as server, native_observer(monkeypatch, reports) as scans:
        runtime = server.runtime
        root = page(runtime)
        definition = file_candidates_definition(installed_code(runtime, root, "plaina.directories"))
        lookup = settings(reports, basename=manifest.name)
        node = edit(runtime, root, [add("paths", put(runtime, definition), lookup)])["refs"]["paths"]
        before = counts(server)
        refused = preview(server, node, 413)
        assert set(refused) == {"error"} and refused["error"]["code"] == "size_limit"
        assert str(reports) not in str(refused) and scans["closed"] == 66
        manifest.rename(tmp_path / "outside.json")
        assert preview(server, node)["value"] == json_value(expected[:-1])
        assert counts(server) == before and not traffic


def test_literal_components_and_scan_bounds(tmp_path, monkeypatch):
    name = "input[1].txt"
    (tmp_path / name).mkdir()
    (tmp_path / "input1.txt").touch()
    (tmp_path / name / name.upper()).touch()
    root = str(tmp_path)
    assert find_file_candidates(root, name) == []
    for folder in ("a!", "a"):
        (tmp_path / folder).mkdir()
        (tmp_path / folder / name).touch()
    assert find_file_candidates(root, name, max_entries=7, max_depth=2) == [
        str(tmp_path / "a" / name), str(tmp_path / "a!" / name)]
    for bounds in ({"max_entries": 6}, {"max_depth": 1}):
        with pytest.raises(ApiError) as failure:
            find_file_candidates(root, "absent", **bounds)
        assert failure.value.error["code"] == "size_limit"
    with native_observer(monkeypatch, tmp_path) as scans:
        for options in ({}, {"basename": "a/file"}, {"basename": name, "limit": 2}):
            with pytest.raises(ApiError) as failure:
                execute_file_candidates(None, {"request": {"value": settings(tmp_path, **options)["request"]}})
            assert failure.value.error["code"] == "invalid_command"
        assert not scans["scans"]


def test_later_denied_branch_refuses_earlier_match(tmp_path, monkeypatch):
    match = tmp_path / "report.txt"
    match.touch()
    branch = tmp_path / "branch"
    branch.mkdir()
    scandir = os.scandir

    def deny_branch(path):
        if path == str(branch):
            raise PermissionError(str(branch))
        return scandir(path)

    with monkeypatch.context() as patch:
        patch.setattr(os, "scandir", deny_branch)
        with pytest.raises(ApiError) as failure:
            find_file_candidates(str(tmp_path), match.name)
        assert failure.value.error["code"] == "conflict" and str(branch) not in str(failure.value.error)
    assert find_file_candidates(str(tmp_path), match.name) == [str(match)]


def test_tagged_bytes_limit_even_at_64_matches(tmp_path):
    root = tmp_path
    for index in range(5):
        root = root / ("\u6771" * 70)
    root.mkdir(parents=True)
    paths = []
    for index in range(64):
        match = root / f"{index:02}" / "report.txt"
        match.parent.mkdir()
        match.touch()
        paths.append(str(match))
    assert len(json.dumps(json_value(paths), ensure_ascii=False, separators=(",", ":")).encode()) > 65536
    with pytest.raises(ApiError) as failure:
        find_file_candidates(str(root), match.name)
    assert failure.value.error["code"] == "size_limit"
