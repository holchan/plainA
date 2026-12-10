# Local workspace presentation state

`plaina.view_state.ViewStateStore` explicitly loads and saves a separate local
JSON file containing ordered tabs, the active tab, selected node, canvas viewport
and panel visibility. It does not open a workspace, resolve objects, edit
definitions or drafts, publish execution, or send requests. Closing a tab never
deletes its target. Import and store construction have no file or network effects.

## Use

```python
from plaina.view_state import ViewStateError, ViewStateStore

store = ViewStateStore("example-workspace/.plaina/view.json")
snapshot = store.load()
snapshot.state["tabs"] = ["page-notes", "page-files"]
snapshot.state["active_tab"] = "page-notes"
snapshot.state["selected_node"] = "node-text"
snapshot.state["viewport"] = {"x": -125.5, "y": 48, "zoom": 1.25}
snapshot.state["panels"] = {"inspector": True, "telemetry": False}

try:
    saved = store.save(snapshot.state, expected_revision=snapshot.revision)
except ViewStateError as error:
    if error.code in {"busy", "conflict"}:
        current = store.load()  # Reconcile current.state with the unsaved draft.
    else:
        raise
else:
    assert store.load() == saved
```

The caller chooses the file path and owns the editable draft. `load()` returns a
`ViewSnapshot(revision, state)`. If the path is absent, it returns revision `None`
and fresh defaults without creating directories: empty tabs, no active tab or
selection, viewport `{x: 0, y: 0, zoom: 1}`, and empty panels. Each snapshot is
detached; editing it does not autosave. `save(state, *, expected_revision)` returns
a new detached snapshot only after replacement succeeds. The revision argument
is mandatory; `None` means create only. Every save gets a new opaque revision,
even for equal state. Do not manufacture tokens or substitute an execution revision.

IDs are opaque strings scoped by the caller to this workspace. The store retains
references without checking that targets still exist. The renderer owns missing
target handling and must not execute work during restoration. There is no browser
binding, automatic saving, event stream, archive hook or background process here.

## Compose a saved presentation observation

`view_state_definition(code)` declares an ordinary `read` leaf with
`effects=["local_read"]`, empty instance state and no defaults. Retain this
module's exact UTF-8 source through FileStore and pass its public Code record
(source capture, SHA-256 and installed artifact identity). The factory detaches
that record and selects `execute_load` through the existing Python leaf ABI.
Publish, place and wire it using ordinary Runtime commands; those steps read no
presentation files. The ports are:

| Port | Contract |
| --- | --- |
| `run` | One null action input; deliberately retain this reader's observation. |
| `request` | Required single tagged JSON object value. Its payload has exactly `path`. |
| `value` | Single generic tagged JSON value, matching Select/Encode JSON ports. |

For example, on Windows select this absolute path (on POSIX use an absolute
native path such as `/work/example/.plaina/view.json`):

```json
{"kind":"json","value":{"path":"C:\\work\\example\\.plaina\\view.json"}}
```

The exact output envelope for the example saved presentation is:

```json
{"kind":"json","value":{"path":"C:\\work\\example\\.plaina\\view.json","revision":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa","state":{"tabs":["notes-東京","files-é"],"active_tab":"files-é","selected_node":"node-text","viewport":{"x":-125.5,"y":48,"zoom":1.25},"panels":{"inspector":true,"telemetry":false}}}}
```

Compose an editable ordinary request producer -> reader -> Select with
`path={"kind":"json","value":["state","tabs",1]}` -> Encode JSON. Select returns
`{"kind":"json","value":"files-é"}`; Encode JSON returns the text value
`"files-é"`, including its JSON quotes. Select can similarly project `viewport`
or panel visibility. IDs that look like references remain literal strings; the
reader never dereferences them or loads their target code.

The selector must be a built-in, nonempty strict-Unicode absolute string without
NUL, at most 4,096 code points and 16,384 UTF-8 bytes. The reader normalizes it
lexically using native absolute-path/normpath semantics without resolving
symlinks or using the current directory. It validates and detaches the complete
request before native access using public strict serialization limits of 65,536
bytes, 16 container levels and 16,384 value/key occurrences. Each valid evaluation
delegates to one real `ViewStateStore.load()`. Native file bounds remain 65,536
bytes, eight levels and 4,096 values. The complete tagged result must fit the
adapter limits as well as the unchanged Runtime Observation limits; a native
snapshot that fits its own file budget can still exceed the adapter envelope.
It fails visibly rather than being truncated.

