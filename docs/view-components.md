# Text and output views

`web/components.js` supplies editable browser ES modules for a Text draft, literal
preview, Play options, and plain/raw output. Load `web/components.css` explicitly;
its rules are scoped to these components. There are no runtime dependencies,
network calls, registrations, provider lookups, or automatic submissions.

Status: standalone product source with a browser fixture. Workspace/node
registration, package exports, persistence and real recipient integration remain
with their respective owners. This callable boundary defines only what these
views need; it does not define a graph, state or result protocol for plainA.

## Use

Type in Text and expand Preview to inspect it. Editing, rendering, changing
capabilities, refreshing and reopening do not send. Enter in the editor inserts a
newline. Tab uses normal browser focus order. A short Play click or keyboard
activation submits the visibly selected action once.
Submitting returns focus to the editor for the next draft; asynchronous receipts
do not move focus again.

Click the triangle, hold Play for 450 ms, or press Arrow Down on either control to
open options. Opening, choosing and dismissing options never submit. Choosing an
option labels Play and returns focus there; a separate Play submits. Arrow keys,
Home and End move between available options; Escape closes them and returns focus
to the triangle. Unsupported actions remain disabled with a visible reason. No
supported action silently replaces an unsupported selected action.

Host embedding example (the five operations and `actions` are supplied by the
embedding application, not built-in plainA runtime APIs):

```js
import { createTextView, createOutputView } from './web/components.js';

function mountViews(container, { readDraft, editDraft, clearDraft, submit, actions }) {
  const text = createTextView({ readDraft, editDraft, clearDraft, submit, actions });
  const output = createOutputView();
  container.append(text.element, output.element);
  output.setOutput({ plain: 'Waiting for output.', raw: '' });
  return { text, output };
}
```

Both factories accept a browser `document` and label. `maxLength` defaults to
200,000 UTF-16 code units and must be a positive safe integer. Text accepts a
`clearAfterAccept` boolean (default `true`); use `false` for reusable instructions
that should remain after acceptance. Clearing policy is fixed for that view.

## Draft and operation ownership

The host owns the draft and its revision. The textarea is an editing buffer and
preview is derived text. The view stores no workspace/history and makes no
persistence promises. Supply these synchronous operations:

| Operation | Required host behavior |
| --- | --- |
| `readDraft()` | Return `{text, revision}`: bounded string text and a nonempty string revision. Reads have no submission effects. |
| `editDraft(text)` | Atomically adopt exactly that text with a fresh revision on every edit, even an edit back to equal bytes. Throw on failure without partial mutation. Returning a Promise is unsupported. |
| `clearDraft(revision)` | Atomically compare the current revision and clear only on a match, generating a fresh revision. Return `true` if cleared, `false` if superseded. Throw on failure. The compare and edit must be one host operation. |
| `submit(attempt)` | Perform the actual operation for the captured `{draft: {text, revision}, action}`. Return a receipt or Promise for it as described below. Recheck actual recipient capability/authority at this boundary. |

`actions` is an array of at most 32 `{id, label, supported, reason?}` objects.
IDs are nonempty unique strings, labels nonempty strings, `supported` a boolean,
and unsupported actions require a nonempty reason. IDs are opaque to the view:
queueing, steering and interrupt/stop evidence belong to the host operation.
The first action is initially selected. `text.setActions(actions)` updates the
options, retaining selection by ID when present. This never invokes `submit`.

Call `text.refresh()` after host draft-change events. It returns `false` when
reading fails or the editor has an unsaved failed edit or active IME composition.
Unchanged values retain native undo, focus, selection and textarea identity.
Changed values preserve selection offsets, clamped by the browser. A host change
detected at Play updates the editor and asks for review before a second Play can
submit. Notifications must not echo older revisions back into the host. These
synchronous draft operations are an explicit constraint; async persistence needs
a host-owned edit buffer and visible save failures, not a fire-and-forget adapter.

Failed edits stay in the textarea and disable submission. Further editing retries
the host edit. Refresh will not overwrite that unsaved text. The host must protect
unsaved buffers before destroying views; there is no recovery after page loss.

## Acceptance and reconciliation

`submit` receives a frozen snapshot, not a mutable reference to the current draft.
The host must establish actual admission before returning `{status:'accepted'}`.
Acceptance means admission at the host's declared boundary, not execution or
completion. A status string alone proves no durability. Return
`{status:'rejected'}` only when rejection is established and
`{status:'unknown'}` when acceptance is ambiguous.

