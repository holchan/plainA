"""Telemetry witnesses cross SQLite, host reopen and the real dashboard boundary."""

from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from importlib.resources import files
import json
import os
from pathlib import Path
import subprocess
import sys
from threading import Event
from types import MappingProxyType

import pytest

from plaina.api import ApiError
from plaina.run_history import RunHistory
from plaina.runtime import open_workspace
from plaina.telemetry import Telemetry
from test_run_history import durable_rows, node
from test_runtime import submit


def test_bounded_pages_preserve_identity_filters_and_boundary_across_reopen(tmp_path):
    with open_workspace(tmp_path) as runtime:
        first, other = node(runtime), node(runtime)
        refs = [submit(runtime, first if index % 2 == 0 else other, f"play-{index}")
                ["refs"]["execution"] for index in range(7)]
        telemetry = Telemetry(RunHistory(runtime.workspace))
        initial = telemetry.snapshot(limit=1, status="succeeded", target=first)
        assert initial["executions"][0]["ref"] == refs[-1]
        cursor = json.loads(json.dumps(initial["next_cursor"]))
        expected = telemetry.snapshot(limit=2, cursor=cursor, status="succeeded", target=first)
        submit(runtime, first, "later")
    with open_workspace(tmp_path) as runtime:
        telemetry = Telemetry(RunHistory(runtime.workspace))
        assert telemetry.snapshot(limit=2, cursor=cursor, status="succeeded", target=first) == expected
        found = list(initial["executions"])
        while cursor is not None:
            page = telemetry.snapshot(limit=2, cursor=cursor, status="succeeded", target=first)
            assert page["through"] == initial["through"]
            assert len(page["executions"]) <= 2
            found.extend(page["executions"])
            cursor = page["next_cursor"]
        assert [execution["ref"] for execution in found] == refs[::2][::-1]
        assert len({execution["id"] for execution in found}) == 4
        assert [execution["created_sequence"] for execution in found] == sorted(
            (execution["created_sequence"] for execution in found), reverse=True)
        assert telemetry.snapshot(limit=1)["executions"][0]["command_id"] == "later"
        for execution in found:
            assert execution["id"] == execution["execution_id"] == execution["ref"]["object"]
            assert execution["label"] == execution["id"]
            assert execution["receipt"]["disposition"] == "accepted"
            assert execution["startedAt"] is execution["finishedAt"] is execution["usage"] is None
            assert set(execution["timings"].values()) == {None}
            assert execution["revision"] == runtime.inspect(execution["ref"])["revision"]
        json.dumps(found, allow_nan=False)


def test_accepted_running_and_failed_keep_local_receipts_and_fixed_observations(tmp_path, monkeypatch):
    with open_workspace(tmp_path) as runtime:
        history = RunHistory(runtime.workspace)
        telemetry = Telemetry(history)
        output = node(runtime, '''
def execute(context, inputs):
    context.runtime.entered.set()
    if not context.runtime.finish.wait(10): raise RuntimeError("test deadline")
    return {"value":{"kind":"text","value":"done"}}
''')
        runtime.entered, runtime.finish = Event(), Event()
        accepted, start = Event(), Event()
        original_run = runtime._run

        def pause_after_acceptance(*args):
            accepted.set()
            assert start.wait(10), "test did not release accepted execution"
            return original_run(*args)

        monkeypatch.setattr(runtime, "_run", pause_after_acceptance)
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(submit, runtime, output, "active")
            try:
                assert accepted.wait(10)
                record = telemetry.snapshot()["executions"][0]
                assert record["status"] == "accepted"
                assert record["receipt"]["disposition"] == "accepted"
                start.set()
                assert runtime.entered.wait(10)
                assert telemetry.snapshot()["executions"][0]["status"] == "running"
                monkeypatch.setattr(runtime, "_run", original_run)
                quick = node(runtime)
                submit(runtime, quick, "quick")
                frozen = telemetry.snapshot(limit=1)
                runtime.finish.set()
                assert future.result(timeout=10)["disposition"] == "accepted"
                continued = telemetry.snapshot(cursor=frozen["next_cursor"])
                assert continued["executions"][0]["status"] == "running"
                assert continued["through"] == frozen["through"]
                assert history.get(record["ref"])["status"] == "succeeded"
            finally:
                start.set()
                runtime.finish.set()
        broken = node(runtime, 'def execute(context, inputs): return {"undeclared":{"kind":"text","value":"x"}}')
        receipt = submit(runtime, broken, "failed")
        failed = telemetry.snapshot(status="failed")["executions"][0]
        assert failed["ref"] == receipt["refs"]["execution"]
        assert failed["status"] == "failed"
        assert failed["error_code"] == "invalid_result"
        assert failed["receipt"]["disposition"] == "accepted"


