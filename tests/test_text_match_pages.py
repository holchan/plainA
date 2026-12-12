"""Bounded literal pages through installed bytes and real retained executions."""

from copy import deepcopy
import hashlib
import importlib
import json
from pathlib import Path
import tracemalloc

import pytest

from plaina.api import ApiError
from plaina.definitions import text_definition
from plaina.node_library import node_definition
from plaina.runtime import open_workspace
from plaina.text_matches import execute_page, find_match_page, find_matches, match_page_definition
from test_runtime import JSON, add, binding, edit, page, port, put, saved
from test_text_matches import (
    MODULES, ROOT, assert_error, assert_only_refusal_recorded, compact,
    execution_rows, expected_text_observation, request, retain_module, rows, set_text, tagged,
)


@pytest.fixture(autouse=True)
def installed_candidate():
    for name in MODULES:
        installed = Path(importlib.import_module("plaina." + name).__file__).resolve()
        assert not installed.is_relative_to(ROOT / "src"), "Use an isolated installed wheel on PYTHONPATH"
        assert installed.read_bytes() == (ROOT / "src/plaina" / (name + ".py")).read_bytes()


@pytest.mark.parametrize("value,needle,offset,limit,expected", [
    ("aaaaa", "aa", 0, 1, {"matches": [{"start": 0, "end": 2}], "offset": 0, "next_offset": 1}),
    ("aaaaa", "aa", 1, 1, {"matches": [{"start": 2, "end": 4}], "offset": 1, "next_offset": None}),
    ("aaaaa", "aa", 2, 1, {"matches": [], "offset": 2, "next_offset": None}),
    ("A\U0001f9ed\r\n\x00.*\U0001f9ed\r\n\x00.*", "\U0001f9ed", 1, 1,
     {"matches": [{"start": 7, "end": 8}], "offset": 1, "next_offset": None}),
    ("A\U0001f9ed\r\n\x00.*\U0001f9ed\r\n\x00.*", "\r\n", 0, 1,
     {"matches": [{"start": 2, "end": 4}], "offset": 0, "next_offset": 1}),
    ("A\U0001f9ed\r\n\x00.*\U0001f9ed\r\n\x00.*", "\x00", 1, 64,
     {"matches": [{"start": 10, "end": 11}], "offset": 1, "next_offset": None}),
    (".* [a] .*", ".*", 0, 64, {"matches": [{"start": 0, "end": 2}, {"start": 7, "end": 9}],
                                           "offset": 0, "next_offset": None}),
    ("ababa", "aba", 0, 1, {"matches": [{"start": 0, "end": 3}], "offset": 0, "next_offset": None}),
    ("BETA e\u0301", "\u00e9", 0, 64, {"matches": [], "offset": 0, "next_offset": None}),
    ("", "x", 65536, 1024, {"matches": [], "offset": 65536, "next_offset": None}),
])
def test_literal_page_oracles(value, needle, offset, limit, expected):
    assert find_match_page(value, needle, offset=offset, limit=limit) == expected


def test_frequent_matches_traverse_beyond_complete_result_limit():
    with pytest.raises(ApiError) as caught:
        find_matches("x" * 1025, "x", max_matches=1024)
    assert caught.value.error["code"] == "size_limit"
    first = find_match_page("x" * 1025, "x", limit=1024)
    # Adjacent single-character matches provide an independent positional oracle.
    assert first == {"matches": [{"start": i, "end": i + 1} for i in range(1024)],
                     "offset": 0, "next_offset": 1024}
    assert find_match_page("x" * 1025, "x", offset=first["next_offset"], limit=1024) == {
        "matches": [{"start": 1024, "end": 1025}], "offset": 1024, "next_offset": None}
    assert find_match_page("x" * 1025, "x", offset=1025) == {
        "matches": [], "offset": 1025, "next_offset": None}
    assert len(find_match_page("x" * 65, "x")["matches"]) == 64


class StringSubclass(str):
    pass


class IntSubclass(int):
    pass


