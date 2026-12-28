# Observe selected files

Call `plaina.file_watch.poll` to inspect explicitly selected paths. It returns
content revisions and changes for a generic trigger consumer to consider. Import
and polling start no watcher, schedule no work, execute no graph and write no
files. The caller owns cadence, baseline retention and any subsequent action.

```python
from plaina.file_watch import poll

paths = ["inputs/notes.txt", "inputs/settings.json"]
first = poll(paths, max_paths=16, max_bytes=1_048_576)
baseline = first.state

# At the next caller-selected tick:
result = poll(paths, baseline, max_paths=16, max_bytes=1_048_576)
for observation in result.observations:
    print(observation.path, observation.status, observation.error)
baseline = result.state
```

Missing paths are valid selections. Create the files separately to observe
`appeared`, edit their bytes for `changed`, and remove them for `missing`.
Reusing the returned baseline with unchanged files produces `unchanged`.
Inspection never submits work; a consumer decides whether a change warrants an
explicit trigger and rechecks current inputs at its own consequence boundary.

## API and state ownership

`poll(paths, previous=(), *, max_paths=64, max_bytes=1_048_576,
max_total_bytes=None)` returns a frozen `PollResult` with `observations` and
`state` tuples. Paths accept text strings or
text `os.PathLike` objects in an iterable. A bare string/path, byte paths, empty
paths, embedded NULs and paths longer than 4096 characters are refused. Reads
use absolute, lexically normalized names without changing case. Generic `poll`
observations and state use platform case-normalized keys for comparison, not
for opening files. Pass the original names in `paths` on each call.
Symlinks are followed during reads but their selected names are retained;
aliases through symlinks or hard links are separate selections. Relative names
use the working directory of that call. Duplicate normalized names are refused.

`FileState(path, revision)` records a confirmed SHA-256 lowercase hex digest of
the complete raw bytes, or `None` for confirmed absence. Empty and non-UTF-8 files
are supported. The `previous` iterable must contain unique `FileState` entries
with normalized absolute paths and valid digests. All selection, baseline and
bound validation finishes before any selected file is inspected. Invalid types
raise `TypeError`; invalid values and exceeded input counts raise `ValueError`.

Each frozen `Observation` contains `path`, `status`, `previous_revision`,
`current_revision` and nullable `error`. Observations preserve selection order.

| Status | Meaning |
| --- | --- |
| `appeared` | A readable file has no prior confirmed content, including recreation after confirmed absence. |
| `changed` | A readable file has a different content digest from its prior confirmed digest. |
| `missing` | The selected path is absent, and absence was not already the baseline. |
| `unchanged` | Confirmed content or confirmed absence matches the baseline. |
| `error` | No current revision was confirmed; inspect the error code. |

Both revisions are `None` for initial absence. On deletion the previous digest
is preserved in the observation and the current revision is `None`. An error
also has `current_revision=None`, but **does not establish absence**. It retains
the prior confirmed `FileState`; an initially failing path has no baseline entry.
Other paths continue to be observed after an individual read error.

Returned state contains only selected paths with confirmed current or prior
state. Deselection drops their baseline entries. Inputs are never mutated, and
there is no module-global cache or persistent store. Discarding state loses
history. Repeating a poll with an old baseline repeats the same change if the
file still has those bytes; passing the latest returned state suppresses that
change as `unchanged`. These are observations, not durable delivery receipts or
globally unique occurrences. Scheduling, command identities, acknowledgement,
deduplication of consumer effects and durable baseline storage belong to callers.

## Read errors and bounds

| Error | Recovery |
| --- | --- |
| `uncertain` | The file changed, disappeared or was replaced during observation. Poll again explicitly; no partial digest became current. |
| `size_limit` | The file exceeded its per-file byte bound before or during reading. Select a smaller source or explicitly raise the bound. |
| `total_size_limit` | This poll exhausted its aggregate read budget before confirming this file. Keep its prior baseline, or omit a new one, then explicitly poll again with a larger budget. |
| `not_regular` | Select a regular file rather than a directory or device. |
| `unreadable` | An OS read/stat/open error occurred. Check the selected name, access and storage, then poll again explicitly. |

