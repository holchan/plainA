"""Bounded native hierarchy discovery and installed, retained read-node behavior."""

from copy import deepcopy
import json
import os
from pathlib import Path

import pytest

from plaina.api import ApiError, validate_record
import plaina.directories as directories
from plaina.directories import directory_tree_definition, execute_tree, list_directory_tree
import plaina.node_library as library
from plaina.runtime import open_workspace
from test_directories import (IntSubclass, TextSubclass, current, native_observer,
    occurrences, publish, json_value, revise_request, rows, run_command, source_rows,
    windows_junction)
from test_runtime import add, binding, command, edit, page, port, put, saved


@pytest.fixture
def tree(tmp_path):
    root = tmp_path / "selected"
    root.mkdir()
    (root / "z.txt").write_bytes(b"last")
    (root / "empty").mkdir()
    (root / "a" / "deep").mkdir(parents=True)
    (root / "a" / "deep" / "b.txt").write_bytes(b"nested input\x00\xff")
    expected = {"path": str(root), "entries": [
        {"name": "a", "path": str(root / "a"), "parts": ["a"], "kind": "directory"},
        {"name": "deep", "path": str(root / "a/deep"), "parts": ["a", "deep"], "kind": "directory"},
        {"name": "b.txt", "path": str(root / "a/deep/b.txt"), "parts": ["a", "deep", "b.txt"], "kind": "file"},
        {"name": "empty", "path": str(root / "empty"), "parts": ["empty"], "kind": "directory"},
        {"name": "z.txt", "path": str(root / "z.txt"), "parts": ["z.txt"], "kind": "file"}]}
    return root, expected


def refusal(code, action):
    with pytest.raises(ApiError) as caught:
        action()
    assert caught.value.error["code"] == code
    assert caught.value.error["refs"] == caught.value.error["evidence"] == []
    assert caught.value.__cause__ is None
    return caught.value.error


def test_literal_complete_tree_metadata_only_order_and_detachment(tree, monkeypatch):
    root, expected = tree
    selector = str(root / "a" / "..")
    with native_observer(monkeypatch, root) as counts:
        result = list_directory_tree(selector, max_entries=5, max_depth=3)
    assert result == expected
    assert [entry["parts"] for entry in result["entries"]] == [
        ["a"], ["a", "deep"], ["a", "deep", "b.txt"], ["empty"], ["z.txt"]]
    assert set(counts["scans"]) == {str(root), str(root / "a"), str(root / "a/deep"), str(root / "empty")}
    assert counts["children"] == 5 and counts["closed"] == 4
    result["entries"][2]["parts"].clear()
    assert list_directory_tree(str(root)) == expected
    assert (root / "a/deep/b.txt").read_bytes() == b"nested input\x00\xff"


def test_exact_and_one_over_global_count_and_depth_close_and_recover(tree, monkeypatch):
    root, expected = tree
    for entries, depth in [(4, 3), (5, 2)]:
        with native_observer(monkeypatch, root) as counts:
            refusal("size_limit", lambda: list_directory_tree(str(root), max_entries=entries, max_depth=depth))
        assert counts["children"] <= entries + 1
        assert counts["closed"] == len(counts["scans"])
        assert list_directory_tree(str(root), max_entries=5, max_depth=3) == expected
    # A directory at the depth bound is scanned to establish that it is empty.
    leaf = root / "a/deep/b.txt"
    leaf.unlink()
    assert list_directory_tree(str(root), max_depth=2) == {
        "path": str(root), "entries": [e for e in expected["entries"] if e["name"] != "b.txt"]}
    assert list_directory_tree(str(root / "empty"), max_depth=1, max_entries=1) == {
        "path": str(root / "empty"), "entries": []}
    for index in range(20):
        (root / f"later-{index}").touch()
    with native_observer(monkeypatch, root) as counts:
        refusal("size_limit", lambda: list_directory_tree(str(root), max_entries=2))
    assert counts["children"] == 3
    assert counts["closed"] == len(counts["scans"])


def test_unicode_parts_preserve_case_and_normalization(tmp_path):
    names = ["\u00e9", "e\u0301", "Z", "a"]
    for name in names:
        (tmp_path / name).mkdir()
        (tmp_path / name / "\u6771\u4eac").touch()
    assert [e["parts"] for e in list_directory_tree(str(tmp_path))["entries"]] == [
        ["Z"], ["Z", "\u6771\u4eac"], ["a"], ["a", "\u6771\u4eac"],
        ["e\u0301"], ["e\u0301", "\u6771\u4eac"], ["\u00e9"], ["\u00e9", "\u6771\u4eac"]]