def test_strict_operands_and_selectors_validated_without_matches():
    for field in ("value", "needle"):
        for bad, code in ((None, "invalid_command"), (b"private", "invalid_command"),
                          (StringSubclass("private"), "invalid_command"),
                          ("\ud800", "invalid_utf8"), ("\udfff", "invalid_utf8"),
                          ("p" * 65537, "size_limit"), ("\U0001f9ed" * 16385, "size_limit")):
            args = {"value": "", "needle": "absent", field: bad}
            assert_error(code, find_match_page, **args)
    assert_error("invalid_command", find_match_page, "", "")
    for field, invalid in (
        ("offset", (True, False, None, -1, 65537, 0.0, "0", [], {}, IntSubclass(0))),
        ("limit", (True, False, None, 0, -1, 1025, 1.0, "1", [], {}, IntSubclass(1))),
    ):
        for bad in invalid:
            assert_error("invalid_command", find_match_page, "", "absent", **{field: bad})


@pytest.mark.parametrize("field,character", [("input", "a"), ("input", "\x00"),
                                              ("needle", "\U0001f9ed")])
def test_exact_combined_request_budget_and_one_over(field, character):
    data = {"input": "", "needle": "x", "offset": 65536, "limit": 1024}
    overhead = len(compact(data)) - len(compact(data[field])) + 2
    count, padding = divmod(65536 - overhead, len(compact(character)) - 2)
    data[field] = character * count + "z" * padding
    assert len(compact(data)) == 65536
    assert find_match_page(data["input"], data["needle"], offset=65536, limit=1024) == {
        "matches": [], "offset": 65536, "next_offset": None}
    data[field] += "z"
    assert len(compact(data)) == 65537
    assert_error("size_limit", find_match_page, data["input"], data["needle"], offset=65536, limit=1024)


def test_small_page_does_not_collect_the_remaining_matches():
    tracemalloc.start()
    try:
        result = find_match_page("x" * 65000, "x", limit=1)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert result == {"matches": [{"start": 0, "end": 1}], "offset": 0, "next_offset": 1}
    assert peak < 2_000_000  # Collecting 65000 match records requires many megabytes.


def observations():
    return {key: {"value": tagged(value, kind), "sources": []}
            for key, value, kind in (("input", "aaaaa", "text"), ("needle", "aa", "text"),
                                     ("offset", 0, "json"), ("limit", 1, "json"))}


def test_detached_results_and_declarations_and_direct_envelope_validation():
    inputs = observations()
    before = deepcopy(inputs)
    result = execute_page(None, inputs)
    assert result == {"value": tagged({"matches": [{"start": 0, "end": 2}],
                                      "offset": 0, "next_offset": 1}, "json")}
    result["value"]["value"]["matches"][0]["start"] = -1
    assert execute_page(None, inputs)["value"]["value"]["matches"] == [{"start": 0, "end": 2}]
    for bad in (None, {}, {**inputs, "extra": inputs["input"]},
                {**inputs, "offset": {"value": tagged(0)}},
                {**inputs, "limit": {"value": {"kind": "json", "value": 1, "extra": 2}}},
                {**inputs, "needle": {"value": tagged("aa", StringSubclass("text"))}}):
        assert_error("invalid_command", execute_page, None, bad)
    assert inputs == before
    code = {"source": {"workspace": "example", "object": "capture"}, "sha256": "a" * 64,
            "artifact_sha256": "b" * 64, "entrypoint": "unused"}
    code_before = deepcopy(code)
    body = match_page_definition(code)
    assert body == {"ports": [port("input", "in"), port("needle", "in"),
        port("offset", "in", schema=JSON), port("limit", "in", schema=JSON),
        port("run", "in", action=True), port("value", schema=JSON)],
        "defaults": {}, "state": {"schema": {"type": "object", "additionalProperties": False}, "initial": {}},
        "execution": {"behavior": "pure", "effects": []},
        "implementation": {"kind": "python", "code": {**code, "entrypoint": "execute_page"}}}
    original = deepcopy(body)
    body["implementation"]["code"]["source"].clear()
    body["ports"][0]["type"].clear()
    assert code == code_before and match_page_definition(code) == original


