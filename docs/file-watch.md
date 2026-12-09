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

`poll(paths, previous=(), *, max_paths=64, max_bytes=1_048_576)` returns a frozen
`PollResult` with `observations` and `state` tuples. Paths accept text strings or
text `os.PathLike` objects in an iterable. A bare string/path, byte paths, empty
paths, embedded NULs and paths longer than 4096 characters are refused. Paths
become absolute, lexically normalized names, with platform case normalization.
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
| `size_limit` | The file exceeded the byte bound before or during reading. Select a smaller source or explicitly raise the bound. |
| `not_regular` | Select a regular file rather than a directory or device. |
| `unreadable` | An OS read/stat/open error occurred. Check the selected name, access and storage, then poll again explicitly. |

`max_paths` accepts integers within 1..256, and `max_bytes` accepts integers within
0..16,777,216; booleans are refused. The byte bound is **per file**. Each of the
selection and previous-state iterables is consumed at most `max_paths + 1` times,
so infinite inputs are refused without unbounded consumption. Empty selections
are valid. There is no recursive traversal or glob expansion.

Every successful file is hashed on every poll, detecting same-length edits even
if its modification timestamp is restored between polls. Reads use chunks of at
most 65,536 bytes and consume at most `max_bytes + 1` bytes per selected file;
the extra byte detects growth. Before/after handle metadata and final path
identity/size/time checks reject detected changes. Open descriptors close even
on failed reads. Total file bytes read are bounded by
`max_paths * (max_bytes + 1)` per poll, with O(max_paths) result storage and bounded
chunk memory. Results contain digests, not retained source bytes.

Polling is sequential and synchronous. OS calls, especially on remote filesystems,
have no enforced wall-clock timeout. Nonblocking open is requested where available,
and nonregular files are refused, but this is not an arbitrary-device sandbox.
The metadata checks do not lock writers or prove an atomic snapshot: changes
that restore all observable metadata during reading may escape detection, and a
file can change immediately after confirmation. Changes made and reverted between
polls, or deletion/recreation with identical bytes between polls, are not events
this content observer can recover. No filesystem-wide ordering is promised.

## Verification

From a checkout using a development environment with this package available:

```powershell
python -B -m pytest tests/test_file_watch.py tests/test_package.py -q -p no:cacheprovider
```

The file tests use real temporary files for same-length edits, deletion and
recreation, binary/chunked reads, size bounds and duplicate observations. Controlled
hooks around actual OS reads/close create edit, replacement, deletion and growth
races without sleeps. An access refusal is injected at `os.open`; permissions are
platform-specific. A subprocess rejects writes and background/process startup
during import and polling. Package tests rebuild and import all shipped modules
in a fresh installed environment outside the checkout. See
[development](development.md) for isolated wheel setup with a shared interpreter.