def test_full_depth_range_is_independent_of_codec_nesting(tmp_path, monkeypatch):
    root = tmp_path / "root"
    root.mkdir()
    leaf = root
    expected = []
    for depth in range(1, 33):
        leaf = leaf / "d"
        leaf.mkdir()
        expected.append({"name": "d", "path": str(leaf), "parts": ["d"] * depth, "kind": "directory"})
    assert list_directory_tree(str(root), max_depth=32) == {"path": str(root), "entries": expected}
    with native_observer(monkeypatch, root) as counts:
        refusal("size_limit", lambda: list_directory_tree(str(root)))  # Default depth is 16.
    assert counts["closed"] == len(counts["scans"])
    extra = leaf / "d"
    extra.mkdir()
    with native_observer(monkeypatch, root) as counts:
        refusal("size_limit", lambda: list_directory_tree(str(root), max_depth=32))
    assert counts["children"] == 33 and counts["closed"] == len(counts["scans"])
    extra.rmdir()
    assert list_directory_tree(str(root), max_depth=32) == {"path": str(root), "entries": expected}


def test_invalid_native_unicode_refuses_and_closes_without_prefix(tree, monkeypatch):
    root, expected = tree
    with native_observer(monkeypatch, root, rename=lambda name: name + "\ud800") as counts:
        refusal("invalid_utf8", lambda: list_directory_tree(str(root)))
    assert counts["closed"] == 1
    assert list_directory_tree(str(root)) == expected


def test_entire_tagged_request_is_validated_before_native_access(tmp_path, monkeypatch):
    valid = {"path": str(tmp_path)}
    malformed = [None, {"kind": "text", "value": valid}, {"kind": "json", "value": valid, "extra": 1},
        json_value([]), json_value({}), json_value({**valid, "extra": 1})]
    malformed += [json_value({**valid, "path": value}) for value in
                  (None, b"path", Path("path"), TextSubclass(str(tmp_path)), "", "relative", "a\x00b")]
    malformed += [json_value({**valid, key: value}) for key in ("max_entries", "max_depth")
                  for value in (True, None, 0, 1.0, IntSubclass(1))]
    malformed += [json_value({**valid, "max_entries": 1025}), json_value({**valid, "max_depth": 33})]

    def forbidden(*args, **kwargs):
        pytest.fail("Invalid tree request reached selected filesystem")

    with monkeypatch.context() as patch:
        patch.setattr(os, "scandir", forbidden)
        patch.setattr(os, "stat", forbidden)
        for tagged in malformed:
            refusal("invalid_command", lambda: execute_tree(None, {"request": {"value": tagged}}))
        for path, code in [("\ud800", "invalid_utf8"), ("x" * 4097, "size_limit")]:
            refusal(code, lambda: list_directory_tree(path))
    assert list_directory_tree(str(tmp_path), max_entries=1024, max_depth=32) == {
        "path": str(tmp_path), "entries": []}


def test_exact_and_one_over_complete_tagged_result_byte_budget(tmp_path, monkeypatch):
    # Construct independently sized literal JSON results. Count/depth stay below
    # their bounds; filename padding changes bytes without changing hierarchy.
    for target in (65536, 65537):
        root = tmp_path / str(target)
        root.mkdir()
        base = [{"name": f"{i:03d}-" + "x" * 100, "kind": "file"} for i in range(100)]

        def literal(items):
            return {"path": str(root), "entries": [
                {"name": e["name"], "path": str(root / e["name"]),
                 "parts": [e["name"]], "kind": e["kind"]} for e in items]}

        def size(items):
            return len(json.dumps(json_value(literal(items)), ensure_ascii=False,
                                  separators=(",", ":")).encode("utf-8"))

        for directory_count in range(3):
            items = deepcopy(base)
            for entry in items[:directory_count]:
                entry["kind"] = "directory"
            remaining = target - size(items)
            if remaining >= 0 and remaining % 3 == 0:
                break
        assert remaining % 3 == 0
        padding = remaining // 3  # The basename occurs in name, path and parts.
        for entry in items:
            extra = min(padding, 100)
            entry["name"] += "y" * extra
            padding -= extra
        assert padding == 0 and size(items) == target
        expected = literal(items)
        for entry in items:
            path = root / entry["name"]
            path.mkdir() if entry["kind"] == "directory" else path.touch()
        with native_observer(monkeypatch, root) as counts:
            if target == 65536:
                assert list_directory_tree(str(root), max_entries=100, max_depth=1) == expected
            else:
                refusal("size_limit", lambda: list_directory_tree(str(root), max_entries=100, max_depth=1))
        assert counts["children"] == 100
        assert counts["closed"] == len(counts["scans"])
        if target == 65537:
            removed = items[-1]
            (root / removed["name"]).unlink()
            assert list_directory_tree(str(root)) == literal(items[:-1])