def graph(runtime, *, value="A\U0001f9ed beta\r\nbeta", needle="beta", offset=1, limit=1):
    root = page(runtime)
    codes = {name: retain_module(runtime, root, name) for name in ("text", "text_matches", "node_library")}
    definitions = {"text": put(runtime, text_definition(codes["text"])),
        "page": put(runtime, match_page_definition(codes["text_matches"])),
        "select": put(runtime, node_definition(codes["node_library"], "select")),
        "encode": put(runtime, node_definition(codes["node_library"], "encode_json"))}
    refs = edit(runtime, root, [add("source", definitions["text"], initial={"text": value}),
        add("needle", definitions["text"], initial={"text": needle}),
        add("page", definitions["page"], {"offset": tagged(offset, "json"), "limit": tagged(limit, "json")}),
        add("select", definitions["select"], {"path": tagged(["matches", 0, "start"], "json")}),
        add("encode", definitions["encode"])])["refs"]
    assert execution_rows(runtime) == []
    edit(runtime, root, [binding(("source", "value"), ("page", "input")),
        binding(("needle", "value"), ("page", "needle")),
        binding(("page", "value"), ("select", "input")),
        binding(("select", "value"), ("encode", "input"))])
    assert execution_rows(runtime) == []
    return root, refs, definitions, codes


