"""Wired page searches consume ordered retained Capture values without producers."""

from contextlib import closing, contextmanager
from hashlib import sha256
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from types import SimpleNamespace

import pytest

from plaina import capture_nodes, passage_search, saved_outputs, text
from plaina.api import ApiError
from plaina.definitions import text_definition
from plaina.passage_search import execute_wired_page, wired_page_definition
from plaina.runtime import open_workspace
from plaina.saved_outputs import saved_output_definition
from test_capture_nodes import Trace
from test_host import api, command, inspect, play, request, serving
from test_passage_search import publish_module, rows
from test_retain_report_file import graph_edit, preview
from test_runtime import add, binding
from test_saved_outputs import WorkspaceGraph, occurrences, read, selection, value


def ref(name):
    return {"workspace": "workspace", "object": name}


def capture_observation(name):
    return {"kind": "capture", "value": ref(name)}


def capture_source(name, text):
    digest = sha256(text.encode("utf-8")).hexdigest()
    return {"kind": "capture", "ref": ref(name), "revision": digest,
            "sha256": digest, "encoding": "utf-8"}


class RetainedCaptures:
    def __init__(self, records):
        self.records = records
        self.reads = []

    def read(self, request):
        selected = request["capture"]
        self.reads.append(selected)
        if selected["object"] not in self.records:
            return {"error": ApiError("capture_missing", "missing").error}
        text = self.records[selected["object"]]
        return {"value": {"kind": "text", "value": text},
                "sources": [capture_source(selected["object"], text)]}


def inputs(names, *, query="beta", options=None, sources=None):
    return {
        "captures": {"value": {"kind": "json", "value": [capture_observation(name) for name in names]},
                     "sources": [] if sources is None else sources},
        "query": {"value": {"kind": "text", "value": query}, "sources": []},
        "options": {"value": {"kind": "json", "value": options or {}}, "sources": []},
    }


def test_definition_uses_saved_capture_type_and_empty_default():
    code = {"source": ref("code"), "sha256": "a" * 64,
            "artifact_sha256": "b" * 64, "entrypoint": "unused"}
    definition = wired_page_definition(code)
    capture_type = saved_output_definition(code, "capture")["ports"][-1]["type"]
    assert [(port["id"], port["direction"], port["cardinality"]) for port in definition["ports"]] == [
        ("captures", "in", "many"), ("query", "in", "one"), ("options", "in", "one"),
        ("run", "in", "one"), ("value", "out", "one")]
    assert definition["ports"][0]["type"] == capture_type
    assert definition["defaults"] == {"options": {"kind": "json", "value": {}}}
    assert definition["execution"] == {"behavior": "read", "effects": ["local_read"]}
    assert definition["state"]["initial"] == {}
    assert definition["implementation"]["code"]["entrypoint"] == "execute_wired_page"


def test_leaf_reads_once_per_capture_in_wire_order():
    runtime = RetainedCaptures({"late": "beta late", "early": "early beta"})
    context = SimpleNamespace(runtime=runtime, definition={"ref": ref("reader"), "revision": "r1"})
    result = execute_wired_page(context, inputs(["late", "early"], options={"limit": 1, "context_chars": 0}))
    payload = result["value"]["value"]["value"]
    assert [(match["source"]["ref"], match["start"], match["end"]) for match in payload["matches"]] == [
        (ref("late"), 0, 4)]
    assert payload["next_offset"] == 1
    assert [source["ref"] for source in result["value"]["sources"][:2]] == [ref("late"), ref("early")]
    assert runtime.reads == [ref("late"), ref("early")]
    second = execute_wired_page(context, inputs(["late", "early"],
        options={"offset": 1, "limit": 1, "context_chars": 0}))
    payload = second["value"]["value"]["value"]
    assert [(match["source"]["ref"], match["start"], match["end"]) for match in payload["matches"]] == [
        (ref("early"), 6, 10)]
    assert payload["next_offset"] is None