def test_native_root_failures_and_later_descendant_refusal_are_sanitized(tree, monkeypatch):
    root, expected = tree
    for path, code in [(root / "missing", "missing_reference"), (root / "z.txt", "invalid_selection")]:
        error = refusal(code, lambda: list_directory_tree(str(path)))
        assert str(root) not in str(error)
    native_scan = os.scandir
    for fault in ("denied", "missing", "iteration", "metadata"):
        with native_observer(monkeypatch, root) as counts:
            observed_scan = os.scandir

            def scan(path):
                if str(path) == str(root / "a/deep"):
                    if fault in ("denied", "missing"):
                        error = PermissionError if fault == "denied" else FileNotFoundError
                        raise error("private payload " + str(path))
                    return FailingScan(observed_scan(path), fault)
                return observed_scan(path)

            class FailingScan:
                def __init__(self, native, fault):
                    self.native, self.fault = native, fault

                def __enter__(self):
                    self.native.__enter__()
                    return self

                def __exit__(self, *error):
                    return self.native.__exit__(*error)

                def __iter__(self):
                    return self

                def __next__(self):
                    entry = next(self.native)
                    if self.fault == "iteration":
                        raise OSError("private payload " + str(root))
                    entry.stat = lambda **kwargs: (_ for _ in ()).throw(FileNotFoundError("private payload"))
                    return entry

            with monkeypatch.context() as patch:
                patch.setattr(os, "scandir", scan)
                error = refusal("conflict", lambda: list_directory_tree(str(root)))
        assert str(root) not in str(error) and "private payload" not in str(error)
        assert counts["closed"] == len(counts["scans"])
        assert list_directory_tree(str(root)) == expected
    assert os.scandir is native_scan


def test_directory_identity_or_type_replacement_before_descent_refuses(tree, monkeypatch):
    root, expected = tree
    native_stat = os.stat
    original = root / "a"
    relocated = root.parent / "relocated"
    for replacement in ("directory", "file"):
        changed = False
        observations = 0
        replacement_path = root.parent / "replacement"
        replacement_path.mkdir() if replacement == "directory" else replacement_path.write_bytes(b"replacement")

        def stat_path(path, *args, **kwargs):
            nonlocal changed, observations
            if str(path) == str(original) and kwargs.get("follow_symlinks") is False:
                observations += 1
            if observations == 2 and str(path) == str(original) and not changed:
                changed = True
                original.rename(relocated)
                replacement_path.rename(original)
            return native_stat(path, *args, **kwargs)

        with native_observer(monkeypatch, root) as counts:
            with monkeypatch.context() as patch:
                patch.setattr(os, "stat", stat_path)
                refusal("conflict", lambda: list_directory_tree(str(root)))
        assert changed and str(original) not in counts["scans"]
        assert counts["closed"] == len(counts["scans"])
        original.rmdir() if replacement == "directory" else original.unlink()
        relocated.rename(original)
        assert list_directory_tree(str(root)) == expected


