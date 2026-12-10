# Explicit presentation autosave

Serve the installed `plaina/web/autosave.js` and `autosave.css` assets to embed a
JSON presentation editor. The host supplies a snapshot and load/save callbacks
backed by [ViewStateStore](view-state.md). Construction and editing do no I/O.
The host must call `requestSave()` or enable autosave before any publication.
There is no built-in HTTP server, storage path, execution callback or background
worker. This component saves presentation only, not definitions or node drafts.

```html
<link rel="stylesheet" href="./autosave.css">
```

```js
import { createAutosaveView } from './autosave.js';

// Host-provided storage operations; these names are not built-in network APIs.
const view = createAutosaveView({
  snapshot: await presentationStorage.load(),
  load: () => presentationStorage.load(),
  save: (state, options) => presentationStorage.save(state, options),
  onError: ({ code, operation }) => showPresentationError(code, operation),
  debounceMs: 300,
});
container.append(view.element);

saveButton.onclick = () => view.requestSave();
autosaveCheckbox.onchange = () => view.setAutosave(autosaveCheckbox.checked);
// Canvas layout/tab/panel edits can use the same buffer as the JSON editor.
view.editDraft({
  tabs: ['page-notes'], active_tab: 'page-notes', selected_node: 'node-text',
  viewport: { x: -125.5, y: 48, zoom: 1.25 }, panels: { inspector: true },
});
```

The editor renders literal JSON. It preserves invalid input with a correction
message; it never interprets saved references as HTML, commands or definitions.
Wire the host's save and autosave controls explicitly. Opening a workspace,
restoring a view or rendering a snapshot must not be mapped to Play or submission.

## Storage and revision contract

`snapshot` and `load()` results are `{ state, revision }` from ViewStateStore.
The initial snapshot is a saved baseline, not an old unsaved draft to replay.
An absent store has revision `null` and defaults; it displays “Presentation not
saved” until an explicit save or an enabled edit is published. Supplying
`autosave: true` enables future edits without saving merely on construction.

`save(state, { expected_revision })` must call
`ViewStateStore.save(state, expected_revision=expected_revision)` on the host and
return its new snapshot only after publication succeeds. Both operations may be
synchronous or return Promises. Map `ViewStateError.code` to a rejected error's
`code`; map native I/O failures to `code: 'io'`. Do not implement comparison in
JavaScript, omit the expected revision, or substitute localStorage for the store.
The store owns schema validation, locking, atomic replacement and persisted
revision generation. Its filesystem durability limits still apply.

The component owns one detached draft. `editDraft(state)` accepts a JSON object,
with bounded size/depth/value count; unsupported values throw before replacing
the buffer. ViewStateStore remains authoritative for the presentation schema and
full envelope limits. The textarea also accepts invalid JSON while it is edited,
but such text cannot be published. Editing does not validate target existence.

At the textarea boundary, raw JSON has a separate 1 MiB (1,048,576 UTF-8 bytes)
scan budget, allowing indentation and escaped spellings without charging them
against the existing 65,536-byte compact-state limit. Saved states remain editable
in the component's own pretty formatting, even when that text exceeds 65,536 bytes.
ViewStateStore still owns the full persisted-envelope limit. Text is scanned
before parsing can discard duplicate members. Each object's decoded property
names must be unique, even when duplicate values are equal. For example, `x`
and `\u0078` name the same property. This rule applies to root and nested objects;
the same name in separate objects is valid. Quoted punctuation, escaped quotes
and backslashes are string contents, and `__proto__` is an ordinary literal name.
This local check does not replace ViewStateStore's schema validation.

`readDraft()` returns detached `{ state, text, revision, expectedRevision, dirty,
error }`. Invalid JSON, including duplicate names, has `state: null`, retains its
exact `text` for correction, and reports only a sanitized `invalid_state` error.
It stays dirty without invoking save or load, even with autosave enabled. The local
numeric `revision` increases on every edit, including equal bytes; it is separate
from the opaque persisted `expectedRevision`. Only the captured local revision
becomes saved when a save succeeds. Later edits remain dirty even when their
bytes match the saved proposal. Callers must not mutate returned snapshots and
expect an edit; use `editDraft` instead.

`requestSave()` publishes immediately, without debounce, and returns a Promise
of a boolean outcome. Already saved drafts need no publication. An unchanged
default snapshot with revision `null` can be explicitly saved. At most one
load/save operation is active per view. Another save request during a save
coalesces into a later save of the latest draft after the first succeeds.
The returned Promise waits for this requested follow-up too, and returns `false`
if an error or cancellation prevents it from saving the requested revision or a
later one. An invalid current draft returns `false` immediately, even while an
older valid draft is being saved; success of that older save is a separate outcome.
Its acknowledgement can advance the expected storage revision, but cannot clear
a newer duplicate-containing draft's error or dirty state, or publish a cancelled
follow-up. Correct the document through the editor, then use Save; with autosave
enabled and no storage failure, the corrected valid edit saves after its debounce.