`max_paths` accepts integers within 1..256, and `max_bytes` accepts integers within
0..16,777,216; booleans are refused. `max_bytes` bounds each file. The optional
`max_total_bytes` accepts `None` or an integer within 0..4,294,967,552; booleans
are refused. `None` preserves the per-file-only behavior. A supplied aggregate
budget counts bytes actually returned by `os.read` across the whole poll, including
bytes consumed by a read that later proves uncertain or exceeds the per-file bound.
Every read request is capped by the remaining aggregate allowance. If the budget
ends before a file is confirmed, that observation reports `total_size_limit` and
does not publish a partial digest. Later selected files are still observed in
caller order; empty files can be confirmed from stable identity and size metadata
without consuming bytes. The budget is fresh for each explicit call. Each of the
selection and previous-state iterables is consumed at most `max_paths + 1` times,
so infinite inputs are refused without unbounded consumption. Empty selections
are valid. There is no recursive traversal or glob expansion.

Every successful file is hashed on every poll, detecting same-length edits even
if its modification timestamp is restored between polls. Without an aggregate
budget, reads use chunks of at most 65,536 bytes and consume at most
`max_bytes + 1` bytes per selected file; the extra byte detects growth. With an
aggregate budget, no read exceeds its remaining allowance. If a stable file ends
exactly at that boundary, final handle and path metadata plus the used-size check
can confirm it without another read. If identity or size changes during a read,
the observation remains uncertain and retains its prior baseline. Before/after
handle metadata and final path identity/size/time checks reject detected changes.
Open descriptors close even on failed reads. With no aggregate budget, total file
bytes read are bounded by `max_paths * (max_bytes + 1)` per poll; with one, they
are additionally bounded by `max_total_bytes`. Result storage is O(max_paths),
with bounded chunk memory. Results contain digests, not retained source bytes.

Polling is sequential and synchronous. OS calls, especially on remote filesystems,
have no enforced wall-clock timeout. Nonblocking open is requested where available,
and nonregular files are refused, but this is not an arbitrary-device sandbox.
The metadata checks do not lock writers or prove an atomic snapshot: changes
that restore all observable metadata during reading may escape detection, and a
file can change immediately after confirmation. Changes made and reverted between
polls, or deletion/recreation with identical bytes between polls, are not events
this content observer can recover. No filesystem-wide ordering is promised.

## Explicit node

`file_watch_definition(code)` exposes the observer through an ordinary Python
node. Capture the complete UTF-8 source of `plaina.file_watch` in FileStore and
supply its capture reference, SHA-256 and host artifact identity in the ordinary
Code record. The helper returns a detached definition and sets its entrypoint to
`execute`. Runtime validates and retains the source; the captured module runs
its own `poll`, without delegating to a separately installed observer revision.
The default definition keeps its existing input ports. Pass
`include_max_total_bytes=True` to add a required `max_total_bytes` JSON input for
compositions that explicitly choose the aggregate bound.
See [runtime](runtime.md) for source and artifact admission.

The node declares empty instance state and defaults, `behavior="explicit"`,
`effects=["local_read"]`, and a `run` action accepting one null occurrence.
All value ports use the generic envelope `{"kind": "json", "value": payload}`.

| Input | Required payload |
| --- | --- |
| `paths` | Array of absolute text paths, unique after platform normalization. |
| `previous` | Array of complete `{"path": normalized_absolute_path, "revision": digest_or_null}` records; use `[]` deliberately for a first observation. |
| `max_paths` | Integer within 1..256, bounding both selection and baseline counts. |
| `max_bytes` | Integer within 0..16,777,216, bounding each file's raw bytes. |
| `max_total_bytes` | In the extended factory variant only: integer within 0..4,294,967,552, bounding all raw bytes consumed by one poll. |

Supply every input through ordinary resolved value bindings, instance settings
or submitted inputs. There are no implicit input defaults. In particular,
relative paths are refused at this node boundary so a saved request cannot
change meaning with the host working directory. Direct `poll` continues to
accept relative paths.

