# Workspace storage compatibility

`open_workspace(path)` stores workspace records in
`path/.plaina/workspace.sqlite3`. SQLite's `user_version` selects the workspace
format before persistent initialization:

- A new database or an empty version-0 database is initialized as version 2.
- Version 1 migrates to version 2 by deriving the pending-execution index without
  rewriting original object or revision evidence.
- Version 2 opens directly. Successful initialization uses WAL journal mode.

On a supported reopen, unfinished executions are marked interrupted in batches
of at most 32. Possible dispatch remains unknown; opening does not replay it.
Completed execution outputs remain readable without resubmission.

## Refused formats

Unsupported versions raise `ApiError` with code `invalid_version` and message
`Unsupported workspace format`. Version 0 with any non-internal application
schema object in `sqlite_master` is nonempty and raises the same code with message
`Unversioned workspace records require their original reader`.

This tightens compatibility: a view-only database (for example, `foreign_view`)
and application tables such as `sqliteBackup` or `SqLiTeBackup` are refused.
Only names beginning with the literal internal prefix `sqlite_` are excluded;
the underscore is a literal character, not SQL `LIKE`'s single-character wildcard.
The error does not include supplied schema names or values.

These checks run before changing journal mode, creating workspace schema,
assigning workspace identity or recovering executions. A refused database keeps
its contents, format version and journal mode, including an existing DELETE
journal mode. Repeating the refused open does not initialize or migrate it.
Use the original compatible reader to inspect or recover the stored records,
or choose a fresh destination for a new workspace. Changing the version number
or deleting foreign schema is not a supported conversion procedure. The error
codes and foreground lock semantics are unchanged.

Foreground ownership remains a separate boundary: opening first acquires the
existing `.plaina/host.lock` OS lock and may create or initialize that lock file.
Another foreground host is excluded even before format admission. Failed
construction releases ownership so a compatible reader can subsequently open
the workspace. Lock-file activity is separate from database preservation.

This behavior does not add a storage format, automatic downgrade, arbitrary
corrupt-schema repair or a physical power-loss recovery guarantee.