def test_native_links_are_leaves_and_selected_root_resolves_normally(tmp_path, monkeypatch, record_property):
    root, outside = tmp_path / "selected", tmp_path / "outside"
    root.mkdir()
    outside.mkdir()
    (outside / "data").write_bytes(b"outside bytes")
    try:
        (root / "file-link").symlink_to(outside / "data")
    except OSError as error:
        assert os.name == "nt" and error.winerror == 1314
        record_property("symlink_coverage", "unavailable: Windows privilege refusal 1314")
        assert not os.path.lexists(root / "file-link")
        assert list_directory_tree(str(root)) == {"path": str(root), "entries": []}
    else:
        (root / "directory-link").symlink_to(outside, target_is_directory=True)
        (root / "dangling-link").symlink_to(outside / "missing")
        alias = tmp_path / "alias"
        alias.symlink_to(root, target_is_directory=True)
        with native_observer(monkeypatch, root) as counts:
            result = list_directory_tree(str(root), max_depth=1)
        assert counts["scans"] == [str(root)]
        assert result == {"path": str(root), "entries": [
            {"name": name, "path": str(root / name), "parts": [name], "kind": "symlink"}
            for name in ("dangling-link", "directory-link", "file-link")]}
        assert list_directory_tree(str(alias)) == {"path": str(alias), "entries": [
            {**e, "path": str(alias / e["name"])} for e in result["entries"]]}
        record_property("symlink_coverage", "real file, directory, dangling and selected-root symlinks")
    if os.name == "nt":
        windows_junction(root / "junction", outside)
        assert (root / "junction").lstat().st_reparse_tag == 0xA0000003
        with native_observer(monkeypatch, root) as counts:
            result = list_directory_tree(str(root))
        assert counts["scans"] == [str(root)]
        assert next(e for e in result["entries"] if e["name"] == "junction") == {
            "name": "junction", "path": str(root / "junction"), "parts": ["junction"], "kind": "other"}
        assert list_directory_tree(str(root / "junction")) == {"path": str(root / "junction"), "entries": [
            {"name": "data", "path": str(root / "junction/data"), "parts": ["data"], "kind": "file"}]}
        record_property("special_entry_coverage", "real Windows junction classified as other; FIFO unavailable")
    else:
        os.mkfifo(root / "pipe")
        with native_observer(monkeypatch, root) as counts:
            result = list_directory_tree(str(root))
        assert counts["scans"] == [str(root)]
        assert next(e for e in result["entries"] if e["name"] == "pipe")["kind"] == "other"
        record_property("special_entry_coverage", "real native FIFO classified as other")
    assert (outside / "data").read_bytes() == b"outside bytes"


def installed_graph(runtime, owner, selected, sentinel):
    candidate = Path(__file__).resolve().parents[1] / "src/plaina/directories.py"
    installed = Path(directories.__file__).resolve()
    assert candidate != installed and candidate.read_bytes() == installed.read_bytes()
    code = publish(runtime, owner, "Code/directories.py", candidate.read_bytes())
    body = directory_tree_definition(code)
    library_code = publish(runtime, owner, "Code/library.py", Path(library.__file__).read_bytes())
    producer_code = publish(runtime, owner, "Code/request.py", b'''def execute(context, inputs):
    observation = context.runtime.read({"kind": "state_current", "instance": context.instance})
    return {"value": {"value": {"kind": "json", "value": observation["value"]["value"]["request"]},
                      "sources": observation["sources"]}}
''')
    producer = {"ports": [port("value", schema=deepcopy(body["ports"][0]["type"]))], "defaults": {},
        "state": {"schema": {"type": "object", "required": ["request"], "additionalProperties": False,
            "properties": {"request": {"type": "object"}}}, "initial": {"request": {"path": str(selected)}}},
        "execution": {"behavior": "pure", "effects": []},
        "implementation": {"kind": "python", "code": {**producer_code, "entrypoint": "execute"}}}
    sink_code = publish(runtime, owner, "Code/sink.py", b'''from pathlib import Path
def execute(context, inputs):
    path = context.runtime.inspect(context.instance)["body"]["settings"]["path"]
    with Path(path).open("ab") as stream:
        stream.write(b"effect")
    return {"value": inputs["input"]}
''')
    sink = library.node_definition(sink_code, "encode_json")
    sink["ports"][0]["type"] = deepcopy(sink["ports"][-1]["type"])
    sink["execution"] = {"behavior": "explicit", "effects": ["local_commit"]}
    sink["implementation"]["code"]["entrypoint"] = "execute"
    definitions = {"request": put(runtime, producer), "tree": put(runtime, body),
        "select": put(runtime, library.node_definition(library_code, "select")),
        "encode": put(runtime, library.node_definition(library_code, "encode_json")), "sink": put(runtime, sink)}
    refs = edit(runtime, owner, [add("request", definitions["request"]), add("tree", definitions["tree"]),
        add("select", definitions["select"], {"path": json_value(["entries", 2, "path"])}),
        add("encode", definitions["encode"]), add("sink", definitions["sink"], {"path": str(sentinel)}),
        binding(("request", "value"), ("tree", "request")),
        binding(("tree", "value"), ("select", "input")),
        binding(("select", "value"), ("encode", "input")),
        binding(("encode", "value"), ("sink", "input"))])["refs"]
    return refs, definitions, {**code, "entrypoint": "execute_tree"}