def test_installed_graph_retains_pages_observations_code_topology_and_replay(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    with open_workspace(workspace) as runtime:
        root, refs, definitions, codes = graph(runtime)
        artifact = runtime.describe()["artifact_sha256"]
        assert len(artifact) == 64
        assert codes["text_matches"]["artifact_sha256"] == artifact
        original_page = {"matches": [{"start": 9, "end": 13}], "offset": 1, "next_offset": None}
        before = rows(runtime)
        assert runtime.evaluate({"node": refs["page"], "port": "value"})["value"] == tagged(original_page, "json")
        assert runtime.evaluate({"node": refs["select"], "port": "value"})["value"] == tagged(9, "json")
        assert runtime.evaluate({"node": refs["encode"], "port": "value"})["value"] == tagged("9")
        assert rows(runtime) == before and execution_rows(runtime) == []
        original_request = request(runtime, refs["page"], "original-page")
        original = runtime.invoke(original_request)
        assert original["error"] is None and original["disposition"] == "accepted"
        observation = saved(runtime, original)
        assert observation["value"] == tagged(original_page, "json")
        evidence = runtime.inspect(original["refs"]["execution"])["body"]
        assert evidence["status"] == "succeeded" and evidence["outputs"] == {"value": observation}
        assert evidence["inputs"] == {
            "input": expected_text_observation(runtime, evidence["inputs"]["input"], refs["source"],
                                               definitions["text"], "A\U0001f9ed beta\r\nbeta"),
            "needle": expected_text_observation(runtime, evidence["inputs"]["needle"], refs["needle"],
                                                definitions["text"], "beta"),
            "offset": {"value": tagged(1, "json"), "sources": []},
            "limit": {"value": tagged(1, "json"), "sources": []}}
        closure = runtime.inspect(evidence["closure"])["body"]
        assert closure["nodes"][refs["page"]["object"]]["definition"]["implementation"]["code"] == {
            **codes["text_matches"], "entrypoint": "execute_page"}
        assert len(execution_rows(runtime)) == 1
        revision = set_text(runtime, refs["source"], "beta beta beta")
        assert len(execution_rows(runtime)) == 1
        fresh_request = request(runtime, refs["page"], "fresh-page")
        fresh = runtime.invoke(fresh_request)
        assert saved(runtime, fresh)["value"] == tagged({"matches": [{"start": 5, "end": 9}],
                                                         "offset": 1, "next_offset": 2}, "json")
        fresh_evidence = runtime.inspect(fresh["refs"]["execution"])["body"]
        assert fresh_evidence["inputs"]["input"] == expected_text_observation(runtime,
            fresh_evidence["inputs"]["input"], refs["source"], definitions["text"], "beta beta beta", revision)
        # Change live topology too; the original closure must remain exact.
        edit(runtime, root, [{"kind": "settings", "child": "page", "settings": {
            "offset": tagged(0, "json"), "limit": tagged(2, "json")}}])
        assert saved(runtime, original) == observation
        assert runtime.inspect(original["refs"]["execution"])["body"] == evidence
        before_reopen = rows(runtime)
    with open_workspace(workspace) as runtime:
        assert rows(runtime) == before_reopen

        def unexpected(*args, **kwargs):
            pytest.fail("Saved read or exact replay evaluated a leaf or accessed source")

        with monkeypatch.context() as guard:
            guard.setattr(runtime, "_leaf", unexpected)
            guard.setattr(runtime, "evaluate", unexpected)
            guard.setattr(runtime.sources, "read", unexpected)
            guard.setattr(runtime.sources, "retain", unexpected)
            assert saved(runtime, original) == observation
            assert runtime.invoke(original_request) == original
            assert runtime.invoke(fresh_request) == fresh
        assert runtime.inspect(original["refs"]["execution"])["body"] == evidence
        assert runtime.inspect(fresh["refs"]["execution"])["body"] == fresh_evidence
        assert runtime.inspect(evidence["closure"])["body"] == closure
        for name, code in codes.items():
            captured = runtime.read({"kind": "capture", "capture": code["source"]})["value"]["value"].encode()
            assert captured == (ROOT / "src/plaina" / (name + ".py")).read_bytes()
            assert hashlib.sha256(captured).hexdigest() == code["sha256"]
        assert rows(runtime) == before_reopen and len(execution_rows(runtime)) == 2


def test_missing_and_wrong_tags_refused_before_admission(tmp_path, monkeypatch):
    with open_workspace(tmp_path / "workspace") as runtime:
        root = page(runtime)
        node = edit(runtime, root, [add("page", put(runtime, match_page_definition(
            retain_module(runtime, root, "text_matches"))))])["refs"]["page"]
        valid = {key: value["value"] for key, value in observations().items()}
        cases = [({}, "missing_port")]
        for key in valid:
            cases.append(({k: v for k, v in valid.items() if k != key}, "missing_port"))
            bad = deepcopy(valid)
            bad[key]["kind"] = "json" if key in ("input", "needle") else "text"
            bad[key]["value"] = "private"
            cases.append((bad, "invalid_command"))

        def unexpected(*args, **kwargs):
            pytest.fail("Pre-admission rejection loaded a leaf")

        monkeypatch.setattr(runtime, "_leaf", unexpected)
        for index, (inputs, code) in enumerate(cases):
            before = rows(runtime)
            submitted = request(runtime, node, "refused-" + str(index), inputs)
            receipt = runtime.invoke(submitted)
            assert receipt["disposition"] == "rejected" and receipt["refs"] == {}
            assert receipt["error"]["code"] == code and "private" not in json.dumps(receipt)
            assert_only_refusal_recorded(runtime, before, submitted, receipt)
            assert execution_rows(runtime) == []


def test_frequent_pages_are_explicit_independent_retained_runs(tmp_path):
    workspace = tmp_path / "workspace"
    with open_workspace(workspace) as runtime:
        root, refs, _, _ = graph(runtime, value="x" * 1025, needle="x", offset=0, limit=1024)
        first = runtime.invoke(request(runtime, refs["page"], "first-frequent-page"))
        first_body = runtime.inspect(first["refs"]["execution"])["body"]
        assert first_body["status"] == "succeeded"
        assert saved(runtime, first)["value"] == tagged({
            "matches": [{"start": i, "end": i + 1} for i in range(1024)],
            "offset": 0, "next_offset": 1024}, "json")
        assert len(execution_rows(runtime)) == 1  # Continuation never schedules itself.
        edit(runtime, root, [{"kind": "settings", "child": "page", "settings": {
            "offset": tagged(1024, "json"), "limit": tagged(1024, "json")}}])
        assert len(execution_rows(runtime)) == 1
        second = runtime.invoke(request(runtime, refs["page"], "final-frequent-page"))
        second_body = runtime.inspect(second["refs"]["execution"])["body"]
        assert second_body["status"] == "succeeded"
        assert second_body["inputs"]["input"]["value"] == first_body["inputs"]["input"]["value"]
        assert saved(runtime, second)["value"] == tagged({
            "matches": [{"start": 1024, "end": 1025}], "offset": 1024, "next_offset": None}, "json")
        assert runtime.inspect(first["refs"]["execution"])["body"] == first_body
        assert len(execution_rows(runtime)) == 2
    with open_workspace(workspace) as runtime:
        assert runtime.inspect(first["refs"]["execution"])["body"] == first_body
        assert runtime.inspect(second["refs"]["execution"])["body"] == second_body
        assert len(execution_rows(runtime)) == 2


@pytest.mark.parametrize("value,needle,offset,limit,code,correction,expected", [
    ("aaaaa", "", 0, 1, "invalid_command", ("needle", "aa"),
     {"matches": [{"start": 0, "end": 2}], "offset": 0, "next_offset": 1}),
    ("aaaaa", "aa", True, 1, "invalid_command", None,
     {"matches": [{"start": 0, "end": 2}], "offset": 0, "next_offset": 1}),
    ("p" * 65500, "x" * 30, 0, 64, "size_limit", ("source", ""),
     {"matches": [], "offset": 0, "next_offset": None}),
], ids=["empty-needle", "boolean-offset", "combined-budget"])
def test_semantic_failure_corrected_run_and_original_evidence_survive_reopen(
        tmp_path, monkeypatch, value, needle, offset, limit, code, correction, expected):
    workspace = tmp_path / "workspace"
    with open_workspace(workspace) as runtime:
        root, refs, definitions, _ = graph(runtime, value=value, needle=needle, offset=offset, limit=limit)
        before = rows(runtime)
        assert runtime.evaluate({"node": refs["page"], "port": "value"})["error"]["code"] == code
        assert rows(runtime) == before and execution_rows(runtime) == []
        failed_request = request(runtime, refs["page"], "failed-page")
        failed = runtime.invoke(failed_request)
        assert failed["disposition"] == "accepted" and failed["error"] is None
        evidence = runtime.inspect(failed["refs"]["execution"])["body"]
        assert evidence["status"] == "failed" and evidence["outputs"] is None
        assert evidence["error"] == {"code": code, "message": "Literal text matches rejected: " + code,
                                     "refs": [], "evidence": []}
        for key, producer, text in (("input", "source", value), ("needle", "needle", needle)):
            assert evidence["inputs"][key] == expected_text_observation(runtime, evidence["inputs"][key],
                refs[producer], definitions["text"], text)
        assert saved(runtime, failed)["error"]["code"] == "execution_unsuccessful"
        if correction:
            set_text(runtime, refs[correction[0]], correction[1])
        else:
            edit(runtime, root, [{"kind": "settings", "child": "page", "settings": {
                "offset": tagged(0, "json"), "limit": tagged(1, "json")}}])
        fresh_request = request(runtime, refs["page"], "corrected-page")
        fresh = runtime.invoke(fresh_request)
        assert saved(runtime, fresh)["value"] == tagged(expected, "json")
        fresh_evidence = runtime.inspect(fresh["refs"]["execution"])["body"]
        assert fresh_evidence["status"] == "succeeded"
        assert runtime.inspect(failed["refs"]["execution"])["body"] == evidence
        before_reopen = rows(runtime)
    with open_workspace(workspace) as runtime:
        def unexpected(*args, **kwargs):
            pytest.fail("Exact accepted command replay loaded a leaf")

        monkeypatch.setattr(runtime, "_leaf", unexpected)
        assert runtime.invoke(failed_request) == failed
        assert runtime.invoke(fresh_request) == fresh
        assert runtime.inspect(failed["refs"]["execution"])["body"] == evidence
        assert runtime.inspect(fresh["refs"]["execution"])["body"] == fresh_evidence
        assert saved(runtime, failed)["error"]["code"] == "execution_unsuccessful"
        assert saved(runtime, fresh)["value"] == tagged(expected, "json")
        assert rows(runtime) == before_reopen and len(execution_rows(runtime)) == 2