def test_process_crash_projects_unknown_dispatch_without_replaying_effect(tmp_path):
    with open_workspace(tmp_path) as runtime:
        output = node(runtime, '''
from pathlib import Path
import os
def execute(context, inputs):
    with (Path(context.runtime.workspace.path) / "effects.txt").open("ab") as stream:
        stream.write(b"effect\\n")
        stream.flush()
        os.fsync(stream.fileno())
    os._exit(23)
''', effects=["local_commit"])
        request = {"id": "crash", "op": "execution.submit", "args": {
            "target": {"node": output, "port": "run"},
            "expected_definition": runtime.inspect(output)["body"]["definition"]["revision"],
            "inputs": {}, "parent": None}}
    result = subprocess.run([sys.executable, "-c", '''
import json, sys
from plaina.runtime import open_workspace
with open_workspace(sys.argv[1]) as runtime: runtime.invoke(json.loads(sys.argv[2]))
''', str(tmp_path), json.dumps(request)], capture_output=True, text=True, timeout=20,
        creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0)
    assert result.returncode == 23, result.stderr
    effect_file = tmp_path / "effects.txt"
    with open_workspace(tmp_path) as runtime:
        before = durable_rows(runtime.workspace.database)
        effect_before = effect_file.read_bytes()
        assert effect_before == b"effect\n"
        telemetry = Telemetry(RunHistory(runtime.workspace))
        snapshots = []
        for _ in range(2):
            snapshot = telemetry.snapshot()
            snapshots.append(snapshot)
            record = snapshot["executions"][0]
            assert record["status"] == "interrupted"
            assert record["dispatch"] == "unknown"
            assert record["error_code"] == "dispatch_unknown"
            assert record["receipt"]["disposition"] == "accepted"
            assert record["usage"] is None
        assert telemetry.snapshot(status="succeeded")["executions"] == []
        assert durable_rows(runtime.workspace.database) == before
        assert effect_file.read_bytes() == effect_before
        fixture = "const recoveredSnapshots = " + json.dumps(snapshots) + ";\n"
        fixture += r'''
test('shows persisted crash evidence without promoting local acceptance to success', async () => {
  for (const snapshot of recoveredSnapshots) {
    await cdp.evaluate(`dashboard.setState(${JSON.stringify(snapshot)})`);
    assert.deepEqual(await visibleIds(), snapshot.executions.map(row => row.id));
    assert.deepEqual((await cells(snapshot.executions[0].id)).slice(1),
      ['interrupted', 'accepted', 'unknown', 'Unknown', 'Unknown']);
    assert.deepEqual(await cdp.evaluate(`Array.from(document.querySelectorAll('dd'), cell => cell.textContent)`),
      ['1','0','0','1','0']);
  }
  await click('select');
  await key('Home', 36);
  for (let index = 0; index < 3; index++) await key('ArrowDown', 40);
  await key('Enter', 13);
  assert.deepEqual(await visibleIds(), recoveredSnapshots[0].executions.map(row => row.id));
  assert.deepEqual(await cdp.evaluate('effects'), []);
});
'''
        run_dashboard_fixture(tmp_path, fixture)
        assert durable_rows(runtime.workspace.database) == before
        assert effect_file.read_bytes() == effect_before == b"effect\n"
    assert effect_file.read_bytes() == b"effect\n"


