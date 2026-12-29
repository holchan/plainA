"""Reopen saved report identities through an installed reader, host and tab strip."""

from contextlib import closing
from hashlib import sha256
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys

import pytest

from plaina import view_state
from plaina.api import ApiError
from plaina.runtime import Context, open_workspace
from test_external_workflow import calls, create, setup, workflow
from test_host import serving
from test_runtime import add, command, edit, put
from test_view_state_node import ROOT, retained, rows, run_process, tagged
from test_view_state_save_node import child_environment


def test_require_saved_pin_and_bound_the_complete_projection(tmp_path):
    with open_workspace(tmp_path / "workspace") as runtime:
        context = Context(runtime, {}, None, {})
        store = view_state.ViewStateStore(tmp_path / "view.json")
        selector = {"path": str(store.path), "workspace": runtime.workspace.id}

        def resolve(request):
            return view_state.execute_workflow_tabs(context, {
                "request": {"value": tagged(request), "sources": []}})

        for extra in ({}, {"expected_revision": None}, {"expected_revision": "X" * 32},
                      {"expected_revision": "a" * 32, "title": "fallback"}):
            with pytest.raises(ApiError) as failure:
                resolve({**selector, **extra})
            assert failure.value.error["code"] == "invalid_selection"
        with pytest.raises(ApiError) as failure:
            resolve({**selector, "expected_revision": "a" * 32})
        assert failure.value.error["code"] == "conflict"
        assert not store.path.exists()
        empty = store.save(store.load().state, expected_revision=None)
        assert resolve({**selector, "expected_revision": empty.revision}) == {
            "tabs": tagged({"tabs": [], "activeId": None}),
            "revision": tagged(empty.revision), "observed": tagged([])}
        root = command(runtime, "composition.create", {"name": "x" * 65_300})["refs"]["composition"]
        state = {**empty.state, "tabs": [root["object"]], "active_tab": root["object"]}
        saved = store.save(state, expected_revision=empty.revision)
        with pytest.raises(ApiError) as failure:
            resolve({**selector, "expected_revision": saved.revision})
        assert failure.value.error["code"] == "size_limit"
        assert store.load() == saved


def rename(runtime, ref, name):
    command(runtime, "object.rename", {"target": ref, "name": name,
        "expected_revision": runtime.inspect(ref)["body"]["metadata_revision"]})


def prepare(runtime, manifest, directory, scratch):
    child = create(runtime, manifest, directory)
    second = runtime.inspect(child)["body"]["owner"]
    rename(runtime, second, "Report original")
    first = command(runtime, "composition.create", {"name": "Report summary"})["refs"]["composition"]
    edit(runtime, first, [add("workflow", runtime.inspect(child)["body"]["definition"])])
    assert [item["ref"] for item in runtime.workspace.list_compositions()["compositions"]] == [second, first]
    roots = [first, second]
    ids = [ref["object"] for ref in roots]
    store = view_state.ViewStateStore(scratch / "saved.json")
    old = store.save(store.load().state, expected_revision=None)
    state = {**old.state, "tabs": ids, "active_tab": ids[1]}
    saved = store.save(state, expected_revision=old.revision)
    request = {"path": str(store.path), "workspace": first["workspace"], "expected_revision": saved.revision}
    selectors = {"saved": request, "stale": {**request, "expected_revision": old.revision},
                 "foreign": {**request, "workspace": "another-workspace"}}
    for key, changes in [("inactive", {"active_tab": None}),
                         ("missing", {"tabs": [ids[0], "Report revised"], "active_tab": ids[0]}),
                         ("nested", {"tabs": [ids[0], child["object"]], "active_tab": ids[0]})]:
        other = view_state.ViewStateStore(scratch / f"{key}.json")
        snapshot = other.save({**state, **changes}, expected_revision=None)
        selectors[key] = {**request, "path": str(other.path), "expected_revision": snapshot.revision}

    review = command(runtime, "composition.create", {"name": "Review"})["refs"]["composition"]
    declaration = view_state.workflow_tabs_definition(retained(runtime, review, view_state))
    assert declaration["execution"] == {"behavior": "read", "effects": ["local_read"]}
    definition = put(runtime, declaration)
    edit(runtime, review, [add(key, definition, {"request": tagged(selector)})
                           for key, selector in selectors.items()])
    readers = runtime.inspect(review)["body"]["children"]
    rename(runtime, second, "Report revised")
    return roots, readers, saved.revision