@pytest.mark.parametrize("names,options", [
    (["late", "late"], {"limit": 1}),
    (["late"], {"limit": 1, "unknown": 0}),
    (["late"], {"limit": True}),
    (["late"], {"captures": []}),
    (["late"], {"query": "replacement"}),
    ([str(index) for index in range(17)], {}),
])
def test_invalid_wired_selection_refuses_before_capture_reads(names, options):
    runtime = RetainedCaptures({"late": "beta"})
    context = SimpleNamespace(runtime=runtime, definition={"ref": ref("reader"), "revision": "r1"})
    with pytest.raises(ApiError):
        execute_wired_page(context, inputs(names, options=options))
    assert runtime.reads == []


@pytest.mark.parametrize("name", ["captures", "query", "options"])
def test_malformed_inherited_source_refuses_before_capture_reads(name):
    runtime = RetainedCaptures({"late": "beta"})
    context = SimpleNamespace(runtime=runtime, definition={"ref": ref("reader"), "revision": "r1"})
    resolved = inputs(["late"], options={"limit": 1})
    resolved[name]["sources"] = [{}]
    with pytest.raises(ApiError) as failure:
        execute_wired_page(context, resolved)
    assert failure.value.error["code"] == "invalid_selection"
    assert runtime.reads == []


def test_missing_later_capture_does_not_return_partial_page():
    runtime = RetainedCaptures({"early": "beta"})
    context = SimpleNamespace(runtime=runtime, definition={"ref": ref("reader"), "revision": "r1"})
    with pytest.raises(ApiError) as failure:
        execute_wired_page(context, inputs(["early", "missing"], options={"limit": 1}))
    assert failure.value.error["code"] == "capture_missing"
    assert runtime.reads == [ref("early"), ref("missing")]


@pytest.fixture(scope="module")
def installed_target(tmp_path_factory):
    source = Path(__file__).resolve().parents[1] / "src/plaina/passage_search.py"
    if Path(passage_search.__file__).resolve() == source:
        from test_ip_nodes import install_candidate
        scratch = tmp_path_factory.mktemp("wired") / "wheel"
        install_candidate(scratch)
        return scratch / "target"
    assert source.read_bytes() == Path(passage_search.__file__).read_bytes()


def exercise_installed(target, tmp_path, scenario):
    if target is None:
        scenario(tmp_path)
    else:
        result = subprocess.run([sys.executable, "-B", __file__, scenario.__name__, str(tmp_path)],
                       cwd=tmp_path, env={**os.environ, "PYTHONPATH": str(target)}, capture_output=True, text=True,
                       creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0, timeout=90)
        print(result.stdout, end="")
        print(result.stderr, end="", file=sys.stderr)
        result.check_returncode()


OPTIONS = {"limit": 1, "context_chars": 0}


def report_graph(directory, *, duplicate=False):
    workspace = directory / "workspace"
    with open_workspace(workspace) as runtime:
        graph = WorkspaceGraph(runtime)

        def code(module):
            return publish_module(runtime, graph.root, module)

        producer = graph.place(graph.put(capture_nodes.capture_definition(code(capture_nodes), "capture")))
        reports = {}
        for name, content in [("early", "early beta"), ("late", "beta late")]:
            path = directory / (name + ".txt")
            path.write_bytes(content.encode("utf-8"))
            file = graph.command("file.reference", {"owner": graph.root, "path": str(path)})["refs"]["file"]
            execution = graph.run(producer, inputs={"request": value("json", {"file": file})})
            output = read(runtime, execution)
            assert output["value"]["kind"] == "capture"
            capture = output["value"]["value"]
            digest = sha256(content.encode("utf-8")).hexdigest()
            source = {"kind": "capture", "ref": capture, "revision": digest,
                      "sha256": digest, "encoding": "utf-8"}
            assert runtime.inspect(capture)["body"]["file"] == file
            assert runtime.read({"kind": "capture", "capture": capture}) == {
                "value": value("text", content), "sources": [source]}
            reports[name] = SimpleNamespace(source=source, path=path, output=output,
                                            request=value("json", selection(execution)))

        reader = graph.put(saved_output_definition(code(saved_outputs), "capture"))
        literal = graph.put(text_definition(code(text)))
        search = graph.put(wired_page_definition(code(passage_search)))
        options = graph.selector(OPTIONS, key="options")
        nodes = graph.edit([
            add("early", reader, {"request": reports["late" if duplicate else "early"].request}),
            add("late", reader, {"request": reports["late"].request}),
            add("query", literal, initial={"text": "beta"}), add("search", search),
            binding(("early", "value"), ("search", "captures"), order=1),
            binding(("late", "value"), ("search", "captures"), order=0),
            binding(("query", "value"), ("search", "query")),
            binding(("options", "value"), ("search", "options"))])
        assert occurrences(runtime) == 2
        return SimpleNamespace(workspace=workspace, root=graph.root, database=runtime.workspace.database,
                               nodes=nodes, reports=reports, options=options, reader=reader,
                               literal=literal, search=search)