def test_projection_is_detached_and_read_only_without_changing_caller_state(tmp_path, monkeypatch):
    with open_workspace(tmp_path) as runtime:
        output = node(runtime, '''
from pathlib import Path
def execute(context, inputs):
    with (Path(context.runtime.workspace.path) / "effects.txt").open("a") as stream:
        stream.write("effect\\n")
    return {"value":{"kind":"text","value":"private-output" * 10000}}
''', effects=["local_commit"])
        refs = [submit(runtime, output, f"play-{index}")["refs"]["execution"] for index in range(3)]
        history = RunHistory(runtime.workspace)
        telemetry = Telemetry(history)
        labels = MappingProxyType({refs[-1]["object"]: '<img src=x onerror="alert(1)">'})
        selection = {"limit": 1, "target": output, "status": "succeeded", "labels": labels}
        before = durable_rows(runtime.workspace.database)

        def forbidden(*args, **kwargs):
            pytest.fail("Read-only projection attempted a write or execution")

        monkeypatch.setattr(runtime, "invoke", forbidden)
        monkeypatch.setattr(runtime, "_run", forbidden)
        monkeypatch.setattr(runtime.workspace, "write", forbidden)
        monkeypatch.setattr(runtime.sources, "read", forbidden)
        initial = telemetry.snapshot(**selection)
        assert initial["executions"][0]["label"] == labels[refs[-1]["object"]]
        assert "private-output" not in json.dumps(initial)
        selection["cursor"] = initial["next_cursor"]
        untouched = deepcopy({key: value for key, value in selection.items() if key != "labels"})
        telemetry.snapshot(**selection)
        assert {key: value for key, value in selection.items() if key != "labels"} == untouched
        initial["executions"][0]["receipt"]["refs"].clear()
        initial["executions"][0]["target"].clear()
        selection["cursor"]["target"].clear()
        fresh = telemetry.snapshot(limit=1, target=output, status="succeeded", labels=labels)
        assert fresh["executions"][0]["receipt"]["refs"]["execution"] == refs[-1]
        assert fresh["executions"][0]["target"]["node"] == output
        assert durable_rows(runtime.workspace.database) == before
        assert (tmp_path / "effects.txt").read_text() == "effect\n" * 3


@pytest.mark.parametrize("invalid", [None, True, "12", -1, float("nan"), float("inf"), {}, 10**400])
def test_invalid_metrics_become_explicit_null_without_count_estimates(tmp_path, invalid):
    with open_workspace(tmp_path) as runtime:
        output = node(runtime)
        submit(runtime, output, "observed")
        persisted = RunHistory(runtime.workspace).page()
        # Unit-only future observation fixture; real persistence is exercised above.
        class ObservedHistory(RunHistory):
            def page(self, **selection):
                return persisted

        record = persisted["records"][0]
        record["timings"] = {"started_at": "2026-02-30T10:00:00Z", "finished_at": "not-a-timestamp",
                             "duration_ms": invalid, "accepted_at": "2026-12-09T10:00:00"}
        record["usage"] = {"tokens": invalid, "costUsd": 0, "bytes": 3.5, "flag": False}
        before = deepcopy(persisted)
        result = Telemetry(ObservedHistory(runtime.workspace)).snapshot()["executions"][0]
        assert result["startedAt"] is result["finishedAt"] is None
        assert set(result["timings"].values()) == {None}
        assert result["usage"] == {"tokens": None, "costUsd": 0, "bytes": 3.5, "flag": None}
        assert result["status"] == "succeeded"
        assert persisted == before
        json.dumps(result, allow_nan=False)


