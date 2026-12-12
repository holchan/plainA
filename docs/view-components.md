# Text and output views

The installed `plaina/web/components.js` supplies browser ES modules for a Text
draft, literal preview, Play options, and plain/raw output. Serve the installed
`plaina/web` directory and load `./components.js` and `./components.css` from it.
Styles are scoped to these components. There are no runtime dependencies,
network calls, registrations, provider lookups, or automatic submissions.

These standalone components require host-supplied draft and submission
operations. Workspace/node registration, persistence and real recipient binding
are separate host responsibilities.

## Installed assets

The source distribution includes the implementation under `src/plaina/web`;
wheels install it as `plaina/web`. Locate the installed asset directory with
Python, without relying on a source checkout:

```python
from importlib.resources import files

assets = files('plaina').joinpath('web')
print(assets.joinpath('components.js'))
print(assets.joinpath('components.css'))
```

For a normal wheel installation, configure your static host to serve that
directory. An HTML page served there uses:

```html
<link rel="stylesheet" href="./components.css">
<script type="module">
  import { createTextView, createOutputView } from './components.js';
  // Supply the host operations shown below before mounting the views.
</script>
```

The source-checkout `web/components.js` and `web/components.css` paths remain
compatibility entrypoints: they re-export/import the single implementation in
`src/plaina/web`. A source static host must expose both directories with their
relative paths intact. Do not copy just the compatibility files into an installed
asset directory; their source-relative imports will fail. Missing installed assets
are installation errors, even when `import plaina` succeeds; there is no fallback
to a source checkout. These assets do not automatically mount views in Root.

## Use

Type in Text and expand Preview to inspect it. Editing, rendering, changing
capabilities, refreshing and reopening do not send. Enter in the editor inserts a
newline. Tab uses normal browser focus order. A short Play click or keyboard
activation submits the visibly selected action once. Empty strings are blocked;
nonempty spaces and newlines are passed exactly to the selected operation. For
example, a terminal recipient can accept a single newline as input, while a chat
recipient can reject it. Recipient-specific validation belongs in `submit`.
Submitting returns focus to the editor for the next draft; asynchronous receipts
do not move focus again.

Click the triangle, hold Play for 450 ms, or press Arrow Down on either control to
open options. Opening, choosing and dismissing options never submit. Choosing an
option labels Play and returns focus there; a separate Play submits. Arrow Up/Down,
Home and End move between available options; Escape closes them and returns focus
to the triangle. These custom keydown commands (including Arrow Down on Play or
the triangle) require no Shift, Control, Meta or Alt modifier. They respect host
cancellation (`defaultPrevented`), an active editor composition lifecycle,
`isComposing`, legacy key code 229 and AltGraph. A refused key leaves component
focus, options and selection alone and adds no cancellation or propagation stop.
This contract covers custom keydown handling; browser-native button activation
still follows browser rules. Pointer controls remain available. Unsupported
actions remain disabled with a visible reason. No supported action silently
replaces an unsupported selected action.

Host embedding example (the four operations and `actions` are supplied by the
embedding application, not built-in plainA runtime APIs):

