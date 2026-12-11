# Observe a local directory

Use `plaina.directories.list_directory` to discover the immediate children of an
explicitly selected local directory. Discovery reads names and nonfollowing native
metadata; it reads no child file bodies, traverses no descendants, and registers
or captures no Files. A selected root follows ordinary native path resolution,
including a root symlink. Child symlinks, including dangling links, remain symlinks.

```python
from plaina.directories import list_directory

observation = list_directory(selected_absolute_path, max_entries=256)
```

The complete result is ordinary JSON, with exactly these fields:

```json
{"path":"C:\\inputs","entries":[{"name":"a.txt","path":"C:\\inputs\\a.txt","kind":"file"},{"name":"nested","path":"C:\\inputs\\nested","kind":"directory"},{"name":"z.bin","path":"C:\\inputs\\z.bin","kind":"file"}]}
```

Paths use the host's separators. `path` is a built-in string containing a nonempty,
NUL-free absolute path: at most 4096 Unicode code points and 16384 strict UTF-8
bytes. Relative paths, bytes, path objects and string subclasses are refused.
Normalization uses lexical `os.path.normpath`, preserving case and avoiding
`realpath` resolution or interpretation against the current working directory.
Each entry contains its exact basename, a lexical absolute joined path, and one
of `file`, `directory`, `symlink`, or `other`. Names are ordered by Unicode code
point, without case folding or Unicode normalization. Empty directories return
`entries: []`.

`max_entries` defaults to 256 and accepts only built-in integers from 1 through
1024; booleans and integer subclasses are refused. The combined request is
validated before native access. One context-managed `os.scandir` observes at most
`max_entries + 1` children. An extra child refuses the whole observation rather
than returning a prefix. Every returned name/path requires strict Unicode. The
complete detached result must fit serialization
`Limits(max_bytes=65536, max_depth=16, max_values=32768)`. Runtime's independent
Observation and cumulative evaluation bounds still apply.

Malformed selectors report `invalid_command`, invalid Unicode `invalid_utf8`,
and exceeded resource bounds `size_limit`. A missing selected root reports
`missing_reference`; a nondirectory root reports `invalid_selection`. Native
access, disappearing-child, iteration or classification failures report
`conflict`. Messages and public error references contain no selected path or
native exception payload. No unreadable child is skipped, scan retried, or empty
success substituted. Correct the selection/limit or resolve the native access
problem, then explicitly observe again.

## Compose discovery through an ordinary node

`directory_definition(code)` returns a detached declaration with empty state,
`read` behavior and the `local_read` effect. Supply a public Runtime Code record
whose source is a retained capture of `plaina/directories.py`, whose `sha256`
matches those executable bytes, and whose `artifact_sha256` identifies the
installed wheel reported by `Runtime.describe()`. Publish source through
`file.create` or `file.reference` and `source.capture`, then `definition.put`.
The factory sets `entrypoint` to `execute_list`; it does not publish or enumerate.
Runtime still rejects missing sources, digest mismatches and wrong artifacts.

The node has a required single value input named `request`, a single generic
tagged JSON output named `value`, and a single `run` action with null schema.
The request value is exactly:

```json
{"kind":"json","value":{"path":"C:\\inputs","max_entries":256}}
```

Only `path` is required; no other properties are permitted. Under the retained
Python ABI, `inputs["request"]` is an Observation containing that tagged value
and its ordered `sources`. The entrypoint returns the port map
`{"value":{"kind":"json","value":{"path":...,"entries":[...]}}}`.
Runtime constructs the output Observation, retaining consumed state/definition
sources; native metadata is not original File-content provenance. Discovery
fabricates no size, content revision, Capture Ref, or completion authority.

An ordinary composition is:

```text
state-bearing request producer -> Directory -> Select -> Encode JSON
                                              path = ['entries', 0, 'path']
```