@pytest.mark.parametrize("invalid", [True, "123", "2026-12-09", "2026-01-01T24:00:00Z",
                                    "2026-01-01T00:00:00+24:00", float("inf"),
                                    float("nan"), 8.64e15 + 1, 10**400])
def test_invalid_timestamps_are_null_in_dashboard_and_timing_fields(tmp_path, invalid):
    with open_workspace(tmp_path) as runtime:
        output = node(runtime)
        submit(runtime, output, "observed")
        persisted = RunHistory(runtime.workspace).page()

        class ObservedHistory(RunHistory):
            def page(self, **selection):
                return persisted

        persisted["records"][0]["timings"].update(started_at=invalid, finished_at=invalid)
        result = Telemetry(ObservedHistory(runtime.workspace)).snapshot()["executions"][0]
        assert result["startedAt"] is result["finishedAt"] is None
        assert set(result["timings"].values()) == {None}
        json.dumps(result, allow_nan=False)


def test_observed_timestamps_and_zero_duration_are_preserved_without_deriving_usage(tmp_path):
    with open_workspace(tmp_path) as runtime:
        output = node(runtime)
        submit(runtime, output, "observed")
        persisted = RunHistory(runtime.workspace).page()

        class ObservedHistory(RunHistory):
            def page(self, **selection):
                return persisted

        timings = {"accepted_at": "2024-02-29T01:00:00+01:00", "started_at": 0,
                   "finished_at": "2026-12-09T10:00:00Z", "duration_ms": 0}
        persisted["records"][0]["timings"] = timings
        result = Telemetry(ObservedHistory(runtime.workspace)).snapshot()["executions"][0]
        assert result["timings"] == timings
        assert result["startedAt"] == 0
        assert result["finishedAt"] == timings["finished_at"]
        assert result["usage"] is None


@pytest.mark.parametrize("selection", [{"limit": 0}, {"limit": 1001}, {"limit": True},
                                      {"status": "unknown"}, {"target": {}}, {"cursor": {}}])
def test_invalid_selections_propagate_history_errors(tmp_path, selection):
    with open_workspace(tmp_path) as runtime:
        with pytest.raises(ApiError) as caught:
            Telemetry(RunHistory(runtime.workspace)).snapshot(**selection)
        assert caught.value.error["code"] == "invalid_selection"


def test_changed_filters_foreign_cursor_and_closed_workspace_fail_visibly(tmp_path):
    with open_workspace(tmp_path / "first") as runtime:
        output = node(runtime)
        for index in range(2):
            submit(runtime, output, f"play-{index}")
        telemetry = Telemetry(RunHistory(runtime.workspace))
        cursor = telemetry.snapshot(limit=1)["next_cursor"]
        for selection in ({"status": "succeeded"}, {"target": output}):
            with pytest.raises(ApiError) as caught:
                telemetry.snapshot(cursor=cursor, **selection)
            assert caught.value.error["code"] == "invalid_selection"
    with pytest.raises(ApiError) as caught:
        telemetry.snapshot()
    assert caught.value.error["code"] == "interrupted"
    with open_workspace(tmp_path / "second") as runtime:
        with pytest.raises(ApiError) as caught:
            Telemetry(RunHistory(runtime.workspace)).snapshot(cursor=cursor)
        assert caught.value.error["code"] == "invalid_selection"


def test_empty_snapshot_and_invalid_projection_arguments(tmp_path):
    with open_workspace(tmp_path) as runtime:
        telemetry = Telemetry(RunHistory(runtime.workspace))
        assert telemetry.snapshot() == {"executions": [], "next_cursor": None,
                                         "through": f"{runtime.workspace.id}:0"}
        with pytest.raises(TypeError):
            Telemetry(runtime)
        with pytest.raises(TypeError):
            telemetry.snapshot(labels=[])
        output = node(runtime)
        ref = submit(runtime, output, "run")["refs"]["execution"]
        with pytest.raises(TypeError):
            telemetry.snapshot(labels={ref["object"]: None})


