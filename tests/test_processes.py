"""Real children, bounded pipes, scratch effects and persisted explicit nodes."""

from copy import deepcopy
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import time
from types import SimpleNamespace

import pytest

from plaina import processes
from plaina.api import ApiError
from plaina.processes import execute, process_definition, run_process
from plaina.runtime import open_workspace
from test_runtime import add, command, edit, page, put, saved, submit


def arguments(tmp_path, source="print('ready')", **overrides):
    return {"argv": [sys.executable, "-I", "-c", source], "cwd": tmp_path,
            "timeout": 5, "stdout_limit": 4096, "stderr_limit": 4096, **overrides}


def test_real_success_uses_explicit_directory_and_literal_arguments(tmp_path):
    cwd = tmp_path / "work with spaces"
    cwd.mkdir()
    literals = ["space here", "", "quote\"here", "& > marker.txt", "$HOME", "東京"]
    source = "import os,sys,json; print(json.dumps([os.getcwd(), sys.argv[1:]], ensure_ascii=True))"
    request = arguments(cwd, source)
    request["argv"].extend(literals)
    result = run_process(**request)
    assert result["outcome"] == "exited"
    assert result["returncode"] == 0
    assert result["pid"] > 0
    assert json.loads(result["stdout"]) == [str(cwd), literals]
    assert result["stderr"] == ""
    assert result["output_complete"] is True
    assert result["timed_out"] is False
    assert result["error"] is None
    assert list(cwd.iterdir()) == []  # Shell metacharacters remain arguments.


def test_real_nonzero_exit_preserves_stdout_stderr_and_code(tmp_path):
    result = run_process(**arguments(tmp_path,
        "import os; os.write(1,b'before\\r\\n'); os.write(2,b'diagnostic\\n'); raise SystemExit(23)"))
    assert result["outcome"] == "exited"
    assert result["returncode"] == 23
    assert result["stdout"] == "before\r\n"
    assert result["stderr"] == "diagnostic\n"
    assert result["output_complete"] is True


def test_timeout_reaps_child_and_preserves_observed_scratch_effect(tmp_path):
    # The marker establishes a real attempted effect, not a rollback claim.
    source = ("from pathlib import Path; import os,time; "
              "Path('attempted').write_bytes(b'one'); os.write(1,b'started'); "
              "os.write(2,b'waiting'); time.sleep(30)")
    started = time.monotonic()
    result = run_process(**arguments(tmp_path, source, timeout=1))
    assert time.monotonic() - started < 4
    assert result["outcome"] == "timed_out"
    assert result["timed_out"] is True
    assert result["returncode"] is not None and result["returncode"] != 0
    assert result["stdout"] == "started"
    assert result["stderr"] == "waiting"
    assert result["output_complete"] is True
    assert (tmp_path / "attempted").read_bytes() == b"one"


@pytest.mark.parametrize("stream,descriptor", [("stdout", 1), ("stderr", 2)])
def test_output_limit_terminates_real_unbounded_writer(tmp_path, stream, descriptor):
    source = f"import os\nwhile True: os.write({descriptor}, b'abcdefgh' * 1024)"
    result = run_process(**arguments(tmp_path, source, **{stream + "_limit": 31}))
    assert result["outcome"] == "output_limit"
    assert result[stream] == "abcdefgh" * 3 + "abcdefg"
    assert result[stream + "_truncated"] is True
    assert result["returncode"] is not None
    assert result["timed_out"] is False


def test_both_full_pipes_are_drained_without_deadlock(tmp_path):
    source = "import os\nfor _ in range(8):\n os.write(1,b'o'*8192); os.write(2,b'e'*8192)"
    result = run_process(**arguments(tmp_path, source, stdout_limit=65536, stderr_limit=65536))
    assert result["outcome"] == "exited"
    assert result["returncode"] == 0
    assert result["stdout"] == "o" * 65536
    assert result["stderr"] == "e" * 65536
    assert result["stdout_truncated"] is result["stderr_truncated"] is False
    assert result["output_complete"] is True


