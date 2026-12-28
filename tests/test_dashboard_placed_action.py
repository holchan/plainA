"""Follow a placed operation across two installed example runs without replay."""

import json
import os
import queue
import subprocess
import threading

from plaina.run_history import RunHistory
from plaina.runtime import open_workspace
from test_external_workflow import calls, setup
from test_package import installed_package, run
from test_run_history import durable_rows


def test_follow_action_across_adoption(installed_package, tmp_path):
    python, scratch, extracted, _ = installed_package
    manifest, workspace, _ = setup(tmp_path)
    example = extracted / "examples/external_workflow.py"
    command = [python, "-I", "-B", example, workspace, "--manifest", manifest]
    run(*command, "--play", "first-report", cwd=scratch)
    run(*command, "--provider", "harness", "--edit-id", "replace-provider",
        "--play", "second-report", cwd=scratch)
    directory = workspace / "fixture-provider"
    ledger = calls(directory)
    assert [entry["provider_id"] for entry in ledger] == ["fixture.immediate", "fixture.harness"]
    with open_workspace(workspace) as runtime:
        database = runtime.workspace.database
        records = RunHistory(runtime.workspace).page()["records"]
        roots = [row for row in records if row["parent"] is None]
        assert [row["command_id"] for row in roots] == ["second-report", "first-report"]
        expected = []
        for root in roots:
            children = [row for row in records if row["parent"] and row["parent"]["execution"] == root["ref"]]
            assert [row["parent"]["edge"] for row in children] == ["retain", "invoke"]
            expected.append(children[1])
        assert [row["execution_id"] for row in expected] == [entry["invocation_id"] for entry in reversed(ledger)]
        assert expected[0]["target"] == expected[1]["target"]
        assert expected[0]["target"]["port"] == "run"
        assert expected[0]["definition"]["revision"] != expected[1]["definition"]["revision"]

    flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    with subprocess.Popen(
        [python, "-I", "-B", "-m", "plaina.host", workspace, "--port", "0"],
        cwd=scratch, stdout=subprocess.PIPE, text=True, creationflags=flags,
    ) as host:
        try:
            lines = queue.Queue()
            threading.Thread(target=lambda: lines.put(host.stdout.readline()), daemon=True).start()
            url = lines.get(timeout=15).strip()
            assert url.startswith("http://127.0.0.1:") and url.endswith("/"), url
            before = durable_rows(database)
            case = {"url": url, "first": ledger[0]["invocation_id"], "output": str(tmp_path)}
            result = subprocess.run(
                ["node", "--test", "--test-reporter=tap", "--test-name-pattern=^follow action across adoption$",
                 extracted / "tests/browser/test_dashboard.mjs"], cwd=scratch, creationflags=flags,
                env={**os.environ, "PLAINA_ACTION_CASE": json.dumps(case), "TEMP": str(tmp_path),
                     "TMP": str(tmp_path), "TMPDIR": str(tmp_path)},
                capture_output=True, text=True, encoding="utf-8", timeout=90,
            )
            print(result.stdout, result.stderr, sep="\n")
            assert result.returncode == 0
            assert "ok 1 - follow action across adoption" in result.stdout
            assert "# pass 1\n" in result.stdout and "# skipped 0\n" in result.stdout
            assert durable_rows(database) == before
            assert calls(directory) == ledger
        finally:
            host.terminate()
            host.wait(timeout=15)

    observed = json.loads((tmp_path / "same-action.json").read_text(encoding="utf-8"))
    assert observed["requests"] == [{"method": "GET", "url": url + "api/telemetry"}]
    for row, record in zip(observed["rows"], expected, strict=True):
        assert row["id"] == record["execution_id"]
        details = row["details"]
        assert details["Parent execution"] == record["parent"]["execution"]["object"]
        assert details["Target workspace"] == record["target"]["node"]["workspace"]
        assert details["Target node"] == record["target"]["node"]["object"]
        assert details["Action port"] == record["target"]["port"]
        assert details["Definition ID"] == record["definition"]["ref"]["object"]
        assert details["Definition revision"] == record["definition"]["revision"]
        receipt = record["receipt"]
        assert row["observations"] == [record["status"], receipt["disposition"] if receipt else "No receipt recorded",
                                       record["dispatch"]]