def test_persisted_snapshot_pages_in_real_browser_preserve_filters_and_unknown_metrics(tmp_path):
    hostile = '<img src="/unexpected" onerror="window.injected=true"><script>window.injected=true</script>'
    with open_workspace(tmp_path / "workspace") as runtime:
        output = node(runtime, '''
from pathlib import Path
def execute(context, inputs):
    with (Path(context.runtime.workspace.path) / "effects.txt").open("ab") as stream:
        stream.write(b"effect\\n")
    return {"value":{"kind":"text","value":"done"}}
''', effects=["local_commit"])
        refs = [submit(runtime, output, f"play-{index}")["refs"]["execution"] for index in range(5)]
    with open_workspace(tmp_path / "workspace") as runtime:
        labels = {ref["object"]: hostile for ref in refs}
        telemetry = Telemetry(RunHistory(runtime.workspace))
        first = telemetry.snapshot(limit=2, status="succeeded", target=output, labels=labels)
        submit(runtime, output, "later")
        second = telemetry.snapshot(limit=2, cursor=first["next_cursor"], status="succeeded",
                                    target=output, labels=labels)
        assert first["through"] == second["through"]
        assert [row["ref"] for row in second["executions"]] == refs[1:3][::-1]
        for snapshot in (first, second):
            for row in snapshot["executions"]:
                assert row["status"] == "succeeded"
                assert row["receipt"]["disposition"] == "accepted"
                assert row["dispatch"] == "observed"
        before = durable_rows(runtime.workspace.database)
        database = runtime.workspace.database
    effect_file = tmp_path / "workspace" / "effects.txt"
    effect_before = effect_file.read_bytes()
    assert effect_before == b"effect\n" * 6
    fixture = "const telemetryPages = " + json.dumps([first, second]) + ";\n"
    fixture += r'''
test('projects persisted telemetry pages into the real dashboard', async () => {
  const original = JSON.stringify(telemetryPages);
  const [first, second] = telemetryPages;
  for (const page of telemetryPages) {
    for (const row of page.executions) { Object.freeze(row.receipt); Object.freeze(row); }
    Object.freeze(page.executions); Object.freeze(page);
  }
  await cdp.evaluate(`window.telemetryPages = ${JSON.stringify(telemetryPages)};
    dashboard.setState(telemetryPages[0]);`);
  assert.deepEqual(await visibleIds(), first.executions.map(row => row.id));
  for (const row of first.executions) {
    assert.deepEqual((await cells(row.id)).slice(1), ['succeeded', 'accepted', 'observed', 'Unknown', 'Unknown']);
  }
  await click('select');
  await key('Home', 36);
  for (let index = 0; index < 3; index++) await key('ArrowDown', 40);
  await key('Enter', 13);
  await search('<img');
  await cdp.evaluate(`window.savedFocus = document.activeElement;
    window.beforePages = JSON.stringify(telemetryPages);
    dashboard.setState(telemetryPages[1]);`);
  assert.deepEqual(await visibleIds(), second.executions.map(row => row.id));
  assert.deepEqual(await cdp.evaluate(`[
    document.querySelector('input').value, document.querySelector('select').value,
    savedFocus === document.activeElement,
    beforePages === JSON.stringify(telemetryPages),
    document.querySelectorAll('main img, main script').length, window.injected === undefined,
  ]`), ['<img', 'finished', true, true, 0, true]);
  for (const row of second.executions) {
    const values = await cells(row.id);
    assert.equal(values[0], row.label + row.id);
    assert.deepEqual(values.slice(1), ['succeeded', 'accepted', 'observed', 'Unknown', 'Unknown']);
    assert.equal(row.receipt.disposition, 'accepted');
  }
  assert.equal(JSON.stringify(telemetryPages), original);
  assert.deepEqual(await cdp.evaluate('effects'), []);
});
'''
    run_dashboard_fixture(tmp_path, fixture)
    assert durable_rows(database) == before
    assert effect_file.read_bytes() == effect_before


