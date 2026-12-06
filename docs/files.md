# Files and retained passages

`plaina.sources.FileStore` implements bounded local File/reference, current read,
capture read, immutable owned creation and File rename. It works without plainO.
Referencing or inspecting a File never opens or copies its source bytes. Reading
current content explicitly retains exact bytes; opening a capture uses those bytes
even after the source changes or disappears.

This is the storage module for runtime binding, not a second public runtime. The
installed runtime/package pair, public receipts/change stream, browser actions and
live provider workflow have not been qualified by this module's tests.

## Run the example

From the repository root, on Python 3.13 with the source package on the import path:

```powershell
$env:PYTHONPATH = 'src'
python -B -X utf8 examples/files.py
python -B -X utf8 -m pytest -p no:cacheprovider tests/test_sources.py -q -s
```

The example owns and removes its temporary directory. Expected output:

```text
Current: beta
Retained: βeta
Owned: Research/messages/answer.json
Reopened: βeta
```

An external reference remains at its original path. Owned files use understandable
workspace-relative paths, for example
`.plaina/files/Research/messages/answer.json`. `relative_path` supplies that entire
readable path; the module does not invent a second owner-name registry. Runtime
must choose paths according to its containment model. File identity survives
renaming its final name. Composition/directory renaming needs runtime coordination
and is not supplied here.

## Binding for runtime implementers

Construct `FileStore(workspace_root, workspace_id, byte_limit=1048576)` with the
workspace identity established by the workspace owner. One canonical database,
`.plaina/workspace.sqlite3`, holds this module's `source_*` tables alongside other
workspace tables. It stores targeted File/capture records and content-addressed
immutable BLOBs; it never reads or rewrites a whole workspace/history JSON row.
The File schema has its own version record and does not change SQLite
`user_version`, journal mode, another owner's tables or workspace configuration.

| Python operation | Input and result |
| --- | --- |
| `handle(op, args, operation_id=command_id)` | Canonical arguments for `file.reference`, `file.create`, `source.capture`, or File `object.rename`; returns named public Refs. |
| `read(request)` | Canonical `file_current` or `capture` ReadRequest; returns the pinned Observation shape. |
| `inspect(ref)` | `(revision, detached_body)` for one File or capture; runtime wraps this in its Snapshot with its own cursor. No source/body read. |
| `retain(data, file=None, selection=None, parent=None, derived_from=())` | Internal exact-byte retention for bytes already consumed by runtime; returns a capture Ref without rereading a path. |
| `recover()` | Complete pending File filesystem/metadata publication or raise with the journal preserved. Construction calls this too. |

`handle` returns `{"file": Ref}` for reference, `{"file": Ref, "capture": Ref}`
for create, `{"capture": Ref}` for source capture and `{"target": Ref}` for
rename. Create requires `encoding="utf-8"` and `immutable=True`. It publishes an
initial capture with the File; no later append/overwrite/delete API is enabled.
External rename is refused. Rename checks `expected_revision`, does not replace a
destination and changes only File metadata/locator, retaining all capture refs.
Invalid destination names reject with `invalid_command` before staging or
journaling, so retained reads and fresh workspace opens remain usable. Each path
component allows at most 255 UTF-16 code units on Windows (a supplementary
character uses two), or 255 filesystem-encoded bytes on other platforms. Owned
relative paths also retain their 1024-character limit. Windows absolute owned
paths must be shorter than 32767 UTF-16 code units; long-path-capable Python and a
local filesystem supporting these limits are required. Reserved device names,
including superscript COM/LPT aliases, trailing dots/spaces and invalid punctuation
are refused. Shorten or change the name, then submit again.

Runtime owns owner existence/authority checks, its object namespace, global command
identity/fingerprints, receipts, change hints, Snapshot cursors and all state CAS.
Validate an owner before calling `handle`; this module verifies only Ref shape and
workspace. Generated File/capture identities use `file-`/`capture-` UUID tokens.
Route File inspection/rename to this module, not a mirrored object row. There are
no chat tables, user-code callbacks, model calls or background recovery services.