Use the existing node-library Select and Encode JSON definitions with their own
retained code sources. Runtime checks wiring conservatively: the producer must
declare a compatible request output schema and forward its `state_current`
Observation's `sources` to preserve the consumed state revision. Select refuses
an empty entries array at index 0; the
Directory observation itself succeeds with the complete empty list. For the
example above, Select returns the tagged JSON string `C:\inputs\a.txt` and
Encode JSON returns its JSON text representation.

To capture that file, the host deliberately passes the selected regular-file
path to the separate existing commands:

```python
file_receipt = runtime.invoke({"id": "register-chosen-input", "op": "file.reference",
    "args": {"owner": owner_ref, "path": chosen_path}})
# Check disposition/error before using refs.
capture_receipt = runtime.invoke({"id": "capture-chosen-input", "op": "source.capture",
    "args": {"file": file_receipt["refs"]["file"]}})
captured = runtime.read({"kind": "capture", "capture": capture_receipt["refs"]["capture"]})
```

These are separately authorized registration and content capture operations.
The directory listing does not change the registered-File catalogue, file-watch
polling baselines, or the selected file. A child may disappear or change between
discovery and capture; the later operation applies its own current validation.

## Current reads, deliberate runs and recovery

Construction, publication, placement and wiring enumerate zero directories.
`runtime.evaluate({"node": directory_ref, "port": "value"})` makes one fresh
explicit observation. Repeating a current read observes again without creating
an occurrence, File registration, capture, checkpoint, process, thread or
downstream activation. A value binding to a sink does not activate the sink.

An explicit `execution.submit` targeting Directory's `run` action with
`expected_definition`, `inputs` and `parent` retains that run's exact output,
consumed request revisions and captured code identity. Malformed tagged requests
fail pre-admission with no occurrence. A well-typed request for a missing,
nondirectory or over-limit root can be locally accepted and then retain a failed
execution with null outputs. Acceptance does not mean successful observation.

Correct a state-bearing request through public `state.compare_set`, using its
current `expected_revision`, and submit a fresh command ID. After adding/removing
a child, fresh reads and later deliberate runs reflect the new observation.
The first saved output and consumed revisions remain historical evidence. Close
and reopen the workspace, then use
`runtime.read({"kind":"execution_output","execution":execution_ref,"port":"value"})`
to retrieve that original observation without scanning again. Replaying the
identical accepted command also scans zero directories and creates no occurrence
or sink effect. Reusing its ID with different arguments reports
`command_conflict`. Prior failed evidence remains available after correction.

Directory observations are not atomic filesystem snapshots, watchers, OS-call
latency guarantees or security sandboxes. Trusted Python and ordinary native
path resolution retain their documented host boundaries.

## Verification

Build the exact candidate wheel into a task-owned temporary wheel directory,
install it with `pip install --no-index --no-deps --target` into a separate
temporary target, and put that target on `PYTHONPATH`. Do not install the project
into a shared dependency environment. The tests independently compare installed
`directories.py` bytes to the candidate and require non-null artifact identity.

From the checkout, using the assigned dependency interpreter:

```powershell
C:/wt/.venvs/f6b544f6baafc7423dd9/Scripts/python.exe -B -m pytest tests/test_directories.py tests/test_file_catalog.py tests/test_file_watch.py tests/test_node_library.py tests/test_definitions.py -q -p no:cacheprovider
```

Native link tests record platform coverage separately. Successful symlink creation
requires real file, directory, dangling and selected-root symlink assertions. A
Windows privilege refusal (`WinError 1314`) instead requires unchanged scratch
bytes, no created link and a complete empty observation; it establishes no
symlink classification conformance. Other creation failures fail the test.
Windows also requires a real scratch junction, nonfollowing child metadata and
lexical selected-root resolution. POSIX hosts require a real FIFO classified as
`other`; Windows has no `os.mkfifo`, so junction coverage establishes neither
FIFO nor `other` conformance there. These are explicit platform scenarios, with
no skipped tests. JUnit properties `symlink_coverage` and
`special_entry_coverage` retain the observed coverage. Delegating fault-injection
tests preserve real enumeration and metadata operations while testing closure,
failure and explicit recovery.