```js
import { createTextView, createOutputView } from './components.js';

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

Call `text.refresh()` after host draft-change events, including synchronous
notifications after adoption inside `editDraft`. Edit validation compares against
the revision displayed before invoking `editDraft`, so a notification cannot
turn a successful adoption into a failed edit. It returns `false` when
reading fails or the editor has an unsaved failed edit or active IME composition.
Unchanged values retain native undo, focus, selection and textarea identity.
Changed values preserve selection offsets, clamped by the browser. Host CRLF,
lone-CR and LF text is retained exactly with its revision, separately from the
textarea's LF display. Refresh does not rewrite the host. Until an actual input
edit, Play captures that canonical text; editing supplies the textarea's new LF
text to `editDraft`. A host change detected at Play updates the editor and asks
for review before a second Play can
submit, including a revision change whose displayed text is identical.
Notifications must not echo older revisions back into the host. These
synchronous draft operations are an explicit constraint; async persistence needs
a host-owned edit buffer and visible save failures, not a fire-and-forget adapter.

Failed edits stay in the textarea and disable submission. Use **Retry draft edit**
to adopt the exact current text without adding or deleting a character. The
button supports pointer and keyboard activation, including inside a form without
submitting it. It appears only while an edit is failed and is disabled during IME
composition. Further editing also retries the host edit. Refresh will not
overwrite failed unsent text, and each view retains its own failed buffer.

Editor composition ends on `compositionend` or confirmed focus departure from
the entire Text view, including when an outside control stops its `focusin` from
bubbling. An external `focusout.relatedTarget` confirms departure; capture-phase
focus observation also recovers after a blur with no destination. A null-target
blur alone does not end composition. Moving between controls inside that view
keeps the lifecycle active. If an editor misses `compositionend`, explicitly leave
the view and return to recover eligible commands, refresh and controls without
remounting. Clearing
composition does not edit, clear or submit a draft, retry a failed edit or release
a pending/unknown submission fence. Failed buffers still require explicit Retry
or further editing; refresh continues to protect them. Composition state belongs
to each mount independently.

Retry calls the same synchronous `editDraft(text)` operation as ordinary editing,
then validates `readDraft()`. Recovery requires observation of the exact text
with a fresh host revision. Another view's intervening host edit does not replace
the retained buffer: explicit retry adopts that buffer through the ordinary host
edit contract. A repeated edit failure, failed read or invalid observation keeps
the buffer and recovery explanation, with submission still blocked. Retry does
not rewrite the textarea or dispatch an input event; identity, selection, scroll
and native undo history remain intact. Browser button focus rules still apply.

Retry never calls `submit` or `clearDraft`. A successful retry reports **Draft edit
recovered** and keeps any earlier submission receipt visible. Pending and unknown
submissions remain fenced until acknowledgement or correlated reconciliation;
their revision-checked clearing cannot discard the recovered newer draft. Host
draft adoption is not disk persistence, saving, submission or recipient acceptance.
The host must protect unsaved buffers before destroying views; there is no
recovery after page loss. Destroying a view removes its retry listener too.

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

Use **Find in output** to locate exact, case-sensitive literal text in the active
Plain or Raw string. The visible current/total count includes non-overlapping
matches in source order: `ana` in `banana ana` has matches at UTF-16 offsets 1 and
7. Markup and regex punctuation are ordinary text; Unicode is neither normalized
nor case folded. Search covers only the retained prefix, including when the
truncation explanation is visible. It never fetches full output, reads a producer,
edits a draft or submits work.

Each mount owns its query and current position; neither is host workspace state.
A query change selects the first position in the count without moving focus or
creating an output selection. **Next match** and **Previous match** move from
that position, wrap at either end, select the complete literal in the stable
output Text node and scroll it through the output scroller, enclosing scrollports
and page viewport. Both support pointer and native Tab/Enter activation. Empty or
unmatched queries show `0 / 0 matches`, disable navigation and create no output
selection. Enter in Find stays local and cannot implicitly submit an enclosing
form; other input editing and keyboard behavior remains native.

Switching Plain/Raw keeps the query and recomputes from the first position.
An update that changes the active retained string also resets the position;
identical active text, including an update to only the inactive string, preserves
it. Invalid updates preserve text, query and position. Recomputing clears any
previous output selection. Match offsets and scans are bounded by the capped
string, with fixed controls and no DOM element per match. Destroy removes all
search listeners and disables controls even if the detached DOM is reattached;
later updates cannot reactivate it. A newly constructed view starts with an empty
query.

## Browser checks

Run from this checkout with Node.js 22+ and an installed Chromium browser:

```powershell
node --test tests/browser/test_components.mjs
```

The suite locates Chrome/Edge at common executable locations; set
`PLAINA_BROWSER` to an explicit Chromium executable otherwise. No driver packages,
global installs or real user profile are used. Tests own an ephemeral loopback
server, temporary profile and hidden headless browser. Missing prerequisites fail
instead of skipping. CDP issues actual pointer/keyboard input and reads host call
counts, captured text/revisions, focus/selection, visible errors, literal DOM text
and resource size invariants.

By default the suite serves the package-native source assets and verifies that
the old source entrypoints reach the same factories and scoped stylesheet. To
test an installed directory directly, set `PLAINA_COMPONENT_ASSETS` to its absolute
`plaina/web` path before running the same command. An explicit directory is
authoritative; missing JS or CSS fails without reading checkout assets.

With Python 3.13+, pytest 9.1.1 and setuptools 80.9.0 installed in your development
environment, run the distribution checks:

```powershell
python -m pytest tests/test_packaged_components.py -v -s
```

These checks build an sdist, rebuild and install its wheel into a fresh environment
outside the checkout, compare JS/CSS bytes across source, distributions and
installation, then run this browser suite from a copied runner with the build
source trees removed. Missing-resource and source-relative-import failures are
tested explicitly. The static browser fixture exposes only the selected assets.

The fixture recipient uses in-memory atomic draft operations and controllable receipts.
It covers unchanged CRLF/CR/LF drafts, actual edits, terminal newline/space
submissions and late receipts after failed edits. Retry checks use real pointer
and keyboard activation with unchanged Unicode/multiline and empty buffers,
repeated edit/read failures, independent views, enclosing forms, selection,
scroll and native undo. Capturing host cancellation and real modified CDP keys
exercise options focus, expansion, selection and unchanged host operation counts.
Injected composition lifecycle, `isComposing`, key code 229 and AltGraph signals
exercise guards and departure recovery, including host-contained outside focus,
null-target blur, independent views and pending or unknown receipts; these are not
native OS IME conformance tests. The suite also checks explicit Play, held options,
keyboard focus, revision-checked clearing and
literal output.
Output Find checks cover exact DOM Selection/Range offsets, hostile literal
markup, Unicode, non-overlapping matches, native pointer and Tab/Enter navigation,
short viewports, enclosing scrollports and forms, capped-prefix limits, update
recovery, independent mounts and inert reattached controls after destruction,
with unchanged producer operation counts.
These callbacks do not establish an installed backend's support for draft
clearing, terminal delivery or recipient admission. Persistence, real recipient
acceptance, native steering/stop, mobile gestures, IME behavior, assistive
technology and whole-app/browser/provider pairing require separate integration
checks. There are no performance benchmark claims.
