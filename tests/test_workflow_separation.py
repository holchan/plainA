from copy import deepcopy
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys

import pytest

from plaina import layout
from plaina.api import ApiError
from plaina.runtime import open_workspace
from test_layout_node import records, retained, tagged
from test_package import installed_package
from test_runtime import add, edit, page, put, saved, submit


def node(identity, x, y):
    return {"id": identity, "label": identity, "x": x, "y": y,
            "ports": [{"id": "out", "label": "Out", "direction": "out"},
                      {"id": "in", "label": "In", "direction": "in"}],
            "inputs": {"literal": identity}, "definitionId": "definition-" + identity}


def graph():
    return {"nodes": [node("a", 60, 70), node("b", 370, 160),
                      node("c", 280, 80), node("d", 380, 80)],
            "edges": [{"id": "wire", "source": {"node": "a", "port": "out"},
                       "target": {"node": "b", "port": "in"}, "metadata": {"keep": True}}],
            "metadata": {"authored": [1, {"keep": True}]}}


def dimensions():
    return {identity: [180, 90] for identity in "abcd"}


def test_separation_moves_only_selected_down_in_graph_order_and_detaches():
    supplied = graph()
    before = deepcopy(supplied)
    sizes = dimensions()
    result = layout.separate_graph(supplied, node_ids=["d", "c"], node_dimensions=sizes, gap=16)
    assert [(item["x"], item["y"]) for item in result["nodes"]] == [
        (60, 70), (370, 160), (280, 266), (380, 372)]
    assert [item["id"] for item in result["nodes"]] == ["a", "b", "c", "d"]
    assert result["edges"] == supplied["edges"]
    assert result["metadata"] == supplied["metadata"]
    assert result["nodes"][0]["inputs"] == supplied["nodes"][0]["inputs"]
    assert supplied == before
    result["nodes"][0]["ports"][0]["label"] = "changed"
    assert supplied["nodes"][0]["ports"][0]["label"] == "Out"


def test_unselected_overlaps_remain_fixed_and_edge_contact_is_clear():
    supplied = {"nodes": [node("a", 0, 0), node("b", 90, 0), node("c", 0, 0)], "edges": []}
    result = layout.separate_graph(supplied, node_ids=["c"],
                                   node_dimensions={key: [100, 50] for key in "abc"}, gap=0)
    assert [(item["x"], item["y"]) for item in result["nodes"]] == [(0, 0), (90, 0), (0, 50)]
    supplied["nodes"][1]["x"] = 100
    result = layout.separate_graph(supplied, node_ids=["c"],
                                   node_dimensions={key: [100, 50] for key in "abc"}, gap=0)
    assert [(item["x"], item["y"]) for item in result["nodes"]] == [(0, 0), (100, 0), (0, 50)]


@pytest.mark.parametrize("node_ids,sizes,gap,code", [
    (["c", "c"], dimensions(), 16, "invalid_node_ids"),
    (["missing"], dimensions(), 16, "unknown_selected_node"),
    (["c"], {"a": [180, 90]}, 16, "invalid_geometry"),
    (["c"], {**dimensions(), "c": [0, 90]}, 16, "invalid_geometry"),
    (["c"], dimensions(), float("inf"), "non_finite_number"),
    (["c"], dimensions(), -1, "invalid_geometry"),
    (["c"], dimensions(), False, "invalid_geometry"),
    (["c"], {**dimensions(), "c": (180, 90)}, 16, "unsupported_type"),
    (["c"], {**dimensions(), "c": [180, float("nan")]}, 16, "non_finite_number"),
    (["c"], dimensions(), 1e308, "geometry_range"),
])
def test_invalid_separation_is_atomic_and_correctable(node_ids, sizes, gap, code):
    supplied = graph()
    before = deepcopy(supplied)
    with pytest.raises(layout.LayoutError) as error:
        layout.separate_graph(supplied, node_ids=node_ids, node_dimensions=sizes, gap=gap)
    assert error.value.code == code
    assert supplied == before
    assert layout.separate_graph(supplied, node_ids=["c", "d"], node_dimensions=dimensions(), gap=16)["nodes"][2]["y"] == 266


