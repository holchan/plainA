"""Review ordered saved outputs through the installed loopback host."""

from hashlib import sha256
from http.client import HTTPConnection
import os
from pathlib import Path

import pytest

from plaina import file_watch
from plaina.capture_nodes import capture_definition
from plaina.definitions import load_leaf
from plaina.saved_outputs import saved_output_definition
from test_capture_nodes import counts, fail, installed_code, json_value, request
from test_host import api, inspect, serving
from test_runtime import add, binding, command, edit, page, put, submit
from test_workflow_file_freshness import output, play


ALPHA = sha256(b"alpha").hexdigest()
BRAVO = sha256(b"bravo").hexdigest()
EXCERPT = {"start": 1, "end": 4}


class Trace:
    """Delegate to the real host, retained module and OS for every observation."""

    def __init__(self, monkeypatch, manifest, code, *other_paths):
        self.commands, self.polls, self.opens, self.reads = [], [], [], []
        self.stats = []
        watched = {manifest, *other_paths}
        original_stat = os.stat
        self.after_read = None
        leaf = load_leaf(code, Path(file_watch.__file__).read_bytes())
        poll = leaf.__globals__["poll"]
        send = HTTPConnection.request
        original_open, original_read, original_close = os.open, os.read, os.close
        descriptors = set()

        def record(connection, method, url, *args, **kwargs):
            if url == "/api/command":
                self.commands.append((method, url))
            return send(connection, method, url, *args, **kwargs)

        def observe(paths, *args, **kwargs):
            self.polls.append(list(paths))
            return poll(paths, *args, **kwargs)

        def stat(path, *args, **kwargs):
            if not isinstance(path, int) and Path(path) in watched:
                self.stats.append(os.fspath(path))
            return original_stat(path, *args, **kwargs)

        def opening(path, *args, **kwargs):
            if Path(path) in watched:
                self.opens.append(os.fspath(path))
            descriptor = original_open(path, *args, **kwargs)
            if Path(path) in watched:
                descriptors.add(descriptor)
            return descriptor

        def reading(descriptor, size):
            data = original_read(descriptor, size)
            if descriptor in descriptors:
                self.reads.append(data)
                if self.after_read:
                    self.after_read()
            return data

        def closing(descriptor):
            descriptors.discard(descriptor)
            return original_close(descriptor)

        monkeypatch.setattr(HTTPConnection, "request", record)
        monkeypatch.setitem(leaf.__globals__, "poll", observe)
        monkeypatch.setattr(os, "stat", stat)
        monkeypatch.setattr(os, "open", opening)
        monkeypatch.setattr(os, "read", reading)
        monkeypatch.setattr(os, "close", closing)


def wire_review(server, manifest, monkeypatch, *, separate=False):
    runtime = server.runtime
    root = page(runtime)
    producer = put(runtime, capture_definition(installed_code(runtime, root, "plaina.capture_nodes"), "capture"))
    reader = put(runtime, saved_output_definition(installed_code(runtime, root, "plaina.saved_outputs"), "capture"))
    body = file_watch.capture_review_definition(installed_code(runtime, root, "plaina.file_watch"))
    assert body["execution"] == {"behavior": "explicit", "effects": ["local_read"]}
    review = put(runtime, body)
    manifest.write_bytes(b"alpha")
    registration = {"owner": root, "path": str(manifest)}
    file = command(runtime, "file.reference", registration)["refs"]["file"]
    producer_node = edit(runtime, root, [add("capture", producer)])["refs"]["capture"]
    edits = [add("review", review, {"max_bytes": json_value(5)})]
    captures = []
    for name, content in (("older", b"alpha"), ("newer", b"bravo")):
        if name == "older":
            payload = {"file": file, "selection": EXCERPT}
        elif separate:
            other = command(runtime, "file.reference", registration)["refs"]["file"]
            assert other != file
            payload = {"file": other}
        else:
            manifest.write_bytes(content)
            payload = {"file": file}
        saved = submit(runtime, producer_node, name, {"request": json_value(payload)})
        captures.append(output(server, saved, "value")["value"])
        selection = {"execution": saved["refs"]["execution"], "port": "value"}
        edits.append(add(name, reader, {"request": json_value(selection)}))
    edits.extend([binding(("newer", "value"), ("review", "captures"), order=1),
                  binding(("older", "value"), ("review", "captures"), order=0)])
    node = edit(runtime, root, edits)["refs"]["review"]
    trace = Trace(monkeypatch, manifest, body["implementation"]["code"])
    return node, file, captures, trace


