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

## Discover nested inputs

Use `list_directory_tree` for a complete bounded hierarchy beneath one selected
directory. The immediate-list API above remains nonrecursive.

```python
from plaina.directories import list_directory_tree

tree = list_directory_tree(selected_absolute_path, max_entries=256, max_depth=16)
```

For a root containing `z.txt`, `a/deep/b.txt` and `empty/`, the ordered `parts`
are exactly `[['a'], ['a', 'deep'], ['a', 'deep', 'b.txt'], ['empty'], ['z.txt']]`.
The root itself is omitted; directories, including empty ones, are included.
Each entry has exactly `name`, `path`, `parts` and `kind`. For example:

```json
{"name":"b.txt","path":"C:\\inputs\\a\\deep\\b.txt","parts":["a","deep","b.txt"],"kind":"file"}
```

`parts` contains literal basenames relative to the root. Sort order is the tuple
of unmodified Unicode parts; a parent precedes its descendants. Paths use native
separators and lexical joins beneath the normalized selected absolute path.
There is no case folding, Unicode normalization or content revision.

Depth is `len(parts)`. `max_depth` accepts only built-in integers from 1 through
32 and defaults to 16. `max_entries` has the same 1..1024 range and default 256 as
the immediate list, but counts all entries across the entire traversal. A child
beyond either bound refuses the whole result with `size_limit`; an empty
directory at the depth bound succeeds. At most `max_entries + 1` native children
are yielded in total, and every acquired scan iterator closes on success or
refusal. Both the complete tagged request and tagged result must fit
`Limits(max_bytes=65536, max_depth=16, max_values=32768)`. These aggregate limits
are separate from hierarchy depth and Runtime's unchanged independent budgets.

Child metadata does not follow links. File, directory and dangling symlinks are
`symlink`; Windows junctions and other nonsymlink reparse entries are `other`.
Neither is traversed. The deliberately selected root follows ordinary native
resolution, including a root link or junction, while retaining its lexical path.
Before descending into an observed directory, a nonfollowing metadata check
refuses an observed identity/type replacement with `conflict`. This does not
provide an atomic filesystem snapshot or a sandbox against adversarial path
replacement between native operations.

Publish `directory_tree_definition(code)` using the same retained Code procedure
as above. It selects `execute_tree` and declares empty state/defaults, `read`
behavior with `local_read`, a required tagged request, a generic tagged JSON
output and a single null `run` action. The strict request is:

```json
{"kind":"json","value":{"path":"C:\\inputs","max_entries":256,"max_depth":16}}
```

Only `path` is required. The entire request is validated before selected native
access. Construction, publication, wiring, state editing and reopen do not scan.
Compose the existing nodes to choose the exact nested path:

```text
editable request -> Directory tree -> Select -> Encode JSON
                                     path = ['entries', 2, 'path']
```

For the fixture above, Select yields the native absolute path of `a/deep/b.txt`;
Encode JSON yields that path's JSON string representation. Current evaluation
deliberately scans but creates no execution or capture. A downstream effectful
sink stays inert without its own action route. Registration with `file.reference`
and content retention with `source.capture` remain separate deliberate steps as
shown above; tree discovery performs neither and reads no file bodies.

A deliberate Run retains the complete output, consumed request/state revisions
and captured definition/code revisions. Saved output reads after reopen and
replays of the same command identity do not scan. A fresh command identity
observes the current hierarchy. Renaming a nested file or editing the request
does not rewrite prior evidence.

Missing selected roots report `missing_reference`, nondirectory roots
`invalid_selection`, invalid Unicode `invalid_utf8`, and a nested disappearance,
denied scan, metadata or iteration failure `conflict`. Public errors contain no
selected/native path or native exception payload. A later descendant failure
refuses the entire result; no successful prefix is cached. Failed Runs retain
failed evidence with no output. Correct the limit or native problem and submit
a new deliberate Run; there are no hidden scan retries, and prior failures stay
available.

## Wire one file by basename

When the full tree is too large to return, publish `unique_file_definition(code)`
from the same retained module. Its `execute_unique_file` read node accepts this
`request`:

```json
{"kind":"json","value":{"path":"C:\\reports","basename":"manifest.json","max_entries":512,"max_depth":16}}
```