For successful public commands, record runtime receipts only after `handle`
returns. Runtime must check its existing command receipt **before any fresh
resolution**. This module retains only operation fingerprints/result refs and a
filesystem journal: retrying the same File operation id recovers and returns the
original refs, even if a crash happened after File publication but before runtime's
receipt commit. A changed request under that id gives `command_conflict`.
Runtime must serialize workspace command admission and commit its own receipt/change
facts; module replay records do not implement global command deduplication or an
atomic File-plus-state transaction. Publish an owner reference list by a separate
owner CAS after these artifacts exist. A conflict can leave unreachable retained
artifacts. Such artifacts are not proof the owner list was published.

`SourceError.error` is a canonical Error with `code`, `message`, `refs`, `evidence`.
The runtime translates it to Failure/rejected Receipt where no publication is
pending. A `conflict` during pending publication requires reconciliation/recovery,
not a false assertion that no physical effect occurred. SQLite errors remain
visible exceptions with their original cause. No module method returns a public
Receipt or claims a cursor. The runtime binding was proposed to the owning
dispatcher; actual runtime pairing is still pending.

## Bytes, revisions and limits

Public text uses strict UTF-8. Surrogates, invalid encodings, non-integer offsets
(including bools, floats and integer subclasses), reversed/out-of-bounds selections
and excess bytes reject before capture publication. There is a configurable
per-body/read cap within 0..1 MiB; a current read asks for at most cap+1 bytes and
requires a regular file. Selection does not bypass the whole-source byte limit.
The runtime separately owns cumulative execution/retention budgets.

Selections are zero-based half-open **Unicode code-point** intervals. For
`alpha\nβeta\n`, `[6,10)` selects `βeta`. Captures keep the complete original bytes,
encoding, full-body SHA256 and optional selection. `read(capture)` defaults to that
saved selection; an explicit selector addresses the complete retained text.
Source observations expose the applied selection and full-body digest. File
metadata revisions are independent from content revisions, which use SHA256.
CRLF, empty sources and supplementary Unicode characters are retained exactly.

`retain` materializes explicit derivation iterables once, preserving order and
duplicates, and validates all referenced captures/bodies. It allows at most 256
references and consumes at most 257 items to detect excess. A parent must belong
to the same File (or both have no File). Iterator failures, missing references and
invalid parents publish nothing. Derived captures do not acquire governing-state
authority by being retained.

A current read compares handle metadata before/after reading, then pathname
identity/size/mtime after closing. On Python 3.13 Windows, handle ctime and pathname
ctime have different semantics, so ctime is compared only between handle samples.
An observed mutation gives `source_changed`. Equal-size/equal-mtime edits between
calls are still read/hash-checked afresh. These checks do **not** promise an atomic
snapshot against an uncooperative in-place writer: a write can evade metadata
checks or occur after the last check. A digest identifies the bytes observed, not
an authoritative latest external revision. Runtime owned-content writes are
disabled; detected out-of-band owned changes give `integrity_error`.

Capture reads never consult a current locator. A missing record/body gives
`capture_missing`; wrong addressed bytes give `integrity_error`. SQL triggers
reject update/delete of retained bodies and captures. No capture deletion, garbage
collection, automatic migration or legacy-store cleanup is implemented. Unknown
File schema versions and known old source-store layouts are refused unchanged;
use the original reader or a new workspace. Other workspace owners remain
responsible for checking their own schema before binding this module.

## Publication and recovery

Creation validates/encodes first, writes and fsyncs a unique staging file, then
co-commits its retained body and a small pending publication record. Recovery
hard-links that stage to the owned destination without overwrite, then publishes
File, initial capture and result refs in one SQLite transaction. The stage is
unlinked after commit. A hard-link-capable local filesystem is required; failure
is explicit, with no copy/overwrite fallback.