def test_compare_two_revisions_once(tmp_path, monkeypatch):
    workspace, manifest = tmp_path / "workspace", tmp_path / "Manifest.txt"
    with serving(workspace) as server:
        node, file, captures, trace = wire_review(server, manifest, monkeypatch)
        retained, executions = counts(server.runtime)
        action = request(server.runtime, node, "compare")
        receipt = play(server, action)
        result = output(server, receipt)
        assert result["value"] == json_value({
            "file": file, "file_revision": inspect(server, file)["revision"],
            "observation": {"path": str(manifest), "status": "appeared", "previous_revision": None,
                            "current_revision": BRAVO, "error": None},
            "rows": [{"capture": captures[0]["value"], "selection": EXCERPT,
                      "baseline": ALPHA, "comparison": "changed"},
                     {"capture": captures[1]["value"], "selection": None,
                      "baseline": BRAVO, "comparison": "unchanged"}]})
        inputs = inspect(server, receipt["refs"]["execution"])["body"]["inputs"]["captures"]
        assert inputs["value"] == json_value(captures)
        sources = [source for source in inputs["sources"] if source["kind"] == "file"]
        assert sources == [
            {"kind": "file", "ref": file, "sha256": ALPHA, "revision": ALPHA,
             "selection": EXCERPT, "encoding": "utf-8"},
            {"kind": "file", "ref": file, "sha256": BRAVO, "revision": BRAVO, "encoding": "utf-8"}]
        assert all(source in result["sources"] for source in inputs["sources"])
        assert trace.commands == [("POST", "/api/command")]
        assert trace.polls == [[str(manifest)]] and trace.opens == [str(manifest)]
        assert trace.reads == [b"bravo"]
    manifest.unlink()
    with serving(workspace) as reopened:
        assert output(reopened, receipt) == result
        assert inspect(reopened, receipt["refs"]["execution"])["body"]["inputs"]["captures"] == inputs
        original = api(reopened, "POST", "/api/read", {"kind": "capture", "capture": captures[0]["value"]})
        assert original["value"] == {"kind": "text", "value": "lph"}
        assert original["sources"][0]["sha256"] == ALPHA
        assert counts(reopened.runtime) == (retained, executions + 1)
        assert trace.commands == [("POST", "/api/command")]
        assert trace.polls == [[str(manifest)]] and trace.reads == [b"bravo"]
        assert play(reopened, action) == receipt
        assert len(trace.commands) == 2 and trace.polls == [[str(manifest)]]
        assert trace.opens == [str(manifest)] and trace.reads == [b"bravo"]
        assert counts(reopened.runtime) == (retained, executions + 1)


def test_review_requires_activation(tmp_path, monkeypatch):
    with serving(tmp_path / "workspace") as server:
        node, _, _, trace = wire_review(server, tmp_path / "Manifest.txt", monkeypatch)
        before = counts(server.runtime)
        preview = api(server, "POST", "/api/evaluate", {
            "port": {"node": node, "port": "result"}, "frame": None}, expected=400)
        assert preview["error"]["code"] == "activation_required"
        assert trace.commands == trace.polls == trace.opens == trace.reads == []
        assert counts(server.runtime) == before


def test_identical_path_and_digest_do_not_identify_a_file(tmp_path, monkeypatch):
    with serving(tmp_path / "workspace") as server:
        node, _, _, trace = wire_review(server, tmp_path / "Manifest.txt", monkeypatch, separate=True)
        receipt = play(server, request(server.runtime, node, "wrong-file"))
        fail(server.runtime, receipt, "invalid_selection")
        assert trace.polls == trace.opens == trace.reads == []


@pytest.mark.parametrize("exposed", [False, True])
def test_disconnect_never_reads_literal_capture(tmp_path, monkeypatch, exposed):
    manifest, other = tmp_path / "MixedCase-Manifest.txt", tmp_path / "OtherSupplier.txt"
    with serving(tmp_path / "workspace") as server:
        runtime = server.runtime
        root = page(runtime)
        producer = put(runtime, capture_definition(installed_code(runtime, root, "plaina.capture_nodes"), "capture"))
        producer_node = edit(runtime, root, [add("producer", producer)])["refs"]["producer"]

        def capture(path, data):
            path.write_bytes(data)
            file = command(runtime, "file.reference", {"owner": root, "path": str(path)})["refs"]["file"]
            return submit(runtime, producer_node, path.stem, {"request": json_value({"file": file})})

        literal = output(server, capture(other, b"delta"), "value")["value"]
        saved = capture(manifest, b"bravo")["refs"]["execution"]
        reader = put(runtime, saved_output_definition(installed_code(runtime, root, "plaina.saved_outputs"), "capture"))
        body = file_watch.capture_review_definition(installed_code(runtime, root, "plaina.file_watch"))
        settings = {"captures": literal, "max_bytes": json_value(5)}
        review = add("review", put(runtime, body), settings)
        target = ("review", "captures")
        if exposed:
            port = next(port for port in body["ports"] if port["id"] == "captures")
            wrapper = {**body, "ports": [{**port, "id": "reports"}], "implementation": {
                "kind": "composition", "children": [review["child"]], "bindings": [], "actions": [],
                "exposed": {"reports": [{"source": {"child": "review", "port": "captures"},
                                         "read": "current", "gate": None}]}}}
            review = add("wrapper", put(runtime, wrapper))
            target = ("wrapper", "reports")
        wire = binding(("source", "value"), target)
        source = add("source", reader, {"request": json_value({"execution": saved, "port": "value"})})
        node = edit(runtime, root, [source, review, wire])["refs"][target[0]]
        if exposed:
            node = inspect(server, node)["body"]["children"]["review"]
        trace = Trace(monkeypatch, manifest, body["implementation"]["code"], other)
        first = play(server, request(runtime, node, "wired"))
        original = output(server, first)
        assert original["value"]["value"]["rows"][0]["baseline"] == BRAVO
        assert trace.opens == [str(manifest)] and trace.reads == [b"bravo"]
        assert set(trace.stats) == {str(manifest)}
        edit(runtime, root, [{**wire, "kind": "disconnect"}])
        trace.stats.clear()
        refused = play(server, request(runtime, node, "disconnected"))
        failed = fail(runtime, refused, "invalid_selection")
        assert failed["inputs"]["captures"]["value"] == json_value([literal])
        assert output(server, first) == original
        assert trace.stats == [] and trace.polls == [[str(manifest)]]
        assert trace.opens == [str(manifest)] and trace.reads == [b"bravo"]