def test_synthetic_finish_observations_preserve_unknown_elapsed_in_real_browser(tmp_path):
    # RunHistory currently persists no timings. Supply explicit future timing
    # observations through the projection, without claiming persistence support.
    invalid_finishes = ["invalid", False, "2026-02-30T00:00:00Z", {},
                        float("inf"), float("nan"), 8.64e15 + 1]
    cases = [({}, "9 s"), ({"finished_at": None}, "9 s"),
             ({"finished_at": 1000}, "0 ms"), ({"finished_at": 3250}, "2 s")]
    cases.extend(({"finished_at": finish}, "Unknown") for finish in invalid_finishes)
    observations = []
    with open_workspace(tmp_path / "workspace") as runtime:
        submit(runtime, node(runtime), "timing-fixture")
        persisted = RunHistory(runtime.workspace).page()

        class ObservedHistory(RunHistory):
            def page(self, **selection):
                return persisted

        record = persisted["records"][0]
        record["status"] = "running"
        telemetry = Telemetry(ObservedHistory(runtime.workspace))
        for finish_fields, elapsed in cases:
            record["timings"] = {"started_at": 1000, **finish_fields}
            snapshot = telemetry.snapshot()
            projected = snapshot["executions"][0]
            assert record["timings"] == {"started_at": 1000, **finish_fields}
            assert projected["timings"]["started_at"] == 1000
            if elapsed == "Unknown":
                assert projected["timings"]["finished_at"] is None
            observations.append({"snapshot": snapshot, "elapsed": elapsed})
    fixture = "const timingObservations = " + json.dumps(observations, allow_nan=False) + ";\n"
    fixture += r'''
test('keeps invalid projected finishes unknown instead of starting a live clock', async () => {
  for (const {snapshot, elapsed} of timingObservations) {
    await cdp.evaluate(`dashboard.setState(${JSON.stringify(snapshot)})`);
    const values = await cells(snapshot.executions[0].id);
    assert.deepEqual(values.slice(1), ['running', 'accepted', 'not_dispatched', elapsed, 'Unknown']);
  }
  // The last observation has a valid start and an invalid supplied finish.
  await cdp.evaluate('window.beforeTicks = clockCalls; window.clock = 65000;');
  await until(() => cdp.evaluate('clockCalls > beforeTicks'), 'Elapsed clock did not tick.');
  const last = timingObservations.at(-1).snapshot.executions[0];
  assert.equal((await cells(last.id))[4], 'Unknown');
  assert.deepEqual(await cdp.evaluate('effects'), []);
});
'''
    run_dashboard_fixture(tmp_path, fixture)


def run_dashboard_fixture(tmp_path, fixture):
    # Keep the complete browser suite and its real-input helpers in an isolated
    # copy, then append the projection scenario against authoritative assets.
    suite = Path(__file__).parent / "browser" / "test_dashboard.mjs"
    runner = tmp_path / "telemetry.mjs"
    runner.write_text(suite.read_text(encoding="utf-8") + "\n" + fixture, encoding="utf-8")
    environment = {**os.environ, "PLAINA_COMPONENT_ASSETS": str(files("plaina").joinpath("web"))}
    result = subprocess.run(["node", "--test", "--test-reporter=tap", str(runner)], env=environment,
                            capture_output=True, text=True, encoding="utf-8", timeout=90,
                            creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0)
    (tmp_path / "browser.stdout.txt").write_text(result.stdout, encoding="utf-8")
    (tmp_path / "browser.stderr.txt").write_text(result.stderr, encoding="utf-8")
    print(result.stdout)
    assert result.returncode == 0, result.stdout + result.stderr