The `result` output is tagged JSON whose payload is
`{"observations": [...], "state": [...]}`. It preserves every Observation field
and each FileState's `path` and `revision` described above, in selection order.
The complete request and baseline are validated before any selected path is
inspected. Malformed payloads produce the sanitized public `invalid_selection`
error; missing ports and invalid value envelopes are rejected by Runtime.
An individual unreadable, oversized or nonregular selection remains an `error`
observation, retaining its prior confirmed state while other paths continue.

For an open `runtime` with an existing composition reference `owner`, this
example publishes the actual module and explicitly reuses its saved baseline.
It uses the installed host's artifact identity; source-checkout tests do not
establish installed-artifact conformance.

```python
from hashlib import sha256
from pathlib import Path
from uuid import uuid4
import plaina.file_watch as file_watch

def accepted(operation, **arguments):
    receipt = runtime.invoke({"id": uuid4().hex, "op": operation, "args": arguments})
    if receipt["error"] is not None:
        raise RuntimeError(receipt["error"])
    return receipt["refs"]

source_path = Path(file_watch.__file__).absolute()
source = source_path.read_bytes()
file = accepted("file.reference", owner=owner, path=str(source_path))["file"]
capture = accepted("source.capture", file=file)["capture"]
artifact = runtime.describe()["artifact_sha256"]
if artifact is None:
    raise RuntimeError("Publish this example using an installed host artifact")
body = file_watch.file_watch_definition({
    "source": capture, "sha256": sha256(source).hexdigest(),
    "artifact_sha256": artifact, "entrypoint": "execute",
}, include_max_total_bytes=True)
definition = accepted("definition.put", body=body)["definition"]
pinned = {"ref": definition, "revision": runtime.inspect(definition)["revision"]}
settings = {name: {"kind": "json", "value": value} for name, value in {
    "paths": [str(Path("inputs/notes.txt").absolute())],
    "previous": [], "max_paths": 16, "max_bytes": 1_048_576,
    "max_total_bytes": 4_194_304,
}.items()}
node = accepted("graph.edit", composition=owner,
    expected_revision=runtime.inspect(owner)["body"]["graph_revision"], edits=[{
        "kind": "add", "child": {"key": "observe", "definition": pinned,
                                  "settings": settings},
    }])["observe"]

def observe(previous):
    execution = accepted("execution.submit", target={"node": node, "port": "run"},
        expected_definition=pinned["revision"], parent=None,
        inputs={"previous": {"kind": "json", "value": previous}})["execution"]
    result = runtime.read({"kind": "execution_output", "execution": execution,
                           "port": "result"})
    if "error" in result:
        raise RuntimeError(result["error"])
    return result["value"]["value"]

first = observe([])
# Later, after a deliberate user action or external edit:
second = observe(first["state"])
baseline = second["state"]  # Caller-owned data for another explicit submission.
```

Construction, placement and current-value evaluation never poll; evaluation
returns `activation_required`. Each new explicit submission observes once.
Runtime persists the supplied inputs and returned result. Reading that saved
result, reopening the workspace or replaying the same command identity does not
poll again, even if source bytes have since changed. A new command identity
creates a new occurrence and observes current bytes. Obtaining an observation
does not activate a connected effectful consumer.

The returned baseline remains caller-owned data, separate from the node's empty
state cell. The adapter never advances a hidden checkpoint, claims a trigger,
delivers work or starts a watcher. It adds no timer, scheduler, durable queue or
FileStore refresh. Runtime's ordinary input/output retention budgets still apply;
the polling limits do not reserve graph-wide result storage.

## Check a saved capture

To check the manifest used by an earlier report, publish
`capture_watch_definition(code)` with the same retained module and artifact
as above. It selects `execute_capture_watch` and declares an explicit
`local_read` action. Connect a [saved output](saved-outputs.md) reader of kind
`capture` to the `capture` input, selecting the original capture execution and
its `value` port. Alternatively, supply both value inputs directly:

```python
settings = {
    "capture": {"kind": "capture", "value": manifest_capture},
    "max_bytes": {"kind": "json", "value": 1_048_576},
}
```

Preview returns `activation_required`. Submit `run` with a new command ID to
check once. The node inspects the capture and its own File in this workspace;
there is no path or digest override. Foreign references, captures without a
File and workspace-owned Files cannot be polled. `max_bytes` (0..16,777,216)
bounds both the file size and total bytes read. Even for a saved excerpt,
the comparison hashes the **whole file**: editing outside the excerpt counts.

