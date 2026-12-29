"""Compose a retained report and an editable member name on the installed host."""

import base64
from contextlib import contextmanager
from hashlib import sha256
from http.client import HTTPConnection
from io import BytesIO
from zipfile import ZipFile

from plaina.archives import archive_definition
from plaina.capture_nodes import retain_text_definition
from plaina.definitions import text_definition
from plaina.external_nodes import external_definition
from plaina.external_operations import ExternalOperation
from plaina.runtime import open_workspace
from plaina.saved_outputs import saved_output_definition
from test_capture_nodes import installed_code
from test_external_nodes import Provider, json_value, text
from test_host import api, command, inspect, play, serving
from test_retain_report_file import graph_edit, output, preview
from test_runtime import add, binding, edit, page, put, saved, submit


MEMBER = "reports/J7.txt"
REPORT = b"total=12\r\n"


class ReportProvider(Provider):
    def invoke(self, request):
        result = super().invoke(request)
        result["outputs"]["text"]["value"] = text("total=12\r\n")
        return result


def selection(execution, port):
    return {"request": json_value({"execution": execution, "port": port})}


def seed_report(workspace, provider):
    operation = ExternalOperation(provider, "transform")
    with open_workspace(workspace, capabilities={"tool": operation}) as runtime:
        root = page(runtime)
        external = installed_code(runtime, root, "plaina.external_nodes")
        tool = put(runtime, external_definition(external, operation, "tool"))
        producer = edit(runtime, root, [add("tool", tool, {
            "preconditions": json_value({"authorized": True})})])["refs"]["tool"]
        receipt = submit(runtime, producer, "generate", {"in.text": text("job J7")})
        assert saved(runtime, receipt, "out.text")["value"] == text("total=12\r\n")
        readers = installed_code(runtime, root, "plaina.saved_outputs")
        archives = installed_code(runtime, root, "plaina.archives")
        definitions = {
            "text": put(runtime, text_definition(installed_code(runtime, root, "plaina.text"))),
            "saved_text": put(runtime, saved_output_definition(readers, "text")),
            "saved_capture": put(runtime, saved_output_definition(readers, "capture")),
            "retain": put(runtime, retain_text_definition(installed_code(runtime, root, "plaina.capture_nodes"))),
            "export": put(runtime, archive_definition(dict(archives, entrypoint="execute_export_capture"),
                                                      "export_capture")),
            "read": put(runtime, archive_definition(dict(archives, entrypoint="execute_text"), "text")),
        }
        return root, definitions, receipt["refs"]["execution"]


