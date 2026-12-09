# Explicit local processes

`plaina.processes.run_process` launches one trusted local executable and returns
an observation. `process_definition` exposes the same operation as an ordinary
explicit node. Importing the module, constructing a definition, placing a node
and previewing its output launch nothing. There is no scheduler or retry loop.

## Direct operation

```python
from pathlib import Path
import sys
from tempfile import TemporaryDirectory

from plaina.processes import run_process

with TemporaryDirectory() as directory:
    result = run_process(
        [sys.executable, "-I", "-c",
         "from pathlib import Path; print(Path.cwd().name); raise SystemExit(3)"],
        cwd=Path(directory), timeout=5, stdout_limit=4096, stderr_limit=4096,
    )
    assert result["outcome"] == "exited"
    assert result["returncode"] == 3
    assert result["stdout"].strip() == Path(directory).name
```

All five arguments are required; `cwd`, `timeout`, `stdout_limit` and
`stderr_limit` are keyword-only. Inputs are copied/validated before launch:

| Input | Contract |
| --- | --- |
| `argv` | A list of 1–256 NUL-free UTF-8 strings, at most 65536 UTF-8 bytes in total. The first string is an absolute executable path. Empty subsequent arguments and shell metacharacters remain literal arguments. |
| `cwd` | Explicit absolute directory, supplied as a string or string-valued path-like object. It must exist at launch. The host working directory is never changed. |
| `timeout` | Finite built-in integer or float, excluding booleans, greater than zero and at most 3600 seconds. Measured with a monotonic clock from immediately before launch. |
| `stdout_limit`, `stderr_limit` | Independent integer raw-byte capture bounds from 0 to 65536, excluding booleans. The first excess byte stops normal execution and requests direct-child termination. Exactly the limit is permitted. |

Invalid inputs raise `plaina.api.ApiError` with `invalid_command` or `size_limit`;
the process is not launched. Missing executables/directories and other OS launch
failures return `start_failed`. Diagnostic categories do not include argument,
directory or environment contents. The OS can impose tighter argument limits.

The implementation uses `subprocess.Popen(..., shell=False)`, disconnected stdin,
separate nonblocking binary pipes, and hidden Windows launches. Windows `.bat`
and `.cmd` executable paths are rejected because the OS may interpret them through
a shell. On Windows, executable paths ending in a space or period are also
rejected before launch: Win32 filename normalization can alias such a spelling
to a batch file. The operation does not normalize or rewrite executable arguments.
There is no shell-string API, implicit PATH executable search, stdin
streaming or interactive terminal. An explicitly supplied interpreter still runs
the caller's program. The child inherits the caller's environment and permissions;
this is trusted execution, with no environment isolation or secret filtering.
Choose programs and arguments accordingly; child output itself may be sensitive.
The module never dumps the environment or logs arguments/output.

## Returned observation

| Field | Meaning |
| --- | --- |
| `outcome` | `exited`, `timed_out`, `output_limit`, `start_failed` or `unknown`. `exited` includes nonzero exits. |
| `pid` | Observed direct-child process ID, or null if launch failed. This historical ID is not a safe future cancellation handle. |
| `returncode` | Actual observed subprocess return code, including a termination code, or null if unavailable. Negative values indicate signals on POSIX; Windows uses native process codes. No synthetic timeout exit code is substituted. |
| `stdout`, `stderr` | Retained prefixes decoded as UTF-8 with replacement. CR/LF and NUL are preserved. Invalid or cut multibyte characters become U+FFFD, so re-encoded text can exceed the raw-byte bound. Binary output is not preserved losslessly. |
| `stdout_truncated`, `stderr_truncated` | Whether bytes beyond that stream's capture bound were observed and discarded. These flags do not assert anything about unobserved bytes. |
| `output_complete` | Whether EOF was observed on both pipes. This can be true with truncated output; check the truncation flags too. False means capture may be incomplete even without a truncation flag. |
| `timed_out` | Whether the execution deadline was observed to expire. Remains true if cleanup subsequently becomes unknown. |
| `error` | Null or `start_failed`, `process_io_failed`, `process_cleanup_failed`, `output_incomplete`. Sanitized categories describe observation/cleanup failures, rather than child exit failures. |