def test_separation_leaf_rejects_extra_request_fields_and_uses_definition_entrypoint():
    code = {"source": {"workspace": "w", "object": "source"}}
    definition = layout.separation_definition(code)
    assert definition["implementation"]["code"]["entrypoint"] == "execute_separation"
    value = {"kind": "json", "value": {"graph": graph(), "node_ids": ["d", "c"],
              "node_dimensions": dimensions(), "gap": 16}}
    result = layout.execute_separation(None, {"request": {"value": value, "sources": []}})
    assert [item["y"] for item in result["value"]["value"]["nodes"]] == [70, 160, 266, 372]
    invalid = {"kind": "json", "value": {**value["value"], "extra": True}}
    with pytest.raises(ApiError) as error:
        layout.execute_separation(None, {"request": {"value": invalid, "sources": []}})
    assert error.value.error["code"] == "invalid_result"


def test_unobstructed_selected_card_keeps_its_authored_y():
    supplied = graph()
    result = layout.separate_graph(supplied, node_ids=["a"],
                                   node_dimensions=dimensions(), gap=16)
    assert [(item["x"], item["y"]) for item in result["nodes"]] == [
        (60, 70), (370, 160), (280, 80), (380, 80)]


def test_separation_requires_exact_graph_dimensions_and_codec_limits():
    oversized = {"nodes": [node(str(index), 0, 0) for index in range(1025)], "edges": []}
    with pytest.raises(layout.LayoutError, match="graph_count_limit"):
        layout.separate_graph(oversized, node_ids=[], node_dimensions={str(i): [1, 1] for i in range(1025)}, gap=0)
    cyclic = graph()
    cyclic["metadata"]["cycle"] = cyclic
    with pytest.raises(layout.LayoutError) as error:
        layout.separate_graph(cyclic, node_ids=[], node_dimensions=dimensions(), gap=0)
    assert error.value.code == "cyclic_value"


def test_unrepresentable_selected_rectangle_is_rejected_without_mutation():
    supplied = {"nodes": [node("only", 1e308, 0)], "edges": []}
    before = deepcopy(supplied)
    with pytest.raises(layout.LayoutError) as error:
        layout.separate_graph(supplied, node_ids=["only"],
                              node_dimensions={"only": [1e308, 10]}, gap=0)
    assert error.value.code == "geometry_range"
    assert supplied == before
    supplied["nodes"][0]["x"] = 0
    corrected = layout.separate_graph(supplied, node_ids=["only"],
                                      node_dimensions={"only": [180, 90]}, gap=0)
    assert (corrected["nodes"][0]["x"], corrected["nodes"][0]["y"]) == (0, 0)


@pytest.mark.parametrize("metadata,code", [
    ("x" * 1048576, "byte_limit"),
    ([None] * 100001, "value_limit"),
    (float("inf"), "non_finite_number"),
    ("\ud800", "invalid_unicode"),
], ids=["byte-budget", "value-budget", "nonfinite-metadata", "invalid-unicode"])
def test_separation_validates_complete_metadata_before_placement(metadata, code):
    supplied = graph()
    supplied["metadata"] = metadata
    with pytest.raises(layout.LayoutError) as error:
        layout.separate_graph(supplied, node_ids=["d", "c"], node_dimensions=dimensions(), gap=16)
    assert error.value.code == code
    assert [item["y"] for item in supplied["nodes"]] == [70, 160, 80, 80]


def test_separation_handles_the_node_limit_in_one_column():
    supplied = {"nodes": [node(str(index), 0, 0) for index in range(1024)], "edges": []}
    result = layout.separate_graph(supplied, node_ids=[item["id"] for item in reversed(supplied["nodes"])],
                                   node_dimensions={str(index): [1, 1] for index in range(1024)}, gap=0)
    assert [item["y"] for item in result["nodes"]] == list(range(1024))
    assert [item["x"] for item in result["nodes"]] == [0] * 1024