Read the execution's `result` port with `kind="execution_output"`. Its tagged
JSON payload contains `capture` and `file` references, `file_revision` (the
File metadata revision at inspection, not a content hash), `baseline` (the
original full SHA-256), `selection` (the saved range or null) and one
`observation`. Here `observation.path` preserves the registered File spelling,
even when another name has the same case-normalized key. Deleting the registered
file reports `missing` even if that other file still exists. An `error`
with `size_limit` or `uncertain` confirms no current digest. Neither result
replaces the baseline. Correct the problem and explicitly check again.

Replaying the same command or reopening a saved result does not read the live
file. A check retains no new source bytes, starts no provider and authorizes
no later submission. If the change matters, deliberately capture the current
File and select that new identity for subsequent work.

## Check several saved revisions at once

Publish `capture_review_definition(code)` from the same retained module. For
each report, select its original capture execution with a saved-output reader
as above. Wire the readers' `value` ports to `captures` (1–16 bindings, `many`)
and set `max_bytes` as for a single check. Rows follow binding order, not
capture time. Exposed composition inputs can carry these wires. Unlike the
single-capture check, a `captures` setting cannot replace a wire. Disconnecting
the last wire makes the next run refuse with `invalid_selection` before it
accesses a live File. Preview returns `activation_required`.

On `run`, this explicit `local_read` node inspects the captures before polling.
They must refer to **the same external File Ref**. Two registrations of the
same path are different Files, even if their bytes match. The node polls the
registered spelling once under one byte budget, without recapturing or running
the providers.

The `result` JSON contains `file`, `file_revision`, one `observation` and
ordered `rows`. The poll has no single previous revision, so `appeared` means
the file was observed, not that it was newly created. Each row pairs its
`capture` and `selection` with the original whole-file SHA-256 (`baseline`)
and `comparison`. For example, wire an excerpt of `alpha` first and a capture
of `bravo` second. With `bravo` on disk, the comparisons are `changed` and
`unchanged`. If absent, every row says `missing`; on an uncertain or oversized
read, every row says `error` and `observation.error` gives the reason. Neither
case advances any baseline. Reopen the saved result or replay the original
command ID without polling; use a new ID for a fresh check.

## Verification

From a checkout with its `src` directory on `PYTHONPATH`, using the configured
development interpreter (or `python` in an equivalent environment):

```powershell
$env:PYTHONPATH = (Join-Path (Get-Location) 'src')
python -B -m pytest tests/test_file_watch.py tests/test_definitions.py tests/test_runtime.py -q -p no:cacheprovider
```

The runtime regressions require a real installed wheel's artifact metadata.
With a shared dependency environment, build/install the candidate wheel into a
dedicated temporary target as described in [development](development.md), and
append that target after checkout `src` on `PYTHONPATH`. Do not install the
project into the shared dependency cache.

With only the installed target on `PYTHONPATH`, run
`python -B -m pytest tests/test_workflow_file_freshness.py tests/test_manifest_revision_review.py -q -p no:cacheprovider`
for the loopback single- and multi-capture checks, replay and reopen.

The file tests use real temporary files for same-length edits, deletion and
recreation, binary/chunked reads, size bounds and duplicate observations. Controlled
hooks around actual OS reads/close create edit, replacement, deletion and growth
races without sleeps. An access refusal is injected at `os.open`; permissions are
platform-specific. A subprocess rejects writes and background/process startup
during import and polling. Node tests publish the actual retained module through
FileStore and Runtime, use real SQLite persistence and reopen, and count actual
poll/stat/open boundaries for explicit activation, preview, replay and recovery.
They verify complete-byte digests, ordered results, caller-supplied baselines and
downstream inactivity. Node cases copy a closed workspace template containing
the published source and definition, then reopen independent FileStore/SQLite
owners and place fresh nodes. This avoids repeating identical source publication
for each malformed-input case while retaining real validation and persistence.
These checkout tests do not prove wheel isolation; see
[development](development.md) for package checks and isolated wheel setup with a
shared interpreter.