def test_declaration_is_detached_and_inert(tree, monkeypatch):
    root, _ = tree
    code = {"source": {"workspace": "w", "object": "c"}, "sha256": "a" * 64,
            "artifact_sha256": "b" * 64, "entrypoint": "unused"}
    original = deepcopy(code)
    with native_observer(monkeypatch, root) as counts:
        first, second = directory_tree_definition(code), directory_tree_definition(code)
    assert counts["scans"] == [] and code == original
    validate_record("Definition", first)
    assert first["execution"] == {"behavior": "read", "effects": ["local_read"]}
    assert first["defaults"] == {}
    assert first["state"] == {"schema": {"type": "object", "additionalProperties": False}, "initial": {}}
    assert first["implementation"]["code"] == {**original, "entrypoint": "execute_tree"}
    assert [(p["id"], p["mode"], p["cardinality"]) for p in first["ports"]] == [
        ("request", "value", "one"), ("run", "action", "one"), ("value", "value", "one")]
    assert first["ports"][1]["type"] == {"type": "null"}
    first["implementation"]["code"]["source"]["object"] = "mutated"
    first["ports"][0]["type"]["properties"]["value"]["required"].clear()
    code["source"]["object"] = "caller mutation"
    assert second == directory_tree_definition(original)


def test_installed_editable_composition_retains_original_tree_after_reopen(tree, tmp_path, monkeypatch):
    selected, expected = tree
    sentinel = tmp_path / "sink"
    sentinel.write_bytes(b"unchanged")
    workspace = tmp_path / "workspace"
    with open_workspace(workspace) as runtime:
        with native_observer(monkeypatch, selected) as counts:
            refs, definitions, code = installed_graph(runtime, page(runtime), selected, sentinel)
        assert counts["scans"] == [] and occurrences(runtime) == []
        publications = source_rows(runtime)
        revision = runtime.inspect(refs["request"])["body"]["state_revision"]
        consumed = [{"kind": "state", "ref": refs["request"], "revision": revision},
                    {"kind": "definition", **definitions["request"]}]
        sources = [*consumed, {"kind": "definition", **definitions["tree"]}]
        original = {"value": json_value(expected), "sources": sources}
        before = rows(runtime)
        with native_observer(monkeypatch, selected) as counts:
            assert current(runtime, refs["tree"]) == original
            assert current(runtime, refs["encode"]) == {"value": {"kind": "text",
                "value": json.dumps(str(selected / "a/deep/b.txt"), ensure_ascii=False)},
                "sources": [*sources, {"kind": "definition", **definitions["select"]},
                            {"kind": "definition", **definitions["encode"]}]}
        assert len(counts["scans"]) == 8 and counts["closed"] == 8
        assert rows(runtime) == before and occurrences(runtime) == []
        request = run_command(runtime, refs["tree"], "original-tree")
        receipt = runtime.invoke(request)
        assert receipt["disposition"] == "accepted" and receipt["error"] is None
        assert saved(runtime, receipt) == original
        first = runtime.inspect(receipt["refs"]["execution"])["body"]
        assert first["status"] == "succeeded"
        assert first["inputs"] == {"request": {"value": json_value({"path": str(selected)}), "sources": consumed}}
        assert first["outputs"] == {"value": original}
        closure = runtime.inspect(first["closure"])["body"]
        assert closure["nodes"][refs["tree"]["object"]]["definition"]["implementation"]["code"] == code
        (selected / "a/deep/b.txt").rename(selected / "a/deep/c.txt")
        with native_observer(monkeypatch, selected) as counts:
            revise_request(runtime, refs["request"], {"path": str(selected), "max_entries": 6, "max_depth": 4})
        assert counts["scans"] == [] and source_rows(runtime) == publications
        later = deepcopy(expected)
        later["entries"][2] = {"name": "c.txt", "path": str(selected / "a/deep/c.txt"),
                                "parts": ["a", "deep", "c.txt"], "kind": "file"}
        revised = runtime.inspect(refs["request"])["body"]["state_revision"]
    with native_observer(monkeypatch, selected) as counts:
        with open_workspace(workspace) as runtime:
            before = rows(runtime)
            assert saved(runtime, receipt) == original
            assert runtime.inspect(receipt["refs"]["execution"])["body"] == first
            assert runtime.invoke(request) == receipt
            assert rows(runtime) == before and counts["scans"] == []
            second = runtime.invoke(run_command(runtime, refs["tree"], "fresh-tree"))
            assert saved(runtime, second)["value"] == json_value(later)
            body = runtime.inspect(second["refs"]["execution"])["body"]
            assert body["inputs"] == {"request": {"value": json_value({
                "path": str(selected), "max_entries": 6, "max_depth": 4}), "sources": [
                    {"kind": "state", "ref": refs["request"], "revision": revised},
                    {"kind": "definition", **definitions["request"]}]}}
            assert saved(runtime, receipt) == original and len(occurrences(runtime)) == 2
            assert source_rows(runtime) == publications
        assert len(counts["scans"]) == counts["closed"] == 4
    assert sentinel.read_bytes() == b"unchanged"
    assert (selected / "a/deep/c.txt").read_bytes() == b"nested input\x00\xff"