Wire `value` directly to `reference_definition(code).path` (the File registration
node's Text input). With 400 unrelated files and just `incoming/manifest.json`,
preview returns Text `C:\reports\incoming\manifest.json`, even if the tree's
JSON would exceed 65,536 bytes. No tree rows are serialized and no file bodies
are opened. In Python use `find_unique_file(root, "manifest.json", max_entries=512)`.

Both `path` and `basename` are required. Use one nonempty native name, not `.`
or `..`, with no NUL or path components. Matching is literal and case-sensitive,
without patterns or Unicode normalization. The name and resulting File path
each have a 4096-character limit. Only regular files match. The same tree link,
replacement, depth and global entry rules apply, including to unrelated entries.
The optional bounds still default to 256 entries and depth 16.

No match returns `missing_reference`. Two matches return `conflict`: compare
the candidates below or narrow `path` and preview again. A denied branch (`conflict`)
or exceeded scan bound (`size_limit`) also returns no path, even after a match.
Resolve the access problem or adjust the root or bounds before continuing.

Preview does not register or capture anything. Run File registration to resolve
the current path again and register the reference. To retain its contents later,
connect a saved JSON output reader for that registration's `value` to Capture's
`request` and run Capture. Moving the live file after capture does not change the
registration's recorded path input or the captured Text. Discovery does not pin
the native file between these steps.

## Choose between matching paths

Publish `file_candidates_definition(code)` from the same retained module. Its
`execute_file_candidates` node is a `local_read` with the same strict basename
request as unique lookup. In Python, call
`find_file_candidates(root, "manifest.json", max_entries=512)`. With two copies
under `C:\reports`, the node's `value` port returns:

```json
{"kind":"json","value":["C:\\reports\\archive\\manifest.json","C:\\reports\\incoming\\manifest.json"]}
```

The reader keeps only matching regular-file paths, sorted by literal relative
components, not by the joined strings. No match gives `[]`. Unrelated entries
still count toward the tree's entry and depth bounds. A 65th match or a tagged
result over 65,536 bytes gives `size_limit`. A later inaccessible branch gives
`conflict`, not a partial list. Narrow the root or resolve the access problem.

Wire `value` to Select's `input` with `path` set to tagged JSON `[1]`, then
wire Select through `json_to_text` to File registration's `path`. This selects
the incoming path without adding JSON quotes. Preview reads metadata only.
Run the candidates node explicitly to retain its list. A **current** binding
scans again at registration: a missing index gives `invalid_index`, but a new
file can also change which path occupies an index. To choose from the exact
saved list, feed Select from a saved JSON output reader for that Run's `value`
instead. Neither route pins the file contents.

Run File registration and then Capture separately as above. After a move and
reopen, read the candidates Run's `execution_output` and the Capture Ref via
`/api/read` for the original list and text. Preview the candidates node again
to see only the paths that still match.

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

For the nested hierarchy candidate, build with the assigned interpreter using
`-m pip wheel --no-index --no-deps --no-build-isolation --wheel-dir <scratch-wheels> .`,
install that wheel into a distinct scratch target using the flags above, and run
with `PYTHONPATH` selecting that installed target:

```powershell
C:/wt/.venvs/f6b544f6baafc7423dd9/Scripts/python.exe -B -m pytest tests/test_directory_tree.py tests/test_directories.py tests/test_workflow_manifest_location.py tests/test_manifest_candidates.py tests/test_file_reference_action.py -q -p no:cacheprovider
```

Native link tests record platform coverage separately. Successful symlink creation
requires real file, directory, dangling and selected-root symlink assertions. A
Windows privilege refusal (`WinError 1314`) instead requires unchanged scratch
bytes, no created link and a complete empty observation; it establishes no
symlink classification conformance. Other creation failures fail the test.
Windows also requires a real scratch junction, nonfollowing child metadata and
lexical selected-root resolution. The immediate list classifies that junction
as `directory`; the tree classifies it as `other` and never descends. POSIX hosts
require a real FIFO classified as `other`; Windows has no `os.mkfifo`, so junction
coverage does not establish FIFO conformance. These are explicit platform
scenarios, with no skipped tests. JUnit properties `symlink_coverage` and
`special_entry_coverage` retain the observed coverage. Delegating fault-injection
tests preserve real enumeration and metadata operations while testing closure,
failure and explicit recovery.
