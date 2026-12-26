"""Check a saved capture against its external File through the installed host."""

from hashlib import sha256
from http.client import HTTPConnection
import os
from pathlib import Path

import plaina.file_watch as file_watch
from plaina.capture_nodes import capture_definition
from plaina.definitions import load_leaf
from plaina.saved_outputs import saved_output_definition
from test_capture_nodes import counts, fail, installed_code, json_value, request
from test_host import api, inspect, serving
from test_runtime import add, binding, command, edit, page, put, submit


def publish_watch(runtime, root, monkeypatch):
    code = installed_code(runtime, root, "plaina.file_watch")
    body = file_watch.capture_watch_definition(code)
    assert body["execution"] == {"behavior": "explicit", "effects": ["local_read"]}
    definition = put(runtime, body)
    leaf = load_leaf(body["implementation"]["code"], Path(file_watch.__file__).read_bytes())
    poll = leaf.__globals__["poll"]
    polls = []

    def observe(paths, *args, **kwargs):
        polls.append(list(paths))
        return poll(paths, *args, **kwargs)

    monkeypatch.setitem(leaf.__globals__, "poll", observe)
    return definition, polls


def output(server, receipt, port="result"):
    return api(server, "POST", "/api/read", {"kind": "execution_output",
               "execution": receipt["refs"]["execution"], "port": port})


def play(server, action):
    receipt = api(server, "POST", "/api/command", action)
    assert receipt["disposition"] == "accepted" and receipt["error"] is None
    return receipt


