"""Explicit local child processes with bounded output and observation time."""

import math
import os
from pathlib import Path
import subprocess
import time

from plaina.api import ApiError, detached

__all__ = ["run_process", "process_definition"]

MAX_OUTPUT_BYTES = 65536
MAX_TIMEOUT_SECONDS = 3600
_CLEANUP_SECONDS = 1.0
_DRAIN_SECONDS = 0.2


def _text(value):
    if type(value) is not str or "\0" in value:
        return False
    try:
        value.encode("utf-8")
    except UnicodeError:
        return False
    return True


def _validate(argv, cwd, timeout, stdout_limit, stderr_limit):
    if (type(argv) is not list or not 1 <= len(argv) <= 256
            or not all(_text(arg) for arg in argv)):
        raise ApiError("invalid_command", "argv must be an array of 1 to 256 NUL-free UTF-8 strings")
    if sum(len(arg.encode("utf-8")) for arg in argv) > 65536:
        raise ApiError("size_limit", "argv exceeds 65536 UTF-8 bytes")
    # Win32 can normalize these spellings to batch files even with shell=False.
    # Reject ambiguous executable names rather than silently rewriting argv.
    if (not os.path.isabs(argv[0])
            or (os.name == "nt" and argv[0].endswith((" ", ".")))
            or Path(argv[0]).suffix.lower() in (".bat", ".cmd")):
        raise ApiError("invalid_command", "Supply an absolute executable path, excluding batch files")
    try:
        cwd = os.fspath(cwd)
    except TypeError:
        raise ApiError("invalid_command", "cwd must be an absolute directory path") from None
    if not _text(cwd) or not os.path.isabs(cwd):
        raise ApiError("invalid_command", "cwd must be an absolute NUL-free UTF-8 directory path")
    if (type(timeout) not in (int, float) or not 0 < timeout <= MAX_TIMEOUT_SECONDS
            or not math.isfinite(timeout)):
        raise ApiError("invalid_command", "timeout must be finite and between 0 (exclusive) and 3600 seconds")
    for name, limit in (("stdout_limit", stdout_limit), ("stderr_limit", stderr_limit)):
        if type(limit) is not int or not 0 <= limit <= MAX_OUTPUT_BYTES:
            raise ApiError("invalid_command", f"{name} must be an integer between 0 and 65536 bytes")
    return list(argv), cwd


class _Output:
    def __init__(self, pipe, limit):
        self.pipe = pipe
        self.limit = limit
        self.data = bytearray()
        self.eof = False
        self.truncated = False
        os.set_blocking(pipe.fileno(), False)

    def read(self):
        if self.eof:
            return False
        try:
            chunk = os.read(self.pipe.fileno(), 8192)
        except BlockingIOError:
            return False
        if not chunk:
            self.eof = True
            return False
        available = self.limit - len(self.data)
        self.data.extend(chunk[:available])
        self.truncated |= len(chunk) > available
        return True