Rename journals relative old/new paths, the expected digest and the original
filesystem device/file identity. Windows uses
native non-overwriting rename; other platforms use no-clobber link/unlink. Recovery
recognizes a completed physical move by that identity, verifies exact bytes and
commits the locator and metadata revision. Creation requires its original staging
file; an already published target must be the same physical file as that stage.
Missing staging files or changed rename identities give `conflict` with unknown
publication ownership, even if destination bytes match. Recovery preserves the
journal, destination and retained captures for explicit reconciliation. Existing
different destinations are conflicts; case-only
rename/case collisions, portable reserved names, path escapes, symlinks and
junctions in owned paths are refused. These are checks within a trusted local
workspace, not protection against hostile processes racing filesystem components.
Paths in journals are relative so an offline directory move preserving filesystem
identity can recover. Copying a pending rename workspace changes identity and
requires reconciliation; finish recovery before copying. Pending rename journals
from the earlier format have no identity evidence: they can recover while the
original source remains, but a missing source requires reconciliation. No schema
rewrite or automatic adoption of an unverified destination is performed.

All ordinary File operations are fenced while a journal remains. Recovery uses
the local SQLite writer lock while checking/moving the bounded file and publishing
metadata, so cooperating writers cannot run two recoveries at once. Current
source reading, encoding and initial stage fsync happen outside writer
transactions. The recovery transaction includes bounded filesystem work; it is
not a network/UI transaction and should be called off the UI event loop. Windows
sharing denial leaves the pending record and original bytes intact. Release the
handle/access conflict, then explicitly reopen/recover. Never blindly delete a
pending record or overwrite its destination.

If an older writer already journaled an invalid destination, this reader refuses
that name and preserves the journal. Preserve a backup of the workspace, stage,
source and destination before repair. Have the owning runtime/operator reconcile
the recorded operation and filesystem evidence; this module supplies no journal
editing/cancellation API. Restoring a verified original stage/source or removing
a separately identified foreign obstruction can allow `recover()` to proceed.
Equal bytes alone are insufficient to identify an original. Do not delete a
journal or recreate its source from retained bytes merely to bypass the fence.

The filesystem operation and SQLite commit are **not** one atomic transaction.
Process-exit tests cover before/after journal, physical publication and metadata
commit. No receipt should announce acceptance before recovery completes. A crash
before journal creation, or after commit before stage cleanup, can leave an
unregistered stage; it is preserved for inspection, not silently deleted. A
different physical destination is never adopted merely because it has the same
name. Pending conflicts need manual reconciliation while retaining the journal.

SQLite commits use its normal local durability policy; this module does not tune
another owner's connection settings. File fsync and SQLite recovery are not a
claim of parent-directory fsync, filesystem/database power-loss atomicity,
network-share/cloud-sync safety or multi-owner transactions. Corrupt journals,
lost staging files or hostile filesystem edits can require manual recovery.

## Verification boundary

Tests use real temporary UTF-8 files, native component-limit refusals and positive
controls, missing stages and equal-byte foreign destinations, independent SQLite
byte readback,
fresh hidden child processes, process-exit barriers, an actual Windows deny-delete
handle, same-size edits, and a positive-control SQLite writer lock. The exact
expected Unicode/CRLF bytes and selections are independent literals. Damaged body
tests deliberately remove SQL guards to check missing/corrupt retained evidence;
normal operations keep those guards armed.

Growth checks use 8/32/128 distinct 4 KiB bodies, independently verify retained
totals of 32,768/131,072/524,288 bytes, and compare actual SELECT/fetched/bound/write
counts for selected operations. They establish that ordinary work does not
deserialize/rewrite retained history. Reading/hashing/comparing the selected body
still costs its size. SQLite B-tree/page/journal I/O, directory collision checks,
cold/warm latency, RSS, lifetime quotas and long transcript scaling are not measured
or promised. No disk crawl, paid model or CAD operation is involved.

The contract pin for records/operations is interface SHA256
`e30c041e48703339a64c84fc817d5ed79d9ce14004eb0f98ff8e048f7c88dfa3`
with contract delta
`090e4ed934cc454c8b20855b354b989c73d6be51da2f40ce85f014a598d70704`.
The targeted SQLite/content-addressed retention mechanism was studied from source
correction `53560decfa91ea28d260cfd2fc17f1df65e2bee3`; experiment namespaces,
whole-row state ownership and its byte-offset selector were not adopted. This
module's tests do not establish public runtime/receipt/CAS integration, an installed
plainA/plainO wheel pair, browser interaction or live-provider conformance.