def test_zero_bound_accepts_empty_stream_and_flags_first_byte(tmp_path):
    empty = run_process(**arguments(tmp_path, "pass", stdout_limit=0, stderr_limit=0))
    assert empty["outcome"] == "exited"
    assert empty["stdout_truncated"] is False
    limited = run_process(**arguments(tmp_path, "import os; os.write(1,b'x')", stdout_limit=0))
    assert limited["outcome"] == "output_limit"
    assert limited["stdout"] == ""
    assert limited["stdout_truncated"] is True


def test_binary_output_and_cut_utf8_are_explicit_lossy_text(tmp_path):
    result = run_process(**arguments(tmp_path,
        "import os; os.write(1,bytes([0,255,195,169])); os.write(2,bytes([226,130,172]))",
        stderr_limit=2))
    assert result["outcome"] == "output_limit"
    assert result["stdout"] == "\0\ufffdé"
    assert result["stderr"] == "\ufffd"
    assert result["stderr_truncated"] is True


@pytest.mark.parametrize("changes", [
    {"argv": "python -c pass"}, {"argv": []}, {"argv": ["python", "-c", "pass"]},
    {"argv": [sys.executable, 1]}, {"argv": [sys.executable, "\0"]},
    {"argv": [sys.executable, "\ud800"]}, {"argv": [sys.executable, "x" * 65537]},
    {"argv": [sys.executable] * 257}, {"argv": [str(Path(sys.executable).with_suffix(".CMD"))]},
    {"cwd": "."}, {"cwd": None}, {"cwd": b"directory"}, {"cwd": "\0"},
    {"timeout": 0}, {"timeout": -1}, {"timeout": True}, {"timeout": float("inf")},
    {"timeout": float("nan")}, {"timeout": 3601},
    {"stdout_limit": -1}, {"stderr_limit": 65537}, {"stdout_limit": True},
    {"stderr_limit": 2.5},
])
def test_invalid_requests_fail_before_spawning(tmp_path, monkeypatch, changes):
    def forbidden(*args, **kwargs):
        pytest.fail("Invalid process request reached spawn")
    monkeypatch.setattr(processes.subprocess, "Popen", forbidden)
    with pytest.raises(ApiError) as failure:
        run_process(**arguments(tmp_path, **changes))
    assert failure.value.error["code"] in ("invalid_command", "size_limit")


@pytest.mark.skipif(os.name != "nt", reason="Windows executable filename normalization")
@pytest.mark.parametrize("extension", [".cmd", ".BAT"])
@pytest.mark.parametrize("suffix", ["", " ", ".", ". ", " .", ".."])
def test_windows_batch_aliases_fail_before_spawning(tmp_path, monkeypatch, extension, suffix):
    batch = tmp_path / ("fixed-output" + extension)
    batch.write_bytes(b"@echo off\r\necho fixed-output\r\n")

    def forbidden(*args, **kwargs):
        pytest.fail("Batch executable alias reached Popen")

    monkeypatch.setattr(processes.subprocess, "Popen", forbidden)
    with pytest.raises(ApiError) as failure:
        run_process(**arguments(tmp_path, argv=[str(batch) + suffix]))
    assert failure.value.error["code"] == "invalid_command"


@pytest.mark.parametrize("missing", ["executable", "cwd"])
def test_real_start_failure_has_no_exit_status_or_sensitive_diagnostics(tmp_path, missing):
    request = arguments(tmp_path)
    if missing == "executable":
        request["argv"][0] = str(tmp_path / "sensitive-missing-program.exe")
    else:
        request["cwd"] = tmp_path / "sensitive-missing-directory"
    result = run_process(**request)
    assert result["outcome"] == "start_failed"
    assert result["pid"] is result["returncode"] is None
    assert result["error"] == "start_failed"
    assert result["stdout"] == result["stderr"] == ""
    assert "sensitive" not in json.dumps(result)