@contextmanager
def read_only(server, monkeypatch):
    before = api(server, path="/api/telemetry")
    requests = []
    send = HTTPConnection.request

    def observe(connection, method, url, *args, **kwargs):
        requests.append(url)
        return send(connection, method, url, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(HTTPConnection, "request", observe)
        yield
    assert requests and "/api/command" not in requests
    assert api(server, path="/api/telemetry") == before


def assert_member(value, name):
    assert value["kind"] == "text"
    data = base64.b64decode(value["value"], validate=True)
    assert base64.b64encode(data).decode("ascii") == value["value"]
    with ZipFile(BytesIO(data)) as archive:
        assert archive.namelist() == [name]
        assert archive.read(name) == REPORT


def rename(server, node, name):
    command(server, "state.compare_set", {"instance": node, "value": {"text": name},
        "expected_revision": inspect(server, node)["body"]["state_revision"]})
    return inspect(server, node)["body"]["state_revision"]


def test_saved_capture_to_archive(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    files = workspace / ".plaina" / "files"
    provider = ReportProvider()
    root, definitions, original = seed_report(workspace, provider)
    with serving(workspace) as server:
        generated = inspect(server, original)["body"]
        refs = graph_edit(server, root, [
            add("result", definitions["saved_text"], selection(original, "out.text")),
            add("report", definitions["retain"], {"relative_path": text("result.txt")}),
            binding(("result", "value"), ("report", "content"))])
        report = play(server, refs["report"], "retain-report")["refs"]["execution"]
        file = output(server, report, "file")["value"]
        capture = output(server, report, "capture")
        assert inspect(server, file)["body"]["immutable"] is True
        assert (files / "result.txt").read_bytes() == REPORT
        digest = sha256(REPORT).hexdigest()
        source = {"kind": "capture", "ref": capture["value"], "revision": digest,
                  "sha256": digest, "encoding": "utf-8"}
        refs = graph_edit(server, root, [
            add("saved", definitions["saved_capture"], selection(report, "capture")),
            add("name", definitions["text"], initial={"text": MEMBER}),
            add("export", definitions["export"]),
            add("current", definitions["retain"], {"relative_path": text("current.zip.b64")}),
            binding(("saved", "value"), ("export", "capture")),
            binding(("name", "value"), ("export", "member")),
            binding(("export", "value"), ("current", "content"))])
        revision = inspect(server, refs["name"])["body"]["state_revision"]
        name_source = {"kind": "state", "ref": refs["name"], "revision": revision}
        with read_only(server, monkeypatch):
            available = preview(server, refs["export"])
            assert_member(available["value"], MEMBER)
            assert source in available["sources"] and name_source in available["sources"]
        export = play(server, refs["export"], "save-zip")["refs"]["execution"]
        request = {"kind": "execution_output", "execution": export, "port": "value"}
        with read_only(server, monkeypatch):
            retained = api(server, "POST", "/api/read", request)
            assert retained["value"] == available["value"]
            assert retained["value"]["value"].startswith("UEsDB")
            assert source in retained["sources"] and name_source in retained["sources"]
            inputs = inspect(server, export)["body"]["inputs"]
            assert inputs["capture"]["value"] == capture
            assert inputs["member"]["value"] == text(MEMBER)
            assert name_source in inputs["member"]["sources"]
        assert rename(server, refs["name"], "../bad") != revision
        assert server.runtime.sources.query(owned=True)["total"] == 1

    with serving(workspace) as server:
        with read_only(server, monkeypatch):
            recovered = api(server, "POST", "/api/read", request)
            assert recovered == retained
            assert_member(recovered["value"], MEMBER)
            assert preview(server, refs["export"], expected=400)["error"]["code"] == "invalid_command"
        refused = command(server, "execution.submit", {
            "target": {"node": refs["current"], "port": "run"}, "inputs": {}, "parent": None,
            "expected_definition": definitions["retain"]["revision"]}, "bad-name", expected=400)
        assert refused["disposition"] == "rejected" and refused["error"]["code"] == "invalid_command"
        assert server.runtime.sources.query(owned=True)["total"] == 1
        assert not (files / "current.zip.b64").exists()
        corrected = "reports/revised.txt"
        fresh = rename(server, refs["name"], corrected)
        assert fresh != revision
        current = play(server, refs["current"], "corrected")["refs"]["execution"]
        content = inspect(server, current)["body"]["inputs"]["content"]
        assert {**name_source, "revision": fresh} in content["sources"]
        assert name_source not in content["sources"]
        assert_member(text((files / "current.zip.b64").read_text("ascii")), corrected)

        archived = graph_edit(server, root, [
            add("old", definitions["saved_text"], selection(export, "value")),
            add("copy", definitions["retain"], {"relative_path": text("original.zip.b64")}),
            binding(("old", "value"), ("copy", "content"))])
        copy = play(server, archived["copy"], "retain-original")["refs"]["execution"]
        assert (files / "original.zip.b64").read_bytes() == retained["value"]["value"].encode("ascii")
        reader = graph_edit(server, root, [
            add("zip", definitions["saved_capture"], selection(copy, "capture")),
            add("read", definitions["read"], {"member": text(MEMBER)}),
            binding(("zip", "value"), ("read", "archive"))])["read"]

    with serving(workspace) as server, read_only(server, monkeypatch):
        assert preview(server, reader)["value"] == text("total=12\r\n")
        assert api(server, "POST", "/api/read", request) == retained
        assert inspect(server, original)["body"] == generated
        assert (files / "result.txt").read_bytes() == REPORT
    assert len(provider.calls) == 1 and not provider.reads and not provider.cancels