def test_failed_runs_keep_evidence_and_correction_requires_new_run(tree, tmp_path, monkeypatch):
    selected, expected = tree
    sentinel = tmp_path / "sink"
    sentinel.write_bytes(b"unchanged")
    workspace = tmp_path / "workspace"
    with open_workspace(workspace) as runtime:
        refs, _, _ = installed_graph(runtime, page(runtime), selected, sentinel)
        publications = source_rows(runtime)
        failures = []
        for index, request in enumerate([{"path": str(selected), "max_depth": 2},
                                         {"path": str(selected), "max_entries": 4}]):
            revise_request(runtime, refs["request"], request)
            receipt = runtime.invoke(run_command(runtime, refs["tree"], f"failed-bound-{index}"))
            body = runtime.inspect(receipt["refs"]["execution"])["body"]
            assert receipt["disposition"] == "accepted" and receipt["error"] is None
            assert (body["status"], body["outputs"], body["error"]["code"]) == ("failed", None, "size_limit")
            assert body["inputs"]["request"]["value"] == json_value(request)
            failures.append((receipt, body))
        revise_request(runtime, refs["request"], {"path": str(selected)})
        native_scan = os.scandir

        def denied(path):
            if str(path) == str(selected / "a/deep"):
                raise PermissionError("private native payload " + str(path))
            return native_scan(path)

        with monkeypatch.context() as patch:
            patch.setattr(os, "scandir", denied)
            failed_command = run_command(runtime, refs["tree"], "failed-native")
            receipt = runtime.invoke(failed_command)
        body = runtime.inspect(receipt["refs"]["execution"])["body"]
        assert (body["status"], body["outputs"], body["error"]["code"]) == ("failed", None, "conflict")
        assert str(selected) not in str(body["error"])
        failures.append((receipt, body))
        with native_observer(monkeypatch, selected) as counts:
            assert runtime.invoke(failed_command) == receipt
        assert counts["scans"] == []
        corrected = runtime.invoke(run_command(runtime, refs["tree"], "corrected-tree"))
        assert saved(runtime, corrected)["value"] == json_value(expected)
        assert source_rows(runtime) == publications
    with open_workspace(workspace) as runtime:
        with native_observer(monkeypatch, selected) as counts:
            for receipt, body in failures:
                assert runtime.inspect(receipt["refs"]["execution"])["body"] == body
                assert saved(runtime, receipt)["error"]["code"] == "execution_unsuccessful"
            assert saved(runtime, corrected)["value"] == json_value(expected)
        assert counts["scans"] == [] and len(occurrences(runtime)) == 4
    assert sentinel.read_bytes() == b"unchanged"


def test_tree_runtime_preadmission_and_code_identity_refusals(tree, tmp_path, monkeypatch):
    selected, _ = tree
    sentinel = tmp_path / "sink"
    sentinel.touch()
    with open_workspace(tmp_path / "workspace") as runtime:
        refs, _, code = installed_graph(runtime, page(runtime), selected, sentinel)
        for field, value, error in [("sha256", "0" * 64, "integrity_error"),
                ("artifact_sha256", "0" * 64, "invalid_version"),
                ("source", {"workspace": "foreign", "object": "missing"}, "missing_reference")]:
            invalid = {**code, field: value}
            result = runtime.invoke({"id": f"invalid-{field}", "op": "definition.put", "args": {
                "body": directory_tree_definition(invalid)}})
            assert result["disposition"] == "rejected" and result["error"]["code"] == error
        with native_observer(monkeypatch, selected) as counts:
            for index, request in enumerate([{"path": str(selected), "max_depth": True},
                    {"path": str(selected), "max_depth": 33}, {"path": str(selected), "extra": None}]):
                result = runtime.invoke(run_command(runtime, refs["tree"], f"invalid-request-{index}", {
                    "request": json_value(request)}))
                assert result["disposition"] == "rejected" and result["error"]["code"] == "invalid_command"
        assert counts["scans"] == [] and occurrences(runtime) == []