def run_process(argv: list[str], *, cwd, timeout: float,
                stdout_limit: int, stderr_limit: int) -> dict:
    """Run once, without a shell or stdin, and return observed process facts.

    Limits count raw bytes independently. Exceeding either limit or the timeout
    requests a direct-child kill, followed by bounded reaping/draining. UTF-8
    output uses replacement for malformed or cut characters. No effect rollback,
    descendant termination, environment isolation or durable recovery is implied.
    """
    argv, cwd = _validate(argv, cwd, timeout, stdout_limit, stderr_limit)
    result = {"outcome": "start_failed", "pid": None, "returncode": None,
              "stdout": "", "stderr": "", "stdout_truncated": False,
              "stderr_truncated": False, "output_complete": False,
              "timed_out": False, "error": None}
    deadline = time.monotonic() + timeout
    try:
        process = subprocess.Popen(
            argv, cwd=cwd, shell=False, stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, bufsize=0,
            close_fds=True,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
    except OSError:
        # OS exception text can contain arguments or sensitive paths.
        result["error"] = "start_failed"
        return result

    result.update(outcome="exited", pid=process.pid)
    outputs = []
    try:
        outputs = [_Output(process.stdout, stdout_limit), _Output(process.stderr, stderr_limit)]
        exited_at = None
        while True:
            progress = [output.read() for output in outputs]
            returncode = process.poll()
            now = time.monotonic()
            if any(output.truncated for output in outputs):
                result["outcome"] = "output_limit"
                break
            if returncode is not None:
                if all(output.eof for output in outputs):
                    break
                if exited_at is None:
                    exited_at = now
                if now >= exited_at + _DRAIN_SECONDS:
                    result.update(outcome="unknown", error="output_incomplete")
                    break
            if now >= deadline:
                result.update(outcome="timed_out", timed_out=True)
                break
            if not any(progress):
                time.sleep(min(0.01, max(0, deadline - now)))
    except OSError:
        result.update(outcome="unknown", error="process_io_failed")
    finally:
        # Also clean up on caller interruption; do not convert it into success.
        try:
            if process.poll() is None:
                process.kill()
            process.wait(timeout=_CLEANUP_SECONDS)
        except (OSError, subprocess.TimeoutExpired):
            result.update(outcome="unknown", error="process_cleanup_failed")
        try:
            drain_deadline = time.monotonic() + _DRAIN_SECONDS
            while outputs and not all(output.eof for output in outputs):
                progress = [output.read() for output in outputs]
                if time.monotonic() >= drain_deadline:
                    break
                if not any(progress):
                    time.sleep(0.005)
        except OSError:
            result.update(outcome="unknown", error="process_io_failed")
        finally:
            process.stdout.close()
            process.stderr.close()
        result["returncode"] = process.returncode

    if outputs:
        for name, output in zip(("stdout", "stderr"), outputs):
            result[name] = output.data.decode("utf-8", errors="replace")
            result[name + "_truncated"] = output.truncated
        result["output_complete"] = all(output.eof for output in outputs)
    if not result["output_complete"] and result["error"] is None:
        result["error"] = "output_incomplete"
    return result


def execute(context, inputs):
    """Ordinary Runtime leaf ABI; only an explicit occurrence may launch work."""
    if context.execution is None:
        raise ApiError("activation_required", "Process execution requires an explicit occurrence")
    arguments = {name: inputs[name]["value"]["value"]
                 for name in ("argv", "cwd", "timeout", "stdout_limit", "stderr_limit")}
    return {"result": {"kind": "json", "value": run_process(**arguments)}}


def _tagged(schema):
    return {"type": "object", "required": ["kind", "value"],
            "additionalProperties": False,
            "properties": {"kind": {"const": "json"}, "value": schema}}


def process_definition(code: dict) -> dict:
    """Declare an explicit stateless leaf from a retained copy of this module.

    Supply the ordinary Code source capture/hash and installed artifact identity.
    Runtime owns validation, activation, input evidence and output persistence.
    """
    code = detached(code)
    code["entrypoint"] = "execute"
    inputs = {
        "argv": {"type": "array", "minItems": 1, "maxItems": 256, "items": {"type": "string"}},
        "cwd": {"type": "string", "minLength": 1},
        "timeout": {"type": "number", "minimum": 0, "maximum": MAX_TIMEOUT_SECONDS},
        "stdout_limit": {"type": "integer", "minimum": 0, "maximum": MAX_OUTPUT_BYTES},
        "stderr_limit": {"type": "integer", "minimum": 0, "maximum": MAX_OUTPUT_BYTES},
    }
    properties = {
        "outcome": {"enum": ["exited", "timed_out", "output_limit", "start_failed", "unknown"]},
        "pid": {"type": ["integer", "null"]},
        "returncode": {"type": ["integer", "null"]},
        "stdout": {"type": "string"}, "stderr": {"type": "string"},
        "stdout_truncated": {"type": "boolean"}, "stderr_truncated": {"type": "boolean"},
        "output_complete": {"type": "boolean"}, "timed_out": {"type": "boolean"},
        "error": {"enum": [None, "start_failed", "output_incomplete", "process_io_failed",
                            "process_cleanup_failed"]},
    }
    return {
        "ports": [{"id": "run", "direction": "in", "mode": "action",
                   "cardinality": "one", "type": {"type": "null"}}]
                 + [{"id": name, "direction": "in", "mode": "value",
                     "cardinality": "one", "type": _tagged(schema)} for name, schema in inputs.items()]
                 + [{"id": "result", "direction": "out", "mode": "value", "cardinality": "one",
                     "type": _tagged({"type": "object", "required": list(properties),
                                      "additionalProperties": False, "properties": properties})}],
        "defaults": {},
        "state": {"schema": {"type": "object", "additionalProperties": False}, "initial": {}},
        "execution": {"behavior": "explicit", "effects": ["local_commit"]},
        "implementation": {"kind": "python", "code": code},
    }