Both pipes are drained fairly with bounded buffers. Timeout or output overflow
requests `kill()` on the direct child, waits up to one second to collect its exit
status, and drains pipes for up to another 0.2 seconds. An exited child whose pipes
remain open is observed for 0.2 seconds before returning `unknown`; cleanup may
then drain for another 0.2 seconds. OS process creation and OS calls themselves
cannot be forcibly deadline-bounded by this synchronous function. No background
reader threads or temporary output spool files are created.

## Node adapter

`process_definition(code)` returns a detached Definition body, with empty state
and defaults, `behavior="explicit"` and `effects=["local_commit"]`. This existing
effect category conservatively marks a possible consequential dispatch; it does
not constrain the executable to filesystem commits. There are no new runtime
hooks. The adapter accepts the ordinary Runtime Code record containing a retained
UTF-8 capture of **this module's source**, its SHA256, the installed host's
`artifact_sha256`, and an entrypoint. It replaces the entrypoint with `execute`
in its copy. Runtime validates the source/artifact and owns activation, replay,
input observations, provenance and saved output. See [runtime.md](runtime.md)
for publishing the Code record and placing/submitting a definition.

The action port is `run` (one null occurrence). Value input ports are `argv`,
`cwd`, `timeout`, `stdout_limit`, `stderr_limit`; the value output port is
`result`. Each value uses the tagged JSON envelope
`{"kind": "json", "value": ...}`. Supply `cwd` as a string on the node port.
No missing input falls back to an instance setting. For example, the submitted
input map for the direct example is:

```python
inputs = {name: {"kind": "json", "value": value} for name, value in {
    "argv": [sys.executable, "-I", "-c", "raise SystemExit(3)"],
    "cwd": str(Path(directory)), "timeout": 5,
    "stdout_limit": 4096, "stderr_limit": 4096,
}.items()}
```

The ordinary `execute(context, inputs)` leaf returns `result` only when
`context.execution` identifies an occurrence. Current-value preview requires
activation and never launches the process. A successfully published observation
makes the **adapter execution** succeed even when the child exits nonzero, times
out or has an unknown outcome. Consumers must inspect `result.outcome`,
`returncode`, `error` and capture flags. The runtime's `dispatch="observed"`
means the adapter returned; it does not establish external effect completion.
Semantic validation inside an accepted effectful leaf can leave the runtime's
conservative `dispatch_unknown` record even when this operation refused launch.

Reading retained output and reopening a workspace do not rerun a child. Runtime
command replay reuses the original receipt; a fresh occurrence deliberately
launches again. Runtime retention/deadline budgets still apply; output bounds do
not reserve graph-wide storage. Publication failure after launch cannot undo it.

## Cancellation and recovery limits

Killing a child does not undo files, requests or any other external effect it
already attempted. Even exit code zero proves only the direct process's exit.
Reconcile consequential caller effects before repeating an interrupted/unknown
attempt. There are no hidden retries, rollback or exactly-once external effects.

Only the direct child's lifetime is controlled. Descendants may survive, keep
pipe handles open or continue effects after the result returns. This adapter does
not provide Windows Job Objects, POSIX process-group ownership or remote
quiescence. Pipe observation failure and uncollected exits are reported as
unknown; a successful direct-child kill cannot establish descendant termination.
Use a separately supervised executable when a caller needs stronger ownership.

The synchronous API has no external cancel handle or runtime interrupt hook.
Normal Python interruption during collection attempts the same bounded direct
child cleanup and propagates the interruption. Host termination, crashes and
interruption during OS launch/cleanup cannot promise cleanup or a published
result. No durable process supervisor or automatic restart is installed.

## Verification

From the checkout, using an installed wheel in an isolated environment/target
as described in [development.md](development.md), run:

```powershell
python -m pytest tests/test_processes.py tests/test_definitions.py tests/test_runtime.py -q
```

The process suite uses real short Python children and temporary working
directories for literal arguments, success/failure, timeout, both full pipes,
exact/zero/exceeded output bounds, malformed UTF-8, start failure and inherited
open pipes. A pipe-read failure is explicitly injected while the child and
cleanup remain real. Windows batch-file tests cover canonical and trailing
space/period spellings and observe that none reach the process-launch boundary,
both directly and through the retained-source node adapter.
Node tests use retained source, actual definition validation,
SQLite publication/reopen and scratch effect counts for preview, replay and a
deliberate repeat. They make no irreversible caller effects or network requests.