Enabled autosave resets a single timer after each valid edit, with an interval
of `debounceMs` milliseconds (default 300; a nonnegative integer up to
2,147,483,647). It coalesces edits rather than comparing content bytes.
An automatic request that becomes due during a save waits for that publication.
A newer edit resets its deadline for the full interval, even if an earlier
automatic follow-up was already due. An explicit save request still proceeds as
soon as the active save finishes, including edits made while it was waiting.
`setAutosave(false)` cancels the timer and any queued follow-up; it cannot undo a
publication already in progress. `requestSave()` cancels the debounce timer.

## Failure, recovery and restore

Save failures keep the draft, its local revision and the prior expected storage
revision. A stale revision cannot overwrite the newer file. The status displays
a recovery action, and `onError({ code, operation })` reports `save`, `restore` or
`edit` failures. Codes include ViewStateStore's codes, `io`, `unsaved` and
`superseded`; unknown exceptions become `io`. Error reporting contains neither
draft contents nor native exception messages. Supply an `onError` handler that
does not throw.

A storage error pauses automatic retries. Fix the cause and explicitly call
`requestSave()` or `setAutosave(true)` with a valid JSON draft to retry. Local JSON
validation errors do not clear this pause: invalid text shows its correction
message, and correcting it reveals the retained storage error without saving.
A successful explicit restore clears the storage error without saving its result.
A conflict requires reconciliation,
not replacing the expected token behind the view's back. To merge, keep a copy of
`readDraft()`, inspect the current snapshot through the host, then explicitly
restore and apply the merged presentation with `editDraft`. To discard the draft,
explicitly restore the saved presentation:

```js
const retained = view.readDraft(); // Host retains this if it still matters.
const restored = await view.restore({ discardDraft: true });
if (restored) {
  // Optionally apply a host-reviewed merge of retained.state with the loaded state.
}
```

`restore()` loads only the saved presentation. It refuses a dirty buffer unless
`discardDraft: true` is supplied. Edits made while loading supersede the result;
the newer draft survives with `superseded`. Failed or malformed loads keep the
buffer. Restore cancels scheduled saving and never saves its result, edits a
definition, executes a node or submits a command. Missing referenced targets are
the host renderer's responsibility.

If acknowledgement was lost after replacement, the outcome can be unknown.
Reload and reconcile with the saved snapshot. An explicit retry still uses the
old expected token and cannot silently overwrite an intervening publication.

`destroy()` cancels timers/listeners and removes the element. It performs no final
save, discards no draft through storage, and cannot cancel host I/O already in
progress. `readDraft()` remains available, and a pending operation still updates
the retained buffer's save/error observation. The host must retain unsaved drafts
before navigation or destruction; page loss does not recover them automatically.
Reopening starts from the saved snapshot only.

## Verification

From the checkout with Python 3.13+, the declared development dependencies,
Node.js 22+ and Chromium installed:

```powershell
node --test tests/browser/test_autosave.mjs
python -m pytest tests/test_view_state.py tests/test_serialization.py -q
```

The browser suite uses `python` from `PATH` on Windows and `python3` elsewhere;
it does not require a checkout-local `.venv`. To select a virtual or shared
dependency environment, set `PLAINA_AUTOSAVE_PYTHON` to its supplied interpreter.
An explicit selection is authoritative; a missing interpreter or dependency fails
the suite. The browser suite builds a wheel in a temporary source copy,
installs it with `--target` into private scratch storage, compares the installed
JS/CSS bytes, removes the build source, and serves only the installed assets.
It never installs into the shared environment. Windows scratch stays under
`C:/tmp/`. Set `PLAINA_BROWSER` to an explicit Chromium executable if Chrome/Edge
cannot be found at the usual locations. Missing prerequisites fail the suite.

The suite drives real browser input, host save controls and checkbox activation.
Its fixture invokes the installed ViewStateStore in fresh Python processes with
real temporary files. Readback checks the JSON envelope independently. Conflict
checks publish through a second store caller; write-failure checks inject only
the replacement syscall. Controlled save/load barriers cover later edits and
late acknowledgement. Before/after SQL dumps and execution counts prove that
presentation actions leave seeded workspace records unchanged; independent
binary sentinel readback also checks that effect bytes remain unchanged. Duplicate
draft checks cover exact retained input, explicit and debounced correction, failed
storage retries, independent views and retained editors after destruction. Near-limit
saved documents exercise edits in the component's own formatting through explicit
Save and debounce, with scratch request files avoiding Windows command-line limits.
The fixture HTTP transport is test-owned; it is not a production host, a browser
application or a power-loss durability guarantee.