def test_review_bounds_count_wires_not_distinct_digests(tmp_path, monkeypatch):
    manifest = tmp_path / "Manifest.txt"
    with serving(tmp_path / "workspace") as server:
        runtime = server.runtime
        root = page(runtime)
        manifest.write_bytes(b"bravo")
        file = command(runtime, "file.reference", {"owner": root, "path": str(manifest)})["refs"]["file"]
        producer = put(runtime, capture_definition(installed_code(runtime, root, "plaina.capture_nodes"), "capture"))
        node = edit(runtime, root, [add("producer", producer, {"request": json_value({"file": file})})])["refs"]["producer"]
        saved = submit(runtime, node, "single")["refs"]["execution"]
        reader = put(runtime, saved_output_definition(installed_code(runtime, root, "plaina.saved_outputs"), "capture"))
        body = file_watch.capture_review_definition(installed_code(runtime, root, "plaina.file_watch"))
        review = put(runtime, body)
        selection = json_value({"execution": saved, "port": "value"})
        edits = [add(f"source{index}", reader, {"request": selection}) for index in range(17)]
        for size in (0, 1, 16, 17):
            key = f"review{size}"
            edits.append(add(key, review, {"max_bytes": json_value(5)}))
            edits.extend(binding((f"source{index}", "value"), (key, "captures"), order=index)
                         for index in range(size))
        nodes = edit(runtime, root, edits)["refs"]
        trace = Trace(monkeypatch, manifest, body["implementation"]["code"])
        for size in (0, 17):
            fail(runtime, submit(runtime, nodes[f"review{size}"], f"invalid{size}"), "invalid_selection")
        assert trace.polls == trace.opens == trace.reads == []
        for size in (1, 16):
            receipt = play(server, request(runtime, nodes[f"review{size}"], f"valid{size}"))
            rows = output(server, receipt)["value"]["value"]["rows"]
            assert [row["comparison"] for row in rows] == ["unchanged"] * size
        assert trace.polls == [[str(manifest)]] * 2 and trace.reads == [b"bravo"] * 2


def test_unconfirmed_observations_and_receipt_replay(tmp_path, monkeypatch):
    manifest = tmp_path / "Manifest.txt"
    with serving(tmp_path / "workspace") as server:
        node, _, _, trace = wire_review(server, manifest, monkeypatch)
        retained, executions = counts(server.runtime)

        def check(identity, status, error):
            action = request(server.runtime, node, identity)
            receipt = play(server, action)
            result = output(server, receipt)["value"]["value"]
            assert result["observation"] == {"path": str(manifest), "previous_revision": None,
                                              "current_revision": None, "status": status, "error": error}
            assert [(row["baseline"], row["comparison"]) for row in result["rows"]] == [
                (ALPHA, status), (BRAVO, status)]
            return action, receipt

        trace.after_read = lambda: manifest.write_bytes(b"longer")
        action, receipt = check("racing", "error", "uncertain")
        trace.after_read = None
        assert play(server, action) == receipt
        assert len(trace.commands) == 2 and trace.polls == [[str(manifest)]]
        check("too-large", "error", "size_limit")
        manifest.unlink()
        check("absent", "missing", None)
        manifest.write_bytes(b"alpha")
        recovered = play(server, request(server.runtime, node, "restored"))
        rows = output(server, recovered)["value"]["value"]["rows"]
        assert [row["comparison"] for row in rows] == ["unchanged", "changed"]
        assert trace.polls == [[str(manifest)]] * 4 and trace.reads == [b"bravo", b"alpha"]
        assert counts(server.runtime) == (retained, executions + 4)