Only acceptance calls `clearDraft` with the submitted revision. Later edits,
including identical text with a newer revision, survive. Rejection preserves the
draft. A thrown exception, rejected Promise or malformed receipt is conservatively
unknown. No exception text is echoed into the UI. Clearing failure is shown as
accepted with a clearing error; it never retries submission or pretends rejection.

One submission can await acknowledgement per view while editing remains enabled.
Unknown outcomes also block another submission. The host retains the exact
`attempt` object passed to `submit`, reconciles with the recipient, and calls:

```js
text.resolveSubmission(attempt, { status: 'accepted' }); // or established rejection
```

This returns `true` only for the current unknown attempt and a definite outcome.
Wrong-object, duplicate and stale observations return `false`. The reference is
local correlation, not a durable identity or remote idempotency guarantee. The host
owns real submission IDs, deadlines, cross-view admission, retention, durable
uncertainty and recovery across reopen. A Promise that never settles remains
pending: the view has no timeout, retry, polling or hidden continuation loop.

`text.destroy()` removes the element, listeners and hold timer. It does not cancel
host work. A pending acceptance still invokes the host's revision-checked clear;
an unknown attempt can still be reconciled through its original view handle.
Destroy subscriptions in the embedding host too. Reopening constructs a fresh
view from host state and never replays a submission. A host must keep unresolved
admission fenced across such reopenings.

## Output and rendering limits

`output.setOutput({plain, raw})` requires two strings, supplied by the caller.
Plain/Raw buttons switch views without operating on the producer. Both output and
preview insert literal text; HTML and scripts are never interpreted. This view
does not parse, redact, sanitize terminal bytes, summarize or promote output to
instructions. The host selects appropriate content, including sensitivity policy.

Output keeps the latest two capped strings, with a visible truncation notice.
Invalid updates throw and retain the last valid output. There is one stable output
text node and no accumulated transcript or DOM row per update. The caller owns
the full source, source limits and stream cadence; coalesce high-rate updates
before calling `setOutput`. Limits bound rendered text, not a measured heap or
latency guarantee. `output.destroy()` removes the view and handlers; later output
updates have no effect. Styles do not affect elements outside component roots.

## Provenance and verification

Sources inspected through Engineering's `design/plainA/workbench-registration.json`:
the frozen intake manifest `d460efc6cd1c739b1b1fcc8b572550e88e34364e6f6bad71dc261d6876d6db6b`,
dialogue M064/M068/M069 (reusable Text, hold/triangle options and optional clearing),
and the registered Text experiment at commit
`a8c4d43c3cba725f69dea98c4080775eeac82c00`,
`experiments/plaina/text_composer.py` and `text-delivery.md`. The reused mechanisms
are captured revisions, compare-by-revision clearing, explicit unsupported actions,
and truthful unknown outcomes. This is new browser code; no prototype runtime or
third-party code was copied. Registration identifies a candidate, not independent
acceptance; the prototype's proposed Play presentation is tested here rather than
claimed as prior browser evidence. Source conversations stay outside this repo.

Run from this checkout with Node.js 22+ and an installed Chromium browser:

```powershell
node --test tests/browser/test_components.mjs
```

The suite locates Chrome/Edge at documented common executable locations; set
`PLAINA_BROWSER` to an explicit Chromium executable otherwise. No driver packages,
global installs or real user profile are used. Tests own an ephemeral loopback
server, temporary profile and hidden headless browser. Missing prerequisites fail
instead of skipping. CDP issues actual pointer/keyboard input and reads host call
counts, captured bytes, revision comparisons, focus/selection, literal DOM text
and resource size invariants. The host fixture uses in-memory draft operations
and controllable acknowledgements. These tests do not prove persistence, real recipient acceptance,
native steering/stop, mobile gestures, IME behavior, assistive technology or a
whole-app/browser/provider pairing. There are no performance benchmark claims.

Executed environment: Windows, Node.js 26.7.0, Chrome 158.0.8127.108. The first run
had 8 passed and 2 failed: incomplete CDP Enter input and an oracle waiting on a
destroyed view. Follow-up runs exposed an incorrect CDP Shift modifier and a
transient Windows lock during browser port publication. The harness now sends
proper key events, observes the host after disposal, and waits within a bounded
startup deadline for the published port file. A later menu/focus check exposed
native disabling moving focus to the page body; submission now focuses the draft
before disabling Play. No scenario was skipped. The final
`node --test tests/browser/test_components.mjs` run passed 13 tests, with 0 failed,
0 cancelled and 0 skipped. Both files also passed `node --check`. The handoff binds
these results to the committed candidate; no independent qualification is claimed.