def test_pipe_failure_is_unknown_and_still_reaps_real_child(tmp_path, monkeypatch):
    original = processes._Output.read
    failed = False

    def read(output):
        nonlocal failed
        if not failed:
            failed = True
            raise OSError("sensitive boundary detail")
        return original(output)

    monkeypatch.setattr(processes._Output, "read", read)
    result = run_process(**arguments(tmp_path, "import time; time.sleep(30)"))
    assert result["outcome"] == "unknown"
    assert result["error"] == "process_io_failed"
    assert result["returncode"] is not None
    assert "sensitive" not in json.dumps(result)


def test_exited_child_with_inherited_open_pipes_returns_unknown_promptly(tmp_path):
    # The descendant exits on its own shortly; no long-lived test child is left.
    child = ("import time; from pathlib import Path; time.sleep(1); "
             "Path('descendant-finished').write_bytes(b'done')")
    source = ("import subprocess,sys,os; "
              f"subprocess.Popen([sys.executable,'-I','-c',{child!r}], "
              "stdout=sys.stdout,stderr=sys.stderr, "
              "creationflags=subprocess.CREATE_NO_WINDOW if os.name=='nt' else 0)")
    result = run_process(**arguments(tmp_path, source))
    assert result["outcome"] == "unknown"
    assert result["returncode"] == 0
    assert result["output_complete"] is False
    assert result["error"] == "output_incomplete"
    deadline = time.monotonic() + 4
    while not (tmp_path / "descendant-finished").exists() and time.monotonic() < deadline:
        time.sleep(0.01)
    assert (tmp_path / "descendant-finished").read_bytes() == b"done"