def test_separate_and_reopen_in_chrome(installed_package):
    root = Path(__file__).resolve().parents[1]
    installed_python, scratch, _, _ = installed_package
    installed = subprocess.run(
        [str(installed_python), "-I", "-c",
         "import plaina; from pathlib import Path; print(Path(plaina.__file__).resolve().parent.parent)"],
        cwd=scratch, capture_output=True, text=True, encoding="utf-8", timeout=30,
        creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
    )
    assert installed.returncode == 0, installed.stdout + installed.stderr
    package_target = installed.stdout.strip()
    browser_test = root / "tests" / "browser" / "test_workflow_separation.mjs"
    browser = os.environ.get("PLAINA_BROWSER") or shutil.which("chrome") or shutil.which("google-chrome")
    if not browser and os.name == "nt":
        candidate = Path(r"C:\Program Files\Google\Chrome\Application\chrome.exe")
        if candidate.is_file():
            browser = str(candidate)
    if not browser:
        raise RuntimeError("Chrome prerequisite is missing; set PLAINA_BROWSER to its executable")
    environment = {
        **os.environ,
        "PLAINA_PYTHON": sys.executable,
        "PLAINA_INSTALLED_TARGET": package_target,
        "PLAINA_TESTS_TARGET": str(root / "tests"),
        "PLAINA_TEST_TMPDIR": str(scratch.resolve()),
        "PLAINA_BROWSER": browser,
    }
    result = subprocess.run(
        ["node", "--test", "--test-reporter=tap", str(browser_test)], cwd=root,
        env=environment, capture_output=True, text=True, encoding="utf-8", timeout=180,
        creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
    )
    output = result.stdout + result.stderr
    assert result.returncode == 0, output
    counts = {name: int(value) for name, value in re.findall(
        r"^# (tests|pass|fail|cancelled|skipped) (\d+)$", result.stdout, re.MULTILINE,
    )}
    assert "ok 1 - separate and reopen in Chrome" in result.stdout, output
    assert counts.get("tests", 0) >= 1, output
    assert counts.get("pass", 0) >= 1, output
    assert counts.get("fail") == counts.get("cancelled") == counts.get("skipped") == 0, output



def test_retained_leaf_evaluates_without_adopting_or_recording(tmp_path):
    supplied = graph()
    workspace = tmp_path / "workspace"
    with open_workspace(workspace) as runtime:
        root = page(runtime)
        code = retained(runtime, root, layout)
        declared = put(runtime, layout.separation_definition(code))
        request = {"kind": "json", "value": {"graph": supplied,
            "node_ids": ["d", "c"], "node_dimensions": dimensions(), "gap": 16}}
        reference = edit(runtime, root, [add("separation", declared, {"request": request})])["refs"]["separation"]
        topology = runtime.inspect(root)["body"]
        first = runtime.evaluate({"node": reference, "port": "value"})
        second = runtime.evaluate({"node": reference, "port": "value"})
        assert [node["y"] for node in first["value"]["value"]["nodes"]] == [70, 160, 266, 372]
        assert second == first
        assert runtime.inspect(root)["body"] == topology
        assert records(runtime) == {}
        receipt = submit(runtime, reference, "separation-capture")
        execution = receipt["refs"]["execution"]
        evidence = runtime.inspect(execution)["body"]
        assert evidence["status"] == "succeeded"
        assert evidence["dispatch"] == "not_dispatched"
        assert evidence["definition"] == declared
        assert evidence["outputs"]["value"] == first
        assert saved(runtime, receipt)["value"] == first["value"]
    with open_workspace(workspace) as runtime:
        assert runtime.evaluate({"node": reference, "port": "value"}) == first
        assert runtime.read({"kind": "execution_output", "execution": execution, "port": "value"})["value"] == first["value"]
        assert runtime.inspect(execution)["body"]["definition"] == declared
        assert records(runtime)