@contextmanager
def observed_host(case):
    with serving(case.workspace) as server, pytest.MonkeyPatch.context() as patch:
        posts = []

        class Observed(server.RequestHandlerClass):
            def do_POST(self):
                posts.append(self.path)
                super().do_POST()

        server.RequestHandlerClass = Observed
        trace = Trace(server.runtime, patch)
        yield server, posts
        assert trace.paths == []
        assert not any(request["kind"] == "file_current" for request in trace.source_reads)


@contextmanager
def read_only(server, posts):
    before = rows(server.runtime)
    count = posts.count("/api/command")
    yield
    assert posts.count("/api/command") == count
    assert rows(server.runtime) == before


def check_page(result, case, offset):
    sources = [case.reports[name].source for name in ("late", "early")]
    start, end = [(0, 4), (6, 10)][offset]
    assert result["value"] == value("json", {
        "matches": [{"source": sources[offset], "start": start, "end": end,
                     "excerpt": "beta", "excerpt_start": start, "excerpt_end": end}],
        "offset": offset, "next_offset": 1 if offset == 0 else None})
    assert result["sources"][:2] == sources


def next_page(server, case, offset):
    command(server, "state.compare_set", {"instance": case.options, "expected_revision": "s0",
                                         "value": {**OPTIONS, "offset": offset}})


def ordered_search(directory):
    case = report_graph(directory, duplicate=True)
    with observed_host(case) as (server, posts):
        search = case.nodes["search"]
        with read_only(server, posts):
            assert preview(server, search, expected=400)["error"]["code"] == "invalid_selection"
        graph_edit(server, case.root, [{"kind": "settings", "child": "early",
                                        "settings": {"request": case.reports["early"].request}}])
        with read_only(server, posts):
            first = preview(server, search)
            check_page(first, case, 0)
        next_page(server, case, first["value"]["value"]["next_offset"])
        with read_only(server, posts):
            check_page(preview(server, search), case, 1)
        assert posts.count("/api/evaluate") == 3
        assert occurrences(server.runtime) == 2


def test_search_saved_captures_in_wire_order(installed_target, tmp_path):
    exercise_installed(installed_target, tmp_path, ordered_search)


def check_evidence(server, case, record):
    assert record["definition"] == case.search
    closure = inspect(server, record["closure"])["body"]["nodes"]
    inputs = record["inputs"]
    reports = [case.reports[name] for name in ("late", "early")]
    assert inputs["captures"]["value"] == value("json", [report.output["value"] for report in reports])
    for name, report in case.reports.items():
        reader = closure[case.nodes[name]["object"]]["instance"]
        assert reader["definition"] == case.reader
        assert reader["settings"]["request"] == report.request
        assert all(source in inputs["captures"]["sources"] for source in report.output["sources"])
    assert {"kind": "definition", **case.reader} in inputs["captures"]["sources"]
    assert inputs["options"]["value"] == value("json", {**OPTIONS, "offset": 1})
    assert inputs["query"]["value"] == value("text", "beta")
    state, literal, captured = inputs["query"]["sources"]
    assert state == {"kind": "state", "ref": case.nodes["query"], "revision": "s0"}
    assert literal == {"kind": "definition", **case.literal}
    assert captured["kind"] == "capture"
    assert api(server, "POST", "/api/read", {"kind": "capture", "capture": captured["ref"]}) == {
        "value": value("text", "beta"), "sources": [captured]}
    sources = record["outputs"]["value"]["sources"]
    for observation in inputs.values():
        assert all(source in sources for source in observation["sources"])
    assert {"kind": "definition", **case.search} in sources