def test_same_size_edit_after_capture(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    manifest = tmp_path / "Manifest.txt"
    manifest.write_bytes(b"alpha")
    original = manifest.stat()
    baseline = sha256(b"alpha").hexdigest()
    changed = sha256(b"bravo").hexdigest()
    path = str(manifest)
    with serving(workspace) as server:
        runtime = server.runtime
        root = page(runtime)
        file = command(runtime, "file.reference", {"owner": root, "path": str(manifest)})["refs"]["file"]
        revision = inspect(server, file)["revision"]
        producer_code = installed_code(runtime, root, "plaina.capture_nodes")
        producer = put(runtime, capture_definition(producer_code, "capture"))
        settings = {"request": json_value({"file": file})}
        node = edit(runtime, root, [add("capture", producer, settings)])["refs"]["capture"]
        captured = play(server, request(runtime, node, "capture-manifest"))
        wire = output(server, captured, "value")["value"]
        assert wire["kind"] == "capture"
        capture = wire["value"]
        reader_code = installed_code(runtime, root, "plaina.saved_outputs")
        reader = put(runtime, saved_output_definition(reader_code, "capture"))
        watch, polls = publish_watch(runtime, root, monkeypatch)
        selection = {"execution": captured["refs"]["execution"], "port": "value"}
        observer = edit(runtime, root, [
            add("saved", reader, {"request": json_value(selection)}),
            add("check", watch, {"max_bytes": json_value(5)}),
            binding(("saved", "value"), ("check", "capture")),
        ])["refs"]["check"]
        captures, executions = counts(runtime)
        preview = api(server, "POST", "/api/evaluate", {
            "port": {"node": observer, "port": "result"}, "frame": None}, expected=400)
        assert preview["error"]["code"] == "activation_required"
        assert polls == [] and counts(runtime) == (captures, executions)

        def check(identity, status, current):
            action = request(runtime, observer, identity)
            receipt = play(server, action)
            result = output(server, receipt)
            assert result["value"] == json_value({
                "capture": capture, "file": file, "file_revision": revision,
                "baseline": baseline, "selection": None, "observation": {
                    "path": path, "status": status, "previous_revision": baseline,
                    "current_revision": current, "error": None}})
            return action, receipt, result

        first, first_receipt, unchanged = check("before-edit", "unchanged", baseline)
        assert polls == [[path]]
        manifest.write_bytes(b"bravo")
        os.utime(manifest, ns=(original.st_atime_ns, original.st_mtime_ns))
        edited = manifest.stat()
        assert (edited.st_size, edited.st_mtime_ns) == (original.st_size, original.st_mtime_ns)
        assert play(server, first) == first_receipt
        assert output(server, first_receipt) == unchanged and polls == [[path]]
        second, second_receipt, different = check("after-edit", "changed", changed)
        assert polls == [[path], [path]]
        assert counts(runtime) == (captures, executions + 2)
        assert manifest.read_bytes() == b"bravo"
        manifest.unlink()
        assert play(server, second) == second_receipt

    commands = []
    send = HTTPConnection.request

    def record(connection, method, url, *args, **kwargs):
        if url == "/api/command":
            commands.append(method)
        return send(connection, method, url, *args, **kwargs)

    monkeypatch.setattr(HTTPConnection, "request", record)
    with serving(workspace) as reopened:
        assert output(reopened, first_receipt) == unchanged
        assert output(reopened, second_receipt) == different
        assert api(reopened, "POST", "/api/read", {"kind": "capture", "capture": capture}) == {
            "value": {"kind": "text", "value": "alpha"}, "sources": [{"kind": "capture",
                "ref": capture, "revision": baseline, "sha256": baseline, "encoding": "utf-8"}]}
        assert commands == []
        assert counts(reopened.runtime) == (captures, executions + 2)
        assert polls == [[path], [path]] and not manifest.exists()


def test_registered_spelling_selects_only_the_original_file(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    manifest = tmp_path / "\U00010400manifest.txt"
    sibling = tmp_path / "\U00010428manifest.txt"
    if os.name == "nt":
        assert os.path.normcase(str(manifest)) == os.path.normcase(str(sibling))
    manifest.write_bytes(b"alpha")
    baseline = sha256(b"alpha").hexdigest()
    changed = sha256(b"bravo").hexdigest()
    with serving(workspace) as server:
        runtime = server.runtime
        root = page(runtime)
        file = command(runtime, "file.reference", {"owner": root, "path": str(manifest)})["refs"]["file"]
        snapshot = inspect(server, file)
        assert snapshot["body"]["path"] == str(manifest)
        capture = command(runtime, "source.capture", {"file": file})["refs"]["capture"]
        watch, polls = publish_watch(runtime, root, monkeypatch)
        node = edit(runtime, root, [add("check", watch, {
            "capture": {"kind": "capture", "value": capture}, "max_bytes": json_value(5)})])["refs"]["check"]
        captures, executions = counts(runtime)
        stat, open_file = Path.stat, os.open
        names = {manifest.name, sibling.name}

        def check(identity, status, current):
            boundaries = []

            def trace_stat(selected, *args, **kwargs):
                if selected.name in names:
                    boundaries.append(("stat", str(selected)))
                return stat(selected, *args, **kwargs)

            def trace_open(selected, *args, **kwargs):
                if os.path.basename(selected) in names:
                    boundaries.append(("open", os.fspath(selected)))
                return open_file(selected, *args, **kwargs)

            with monkeypatch.context() as patch:
                patch.setattr(Path, "stat", trace_stat)
                patch.setattr(os, "open", trace_open)
                receipt = play(server, request(runtime, node, identity))
            saved = output(server, receipt)
            assert saved["value"] == json_value({
                "capture": capture, "file": file, "file_revision": snapshot["revision"],
                "baseline": baseline, "selection": None, "observation": {
                    "path": str(manifest), "status": status, "previous_revision": baseline,
                    "current_revision": current, "error": None}})
            operations = ["stat"] if status == "missing" else ["stat", "open", "stat"]
            assert boundaries == [(operation, str(manifest)) for operation in operations]
            return receipt, saved

        check("alone", "unchanged", baseline)
        sibling.write_bytes(b"bravo")
        assert not os.path.samefile(manifest, sibling)
        direct = file_watch.poll([manifest], max_paths=1, max_bytes=5, max_total_bytes=5)
        assert direct.state == (file_watch.FileState(os.path.normcase(str(manifest)), baseline),)
        check("distinct-sibling", "unchanged", baseline)
        manifest.write_bytes(b"bravo")
        sibling.write_bytes(b"alpha")
        receipt, saved = check("original-edited", "changed", changed)
        manifest.unlink()
        check("only-sibling", "missing", None)
        assert sibling.read_bytes() == b"alpha"
        assert polls == [[str(manifest)]] * 4
        assert counts(runtime) == (captures, executions + 4)

    with serving(workspace) as reopened:
        assert output(reopened, receipt) == saved
        assert counts(reopened.runtime) == (captures, executions + 4)


def test_excerpt_checks_whole_file_and_keeps_baseline(tmp_path, monkeypatch):
    manifest = tmp_path / "manifest.txt"
    manifest.write_bytes(b"alpha:yes")
    selection = {"start": 6, "end": 9}
    baseline = sha256(b"alpha:yes").hexdigest()
    with serving(tmp_path / "workspace") as server:
        runtime = server.runtime
        root = page(runtime)
        file = command(runtime, "file.reference", {"owner": root, "path": str(manifest)})["refs"]["file"]
        capture = command(runtime, "source.capture", {"file": file, "selection": selection})["refs"]["capture"]
        watch, polls = publish_watch(runtime, root, monkeypatch)
        node = edit(runtime, root, [add("check", watch, {
            "capture": {"kind": "capture", "value": capture}, "max_bytes": json_value(9)})])["refs"]["check"]
        captures, executions = counts(runtime)

        def check(identity, status, current=None, error=None):
            result = output(server, play(server, request(runtime, node, identity)))["value"]["value"]
            assert result["selection"] == selection and result["baseline"] == baseline
            assert result["observation"] == {"path": str(manifest), "status": status,
                "previous_revision": baseline, "current_revision": current, "error": error}

        manifest.write_bytes(b"bravo:yes")
        check("outside-selection", "changed", sha256(b"bravo:yes").hexdigest())
        stat = Path.stat

        def edit_after_stat(path, *args, **kwargs):
            info = stat(path, *args, **kwargs)
            if path == manifest:
                manifest.write_bytes(b"short")
            return info

        with monkeypatch.context() as patch:
            patch.setattr(Path, "stat", edit_after_stat)
            check("racing-edit", "error", error="uncertain")
        assert manifest.read_bytes() == b"short"
        manifest.write_bytes(b"bravo:yes!")
        check("too-large", "error", error="size_limit")
        manifest.unlink()
        check("deleted", "missing")
        manifest.write_bytes(b"bravo:yes")
        check("restored", "changed", sha256(b"bravo:yes").hexdigest())
        assert len(polls) == 5 and counts(runtime) == (captures, executions + 5)
        assert api(server, "POST", "/api/read", {"kind": "capture", "capture": capture})["value"] == {
            "kind": "text", "value": "yes"}


def test_only_external_captures_can_poll(tmp_path, monkeypatch):
    with serving(tmp_path / "workspace") as server:
        runtime = server.runtime
        root = page(runtime)
        watch, polls = publish_watch(runtime, root, monkeypatch)
        node = edit(runtime, root, [add("check", watch, {"max_bytes": json_value(5)})])["refs"]["check"]
        owned = command(runtime, "file.create", {"owner": root, "relative_path": "report.txt",
            "encoding": "utf-8", "content": "alpha", "immutable": True})["refs"]["capture"]
        unbacked = runtime.sources.retain(b"alpha")
        external = runtime.inspect(watch["ref"])["body"]["implementation"]["code"]["source"]
        foreign = {**external, "workspace": "another-workspace"}
        captures, executions = counts(runtime)
        for identity, ref, code in (("foreign", foreign, "missing_reference"),
                                    ("unbacked", unbacked, "invalid_selection"),
                                    ("owned", owned, "invalid_selection")):
            receipt = submit(runtime, node, identity, {"capture": {"kind": "capture", "value": ref}})
            fail(runtime, receipt, code)
        assert polls == [] and counts(runtime) == (captures, executions + 3)