An absent file succeeds with `revision=null` and exactly the existing defaults:
empty tabs, null active tab/selection, viewport `{x:0,y:0,zoom:1}` and empty panels.
It creates no parent directory, file, writer lock or stage. Empty saved tabs,
false panel visibility, null selection and signed numeric zero remain data.
Corrupt, unsupported and unreadable files never become this absent result.

Current evaluation reads the current file on every request, creates no execution
and changes no workspace rows or native bytes. Editing the selector submits
nothing. Explicitly submit this reader's `run` action to retain only its exact
output and consumed request/code evidence. Downstream consumers and connected
effects stay inactive until separately submitted. The native revision is ordinary
observed data, not a Source, Capture digest, Runtime revision or permission to save.
Runtime retains genuine consumed request provenance and the reader's captured code.

A host may separately call the existing revision-checked `save` to change the
native presentation. A fresh current evaluation and a fresh explicit command ID
then observe that new revision/state. Earlier retained output stays exact. After
changing or deleting the native file, close/reopen the workspace and use
`runtime.read({"kind":"execution_output","execution":receipt["refs"]["execution"],
"port":"value"})` to inspect the original saved output without rereading the
presentation. Replaying the original accepted command returns its original
receipt without another read, occurrence or effect. Changed arguments under the
same command ID remain `command_conflict`.

This format contains presentation IDs, viewport and panel visibility. It contains
neither graph topology nor the separate browser-workspace document. Observing it
does not restore/adopt views, save drafts, acquire a writer lock, load target code
or submit consumers.

### Node errors and explicit recovery

The node exposes fixed payload-free public ApiErrors; paths, native diagnostics
and file contents do not appear in its errors. The direct store's exception
contracts below remain unchanged.

| Node code | Boundary and correction |
| --- | --- |
| `invalid_selection` | Malformed request or path. Correct the request to exactly one valid absolute `path`. |
| `invalid_utf8` | Invalid selector Unicode. Supply Unicode scalar text. |
| `size_limit` | Adapter request/path/result resource excess. Reduce the request or deliberately select a smaller saved presentation; no partial snapshot is returned. |
| `invalid_state` | Native corrupt document, including its file-budget failures and an opened nonregular object. Preserve/correct the scratch file or select an ordinary compatible file. |
| `invalid_version` | Native incompatible format/version. Choose a compatible saved presentation. |
| `conflict` | Native OSError, including access refusal and Windows directory-open refusal. Resolve access or correct the selected path. |

Missing or wrongly tagged inputs are refused by Runtime before admission and
create no execution. A well-typed object with a malformed selector, or a native
read/result failure, is locally accepted and retains a failed execution with null
outputs and its original consumed request. Local acceptance does not mean the
read succeeded. Explicitly correct the request or scratch file and submit a fresh
command ID. Preserve the original failure evidence; retrying its accepted ID
returns its original receipt. Reopen and inspect either execution independently
of the current file. The node reuses the direct store's nonregular/FIFO behavior
below; it adds no OS latency guarantee.

## Version 1 format and bounds

The UTF-8 JSON envelope has exactly `format: "plaina.view-state"`, `version: 1`,
`revision` (32 lowercase hexadecimal characters), and `state`. State has exactly:

| Field | Accepted value |
| --- | --- |
| `tabs` | Ordered list of at most 256 unique tab IDs. |
| `active_tab` | `null` or one of the tab IDs. `null` is allowed with open tabs. |
| `selected_node` | `null` or a node ID; no target existence check. |
| `viewport` | Exactly `x`, `y`, `zoom`: finite numbers, excluding booleans. Coordinates are canvas units within ±1,000,000,000; zoom is a scale factor within 0.01–100. |
| `panels` | Map of at most 64 panel IDs to actual booleans; empty means no saved preferences. |

IDs contain 1–256 UTF-8 bytes and no C0 controls or DEL. The complete envelope is
limited to 65,536 bytes (including whitespace), eight container levels and 4,096
value/key occurrences. Save validates and detaches before any file changes.
Read requests at most the byte limit plus one byte. Duplicate JSON keys, invalid
UTF-8/Unicode, non-finite numbers, extra fields and unsupported values are rejected.
The reader never partially accepts, automatically migrates, resets or overwrites
an unreadable file. There is no arbitrary execution payload field.

## Conflicts, errors and recovery

`ViewStateError` exposes `code` and `reason`; neither echoes saved/proposed values.

| Code | Meaning and next action |
| --- | --- |
| `invalid_state` | Proposal violates the schema or budgets. Correct it; disk state is untouched. |
| `invalid_revision` | Expected token has the wrong type or syntax. Use the token returned by load/save. |
| `busy` | Another writer holds the OS lock. Retain the draft and retry explicitly after that writer finishes; reloading may reveal a conflict. |
| `conflict` | File revision changed, disappeared or was created since the caller's snapshot. Reload and reconcile; there is no unconditional overwrite operation. |
| `corrupt` | Invalid document, schema, encoding, budget or nonregular opened object. Preserve it for diagnosis and explicitly restore a known-good backup or correct the path. |
| `incompatible` | Unsupported format/version. Preserve the file and use a compatible reader or explicitly choose a different path. |

