"""Drive the shipped workspace against a reopened, populated WorkspaceServer."""

import json
import os
from pathlib import Path
import subprocess
import sys

from plaina.run_history import RunHistory
from plaina.runtime import open_workspace
from test_external_workflow import calls, create, setup, workflow
from test_host import serving
from test_run_history import durable_rows


def test_direct_actions_of_one_report(tmp_path):
    manifest, workspace, directory = setup(tmp_path)
    with open_workspace(workspace, capabilities=workflow.provider_bindings(directory)) as runtime:
        root = create(runtime, manifest, directory)
        receipts = [workflow.play(runtime, root, name) for name in ("first-report", "second-report")]
        graph = runtime.inspect(root)
        evidence = [workflow.retained(runtime, receipt) for receipt in receipts]
        expected_calls = [result["request"] for _, result in evidence]
        assert calls(directory) == expected_calls
        first, second = [receipt["refs"]["execution"] for receipt in receipts]
        assert first != second

    with serving(workspace) as server:
        history = RunHistory(server.runtime.workspace)
        targets = graph["body"]["children"]
        expected = history.page(parent=first)["records"]
        for records in (expected, history.page(parent=second)["records"]):
            assert [(row["parent"]["edge"], row["target"]["node"]) for row in records] == [
                ("retain", targets["retain"]), ("invoke", targets["external"])]
        database = server.runtime.workspace.database
        before = durable_rows(database)
        case = {"url": server.url + "/", "first": first, "output": str(tmp_path)}
        suite = Path(__file__).parent / "browser" / "test_dashboard.mjs"
        result = subprocess.run(
            ["node", "--test", "--test-reporter=tap", "--test-name-pattern=^direct actions of one report$", str(suite)],
            env={**os.environ, "PLAINA_WORKFLOW_CASE": json.dumps(case)},
            capture_output=True, text=True, encoding="utf-8", timeout=60,
            creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0)
        print(result.stdout)
        assert result.returncode == 0, result.stdout + result.stderr
        observed = json.loads((tmp_path / "direct-actions.json").read_text(encoding="utf-8"))
        assert observed["requests"] == ["/api/telemetry"]
        assert [row["ref"] for row in observed["rows"]] == [row["ref"] for row in expected]
        for row, record in zip(observed["rows"], expected, strict=True):
            details = row["details"]
            assert details["Command ID"] == record["command_id"]
            assert details["Parent workspace"] == first["workspace"]
            assert details["Parent execution"] == first["object"]
            assert details["Parent edge"] == record["parent"]["edge"]
            assert details["Parent iteration"] == str(record["parent"]["iteration"])
            assert details["Target node"] == record["target"]["node"]["object"]
            receipt = record["receipt"]
            assert row["observations"] == [record["status"], receipt["disposition"] if receipt else "No receipt recorded",
                                           record["dispatch"]]
        assert durable_rows(database) == before
        assert server.runtime.inspect(root) == graph
        assert [workflow.retained(server.runtime, receipt) for receipt in receipts] == evidence
        assert calls(directory) == expected_calls