def test_import_and_definition_construction_launch_nothing(tmp_path):
    source = '''
import subprocess
def forbidden(*args, **kwargs):
    raise AssertionError("Unexpected process launch")
subprocess.Popen = forbidden
from plaina.processes import process_definition
code = {"entrypoint": "unchanged"}
first = process_definition(code)
second = process_definition(code)
assert code == {"entrypoint": "unchanged"}
first["ports"][1]["type"]["properties"]["value"]["maxItems"] = 1
assert second["ports"][1]["type"]["properties"]["value"]["maxItems"] == 256
'''
    child = subprocess.run([sys.executable, "-B", "-c", source], cwd=tmp_path,
        capture_output=True, text=True, timeout=10,
        creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
    assert child.returncode == 0, child.stderr


def test_adapter_requires_occurrence_before_accessing_inputs():
    with pytest.raises(ApiError) as failure:
        execute(SimpleNamespace(execution=None), {})
    assert failure.value.error["code"] == "activation_required"


@pytest.fixture
def host(tmp_path):
    with open_workspace(tmp_path / "workspace") as runtime:
        artifact = runtime.describe()["artifact_sha256"]
        assert artifact, "Run against a wheel installed into an isolated target"
        root = page(runtime)
        data = Path(processes.__file__).read_bytes()
        file = command(runtime, "file.create", {"owner": root, "relative_path": "processes.py",
            "content": data.decode("utf-8"), "encoding": "utf-8", "immutable": True})["refs"]["file"]
        capture = command(runtime, "source.capture", {"file": file})["refs"]["capture"]
        code = {"source": capture, "sha256": hashlib.sha256(data).hexdigest(),
                "artifact_sha256": artifact, "entrypoint": "unused"}
        original = deepcopy(code)
        leaf = put(runtime, process_definition(code))
        assert code == original
        node = edit(runtime, root, [add("process", leaf)])["refs"]["process"]
        yield runtime, node, leaf


def node_inputs(tmp_path, source, **changes):
    request = arguments(tmp_path, source, **changes)
    request["cwd"] = str(request["cwd"])
    return {name: {"kind": "json", "value": value} for name, value in request.items()}


def test_node_preview_replay_and_reopen_preserve_one_real_effect(host, tmp_path):
    runtime, node, leaf = host
    marker = tmp_path / "attempts"
    source = "from pathlib import Path; p=Path('attempts'); p.write_bytes(p.read_bytes()+b'x' if p.exists() else b'x'); print('published')"
    inputs = node_inputs(tmp_path, source)
    assert runtime.inspect(leaf["ref"])["body"]["execution"] == {
        "behavior": "explicit", "effects": ["local_commit"]}
    assert runtime.evaluate({"node": node, "port": "result"})["error"]["code"] == "activation_required"
    assert not marker.exists()
    receipt = submit(runtime, node, "one-attempt", inputs)
    assert runtime.inspect(receipt["refs"]["execution"])["body"]["status"] == "succeeded"
    result = saved(runtime, receipt, "result")
    assert result["value"]["value"]["returncode"] == 0
    assert result["value"]["value"]["stdout"] == "published" + os.linesep
    assert {"kind": "definition", **leaf} in result["sources"]
    assert marker.read_bytes() == b"x"
    assert submit(runtime, node, "one-attempt", inputs) == receipt
    assert marker.read_bytes() == b"x"
    workspace = runtime.workspace.path
    runtime.close()
    with open_workspace(workspace) as reopened:
        assert saved(reopened, receipt, "result") == result
        assert marker.read_bytes() == b"x"
        submit(reopened, node, "deliberate-repeat", inputs)
        assert marker.read_bytes() == b"xx"


@pytest.mark.parametrize("source,changes,outcome,code", [
    ("raise SystemExit(7)", {}, "exited", 7),
    ("import time; time.sleep(30)", {"timeout": 0.3}, "timed_out", None),
    ("import os; os.write(2,b'z'*100)", {"stderr_limit": 3}, "output_limit", None),
])
def test_node_publishes_process_outcome_without_claiming_child_success(host, tmp_path, source, changes, outcome, code):
    runtime, node, _ = host
    receipt = submit(runtime, node, "observe", node_inputs(tmp_path, source, **changes))
    body = runtime.inspect(receipt["refs"]["execution"])["body"]
    assert body["status"] == "succeeded"  # The observation adapter returned.
    assert body["dispatch"] == "observed"
    result = saved(runtime, receipt, "result")["value"]["value"]
    assert result["outcome"] == outcome
    assert result["returncode"] is not None
    if code is not None:
        assert result["returncode"] == code


def test_node_invalid_input_never_launches_child(host, tmp_path):
    runtime, node, _ = host
    marker = tmp_path / "must-not-exist"
    inputs = node_inputs(tmp_path, "from pathlib import Path; Path('must-not-exist').touch()", timeout=0)
    receipt = submit(runtime, node, "invalid", inputs)
    body = runtime.inspect(receipt["refs"]["execution"])["body"]
    assert body["status"] == "interrupted"
    assert body["error"]["code"] == "dispatch_unknown"  # Runtime conservatively marks effectful entry.
    assert not marker.exists()


@pytest.mark.skipif(os.name != "nt", reason="Windows executable filename normalization")
@pytest.mark.parametrize("extension", [".cmd", ".BAT"])
@pytest.mark.parametrize("suffix", ["", " ", ".", ". ", " .", ".."])
def test_node_rejects_windows_batch_aliases_before_spawning(host, tmp_path, monkeypatch, extension, suffix):
    runtime, node, _ = host
    batch = tmp_path / ("fixed-output" + extension)
    batch.write_bytes(b"@echo off\r\necho node-fixed-output\r\n")
    launches = []
    original = processes.subprocess.Popen

    def observe_launch(*args, **kwargs):
        launches.append(True)
        return original(*args, **kwargs)

    monkeypatch.setattr(processes.subprocess, "Popen", observe_launch)
    receipt = submit(runtime, node, "batch-alias", node_inputs(tmp_path, "", argv=[str(batch) + suffix]))
    body = runtime.inspect(receipt["refs"]["execution"])["body"]
    assert launches == []
    assert body["status"] == "interrupted"
    assert body["error"]["code"] == "dispatch_unknown"
    assert body["outputs"] is None