Native I/O failures remain `OSError` (for example, permissions, disk full or
Windows sharing denial). Resolve the filesystem problem while retaining the
draft. Saves also refuse existing corrupt/incompatible files even when the
expected revision is `None`.

Loads and revision-checked saves refuse an opened nonregular object with
`ViewStateError(code="corrupt", reason="not_regular_file")` before reading payload
bytes. On POSIX, the native open is nonblocking so an existing FIFO with no writer
is refused without waiting for a peer. Refusal leaves the FIFO intact and creates
no staged snapshot; a save can create its normal sibling lock file and releases
the lock on failure. Retain the draft and explicitly select an ordinary file path.
If removing a scratch FIFO is appropriate, its owner must do so explicitly; the
store never removes or replaces it as recovery. This boundary does not protect
against arbitrary devices, hostile writers, network filesystem stalls or symlink
races outside the trusted local filesystem contract.

All cooperating saves lock the persistent sibling `<filename>.lock` using a
nonblocking OS lock, then read/check the current revision while holding that lock
through replacement. The lock is released on close or process exit. Do not delete
or replace its file while writers may exist. Loads do not create or acquire a lock;
they read a complete old or new file during a successful replacement. A read/open
sharing failure remains visible. Use the same dedicated path for all writers;
direct file edits, symlink aliases and tools that ignore the lock are outside the
concurrent-write guarantee. This is a trusted local filesystem boundary.

A save stages a unique `.view-state-*.tmp` in the destination directory, flushes
and fsyncs its bytes, closes it, and publishes using `os.replace`. A failure or
process crash before replacement preserves the prior file (or absence). Normal
failed attempts remove their own stage. A hard process exit before replacement
may leave a stage for inspection; load ignores it, and there is no automatic
orphan cleanup. Inspect/remove orphan stages only when no save is active.

If the process exits after replacement but before the caller observes the return,
the new complete snapshot can already be published. Reload and reconcile rather
than asserting that the attempted save failed or replaying an old revision. The
file has no revision history/backup beyond the prior state preserved until
replacement; maintain backups separately if needed. Parent-directory fsync and
power-loss durability are not promised. Local atomic replacement/locking is
required; network shares, cloud synchronization, hostile writers and transactions
spanning presentation and workspace records are unsupported.

## Verification

From a checkout with this package importable and pytest installed:

```text
python -B -m pytest tests/test_view_state_node.py tests/test_view_state.py tests/test_serialization.py tests/test_node_library.py tests/test_definitions.py -q -p no:cacheprovider
```

Run this with the exact candidate wheel installed into a task-owned temporary
target on `PYTHONPATH`; do not install into shared dependencies. The node suite
also builds and installs the candidate into its own temporary wheel/target
directories, checks a non-null wheel artifact identity, and independently compares
installed source bytes to the candidate. It retains actual reader and unedited
node-library bytes through FileStore/public commands, composes ordinary JSON
consumers, checks complete SQLite rows and a connected native effect sentinel,
then closes/reopens the workspace and verifies original evidence and replay.
The access-refusal fault case delegates through the genuine load while refusing
its native open. A separate real refusal uses a Windows handle opened without
sharing (POSIX requires a non-root user for the regular-file permission case).
Windows nonregular coverage uses a real directory.

The direct-store tests use real temporary files, independent JSON fixtures, stale and racing
process writers, injected fsync/replace failures, actual process exits before and
after replacement, bounded/invalid input, import-effect auditing and unchanged
workspace SQL records/cursor after view edits. The process tests use local
loopback sockets solely to synchronize the replace window; the store uses no
network operations. POSIX FIFO tests use real `os.mkfifo` objects with no writer,
fresh child interpreters for load/save, a parent watchdog only for hung-test
cleanup, native type/identity and lock checks, and independent JSON readback after
explicit path correction. On Windows the same load/save recovery cases use a real
directory and require its native `PermissionError`, unchanged directory identity,
no stage, and release of the sibling writer lock. No case skips: fixture names in
the collected test IDs distinguish `fifo` from `directory`. Windows directory
coverage does not qualify the FIFO claim. FIFO qualification requires running the
command on a real POSIX filesystem with checkout `src` on `PYTHONPATH`.
These tests establish the local Python persistence boundary,
not a browser restoration or physical power-loss guarantee.