def reopen_search(directory):
    case = report_graph(directory)
    search, query = case.nodes["search"], case.nodes["query"]
    with observed_host(case) as (server, posts):
        next_page(server, case, 1)
        with read_only(server, posts):
            second = preview(server, search)
            check_page(second, case, 1)
        posts.clear()
        execution = play(server, search, "keep-second")["refs"]["execution"]
        assert posts.count("/api/command") == 1
        original = inspect(server, execution)["body"]
        assert original["status"] == "succeeded", original["error"]
        retained = original["outputs"]["value"]
        assert retained["value"] == second["value"]
        assert occurrences(server.runtime) == 3
        command(server, "state.compare_set", {"instance": query, "expected_revision": "s0",
                                              "value": {"text": "absent"}})

    for report in case.reports.values():
        report.path.unlink()
    with observed_host(case) as (server, posts), read_only(server, posts):
        saved = api(server, "POST", "/api/read", {"kind": "execution_output", **selection(execution)})
        assert saved == retained
        check_page(saved, case, 1)
        record = inspect(server, execution)["body"]
        assert record == original
        check_evidence(server, case, record)
        current = inspect(server, query)["body"]
        assert current["state"] == {"text": "absent"} and current["state_revision"] != "s0"
        assert preview(server, search)["value"]["value"]["matches"] == []
        assert occurrences(server.runtime) == 3


def test_reopen_selected_report_page(installed_target, tmp_path):
    exercise_installed(installed_target, tmp_path, reopen_search)


def missing_report(directory):
    case = report_graph(directory)
    missing = case.reports["early"].source
    with closing(sqlite3.connect(case.database)) as database, database:
        trigger = database.execute("SELECT sql FROM sqlite_master WHERE name='source_bodies_no_delete'").fetchone()[0]
        database.execute("DROP TRIGGER source_bodies_no_delete")
        assert database.execute("DELETE FROM source_bodies WHERE digest=?", (missing["sha256"],)).rowcount == 1
        database.execute(trigger)
    with observed_host(case) as (server, posts):
        search = case.nodes["search"]
        with read_only(server, posts):
            failure = api(server, "POST", "/api/read", {"kind": "capture", "capture": missing["ref"]}, 404)
            assert failure["error"]["code"] == "capture_missing"
            assert preview(server, search, expected=404) == failure
        execution = play(server, search, "missing-later")["refs"]["execution"]
        record = inspect(server, execution)["body"]
        assert record["status"] == "failed" and record["error"] == failure["error"]
        assert record["outputs"] is None
        result = api(server, "POST", "/api/read", {"kind": "execution_output", **selection(execution)}, 400)
        assert result["error"]["code"] == "execution_unsuccessful"


def test_missing_report_fails_occurrence_without_partial_page(installed_target, tmp_path):
    exercise_installed(installed_target, tmp_path, missing_report)


def budget_graph(directory):
    with open_workspace(directory / "workspace") as runtime:
        graph = WorkspaceGraph(runtime)
        producer = graph.place(graph.put(capture_nodes.capture_definition(graph.code(capture_nodes), "capture")))
        reader = graph.put(saved_output_definition(graph.code(saved_outputs), "capture"))
        reports = []
        for index, content in enumerate(("q" * 200, " " * 12000 + "q" * 12600 + " " * 12000)):
            path = directory / (str(index) + ".txt")
            path.write_text(content, encoding="utf-8")
            file = graph.command("file.reference", {"owner": graph.root, "path": str(path)})["refs"]["file"]
            payload = {"file": file}
            if index == 0:
                payload["selection"] = {"start": 0, "end": 200}
            execution = graph.run(producer, inputs={"request": value("json", payload)})
            reports.append((execution, read(runtime, execution)["value"]["value"]))
        query = graph.leaf(f"""
import json
def execute(context, inputs):
    observation = context.runtime.read({{"kind": "capture", "capture": {reports[0][1]!r}}})
    return {{"value": json.loads(json.dumps(observation), parse_int=float)}}
""".encode("utf-8"), behavior="read", effects=("local_read",))
        search = graph.put(wired_page_definition(graph.code(passage_search)))
        options = graph.selector({"limit": 64, "context_chars": 191}, key="options")
        nodes = graph.edit([
            add("first", reader, {"request": value("json", selection(reports[0][0]))}),
            add("second", reader, {"request": value("json", selection(reports[1][0]))}),
            add("query", query), add("search", search),
            binding(("first", "value"), ("search", "captures"), order=0),
            binding(("second", "value"), ("search", "captures"), order=1),
            binding(("query", "value"), ("search", "query")),
            binding(("options", "value"), ("search", "options"))])
        return SimpleNamespace(workspace=directory / "workspace", root=graph.root, nodes=nodes,
                               options=options, reports=reports)