def browser(case, scratch):
    result = subprocess.run(["node", "--test", "--test-reporter=tap",
        "--test-name-pattern=^reopen saved workflow tabs$", ROOT / "tests/browser/test_tabs.mjs"],
        cwd=scratch, env={**os.environ, "PLAINA_WORKFLOW_TABS": json.dumps(case),
                          "PLAINA_COMPONENT_ASSETS": str(scratch / "target/plaina/web")},
        capture_output=True, text=True, encoding="utf-8", timeout=60,
        creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
    print(result.stdout, result.stderr)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "ok 1 - reopen saved workflow tabs" in result.stdout
    assert "# pass 1\n" in result.stdout and "# skipped 0\n" in result.stdout


def installed_scenario(scratch, artifact):
    package = scratch / "target/plaina"
    assert Path(view_state.__file__).resolve().parent == package
    for asset in ("tabs.js", "tabs.css"):
        assert (package / "web" / asset).read_bytes() == (ROOT / "src/plaina/web" / asset).read_bytes()
    manifest, workspace, directory = setup(scratch)
    with open_workspace(workspace, capabilities=workflow.provider_bindings(directory)) as runtime:
        assert runtime.describe()["artifact_sha256"] == artifact
        roots, readers, revision = prepare(runtime, manifest, directory, scratch)
        original = rows(runtime)
    views = {path: path.read_bytes() for path in scratch.glob("*.json")}
    failures = {"stale": [409, "conflict"], "foreign": [400, "invalid_selection"],
                "missing": [404, "missing_reference"], "nested": [400, "invalid_selection"],
                "inactive": [400, "invalid_state"]}
    for stage, title in [("renamed", "Report summary"), ("identical", "Report revised")]:
        if stage == "identical":
            with open_workspace(workspace) as runtime:
                rename(runtime, roots[0], title)
                original = rows(runtime)
        with serving(workspace) as server:
            runtime = server.runtime
            expected = []
            for ref, name in zip(roots, [title, "Report revised"], strict=True):
                target = runtime.inspect(ref)
                expected.append({"ref": ref, "title": name, "revision": target["revision"],
                                 "child": target["body"]["children"]["workflow"]})
            assert expected[0]["child"] != expected[1]["child"]
            browser({"origin": server.url, "roots": expected, "readers": readers,
                     "failures": failures, "revision": revision,
                     "screenshot": str(scratch / f"{stage}.png")}, scratch)
            assert rows(runtime) == original
            with closing(sqlite3.connect(runtime.workspace.database)) as database:
                assert database.execute("SELECT count(*) FROM objects WHERE kind='execution'").fetchone() == (0,)
        assert {path: path.read_bytes() for path in scratch.glob("*.json")} == views
        assert calls(directory) == []


def test_reopen_renamed_workflow_tabs(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    for name in ("pyproject.toml", "README.md", "LICENSE", "MANIFEST.in"):
        shutil.copy2(ROOT / name, project)
    shutil.copytree(ROOT / "src", project / "src", ignore=shutil.ignore_patterns("__pycache__", "*.egg-info"))
    run_process(["-m", "pip", "wheel", "--no-index", "--no-deps", "--no-build-isolation",
                 "--wheel-dir", str(tmp_path), str(project)], tmp_path)
    wheel, = tmp_path.glob("*.whl")
    run_process(["-m", "pip", "install", "--no-index", "--no-deps", "--no-compile",
                 "--target", str(tmp_path / "target"), str(wheel)], tmp_path)
    environment = child_environment(str(tmp_path / "target"))
    if "PLAINA_BROWSER" in os.environ:
        environment["PLAINA_BROWSER"] = os.environ["PLAINA_BROWSER"]
    print(run_process([str(Path(__file__).resolve()), str(tmp_path), sha256(wheel.read_bytes()).hexdigest()],
                      tmp_path, environment))


if __name__ == "__main__":
    installed_scenario(Path(sys.argv[1]), sys.argv[2])