def source_budget(directory):
    case = budget_graph(directory)
    search = case.nodes["search"]
    with observed_host(case) as (server, posts):
        with read_only(server, posts):
            status, _, body = request(server, "POST", "/api/evaluate", {
                "port": {"node": search, "port": "value"}, "frame": None})
        print("context 191 preview", status, "bytes", len(body))
        command(server, "state.compare_set", {"instance": case.options, "expected_revision": "s0",
                                               "value": {"limit": 64, "context_chars": 188}})
        with read_only(server, posts):
            smaller = preview(server, search)
            sources = smaller["sources"]
            variants = [source for source in sources if source.get("ref") == case.reports[0][1]]
            assert len(variants) == 2 and variants[0] == variants[1]
            assert type(variants[0]["selection"]["start"]) is int
            assert type(variants[1]["selection"]["start"]) is float
            assert len(json.dumps(smaller, ensure_ascii=False, separators=(",", ":")).encode()) <= 65536
        execution = play(server, search, "budgeted-run")["refs"]["execution"]
        record = inspect(server, execution)["body"]
        print("context 188 Run", record["status"], "output bytes",
              len(json.dumps(record["outputs"], separators=(",", ":")).encode()))
        assert status == 413 and json.loads(body)["error"]["code"] == "size_limit"
        assert record["status"] == "failed" and record["error"]["code"] == "size_limit"
        assert record["outputs"] is None
        with read_only(server, posts):
            refused = api(server, "POST", "/api/read", {"kind": "execution_output", **selection(execution)}, 400)
            assert refused["error"]["code"] == "execution_unsuccessful"
        revision = inspect(server, case.options)["body"]["state_revision"]
        command(server, "state.compare_set", {"instance": case.options, "expected_revision": revision,
                                               "value": {"limit": 64, "context_chars": 0}})
        recovered = play(server, search, "smaller-page")["refs"]["execution"]
        saved = api(server, "POST", "/api/read", {"kind": "execution_output", **selection(recovered)})
        assert len(saved["value"]["value"]["matches"]) == 64
        assert len(json.dumps(saved, ensure_ascii=False, separators=(",", ":")).encode()) <= 65536
        for source in variants:
            encoded = json.dumps(source, sort_keys=True)
            assert any(json.dumps(item, sort_keys=True) == encoded for item in saved["sources"])
    for path in directory.glob("*.txt"):
        path.unlink()
    with observed_host(case) as (server, posts), read_only(server, posts):
        assert inspect(server, execution)["body"] == record
        assert api(server, "POST", "/api/read", {"kind": "execution_output", **selection(recovered)}) == saved
        assert occurrences(server.runtime) == 4


def test_wired_source_budget_and_recovery(installed_target, tmp_path):
    exercise_installed(installed_target, tmp_path, source_budget)


def test_output_budget_deduplicates_only_identical_encodings():
    source = capture_source("selected", "beta")
    source["selection"] = {"start": 0, "end": 4}
    floating = {**source, "selection": {"start": 0.0, "end": 4.0}}
    result = {"value": value("json", {}), "sources": [source, source.copy()]}
    output = json.loads(passage_search._output_bytes(result, [floating, source.copy()]))
    assert output["sources"] == [source, floating]
    assert type(output["sources"][0]["selection"]["start"]) is int
    assert type(output["sources"][1]["selection"]["start"]) is float


if __name__ == "__main__":
    scenarios = {scenario.__name__: scenario for scenario in (
        ordered_search, reopen_search, missing_report, source_budget)}
    scenarios[sys.argv[1]](Path(sys.argv[2]))
