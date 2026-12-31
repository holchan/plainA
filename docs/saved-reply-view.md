# Compare saved readings

This importable browser component shows a saved observation's caption first.
Expand **Choices** on adjacent readings to compare their literal text, then use
**Choose B** in the intended reading. Tab reaches the disclosure and each button;
Enter or Space activates them using native browser controls. The layout wraps at
430 px and desktop widths. Text remains readable without the stylesheet.

## Embedding contract

The wheel contains `plaina/web/saved-reply.js` and `saved-reply.css`, accessible
with `importlib.resources.files('plaina').joinpath('web')`. A browser consumer
serves these resources with JavaScript and CSS MIME types and imports:

```js
import { createSavedReplyView } from './saved-reply.js';

const view = createSavedReplyView({
  reply: retainedReading,
  onSelect: selection => retainSelection(selection),
});
container.append(view.element);
```

`retainedReading`, `retainSelection` and `container` belong to the embedding host;
they are not new plainA runtime APIs. Load `saved-reply.css` in that document.
This experiment neither replaces the installed root nor mounts another canvas or
application. The existing `plaina.host` asset allowlist does not yet expose these
two resources; a surrounding consumer must serve them. Mounting in that editor
and selecting its retained reply owner are outside this slice.

The input shape is:

```js
{
  reply_id: 'reading-previous',
  caption: 'Earlier saved reading',
  choices: [{
    label: 'B',
    text: 'Width 0.2 mm in this captured reading.',
    capture: { workspace: 'project', object: 'capture-retained-by-host' },
  }],
}
```

The identifiers in this example are illustrative. Supply a real, existing
FileStore capture Ref (`{workspace, object}`), not a filename or tagged Value.
The view validates shape, not existence or permission. It never resolves a
capture, reads a file, renders evidence as HTML, submits runtime work or writes
workspace state. The text is the fallback representation; no renderer is needed.

IDs, captions and labels are nonempty strings; text may be empty. Labels must be
unique within one reply. Different replies may both contain B. An empty choices
list shows an explicit notice. Invalid input throws `TypeError` before mounting.
Each mount snapshots the caption, text, labels and reply ID. Do not mutate that
input to replace an observation: destroy the old view and create a new one.

## Selection and recovery

`onSelect` receives **only** `{reply_id, label}` for that exact enclosing reply,
never a global label, capture body or execution command. It may return a promise.
The host retains the reply reference and workspace, and resolves a selection
against that retained reply's choices. It must not search all replies for B or
substitute the latest capture. A named observation is not permission to edit its
source. Any later consequential action needs its own current checks.

Opening, mounting and remounting emit no selection. Buttons are disabled while
the callback is pending. A fulfilled callback marks the local selection; it is
not a claim of durable publication. If the callback throws or rejects, the view
shows an unconfirmed status, hides private diagnostics and prevents automatic or
accidental retry. Other readings remain usable. The host must reconcile its own
state before explicitly mounting a fresh view. No selection is silently restored.

The element emits `selectionerror` with `event.detail = {selection, error}` when
the callback throws or rejects. The original error reaches the host without
being rendered as text or HTML. Listen on `view.element` before the first choice.
This notification also arrives if the view was destroyed while the callback was
pending; it does not update a replacement view or authorize replay. The callback
owner must retain unresolved effects outside the view across reloads.

Call `view.destroy()` when replacing or removing it. This removes the element,
aborts its handlers and disables retained buttons. Late callback completion cannot
change a replacement view. Detached views cannot emit selections. A destroyed
view cannot be reused; create a fresh view even when reopening the same reading.
The host owns all retention, persistence and authorization, not this component.

## Verification

```powershell
python -B -m pytest -q -s tests/test_saved_reply_view.py
```

Requires the declared development dependencies, Node with built-in WebSocket,
and Chrome (or `PLAINA_BROWSER` pointing to a Chromium executable). The paired
browser suite runs the sdist-rebuilt installed wheel with two real FileStore
capture revisions, checks mouse and native keyboard selection, accessibility,
literal hostile text, remount, callback failure and 430/1280 px geometry/hit
targets. It saves local PNGs, JSON geometry and CDP request/response timing beside
its isolated package build. Initial navigation waits for Chrome's first document
to be ready; protocol timeouts still fail the suite rather than retrying commands.
An isolated wrong-target variant must fail the B selection oracle. A fresh
Python process resolves the selected references against reopened captures after
an outside source revision, without changing that file. This is a consumer
integration check, not proof of editor mounting, remote effects, visual owner
approval or persistence implemented by an application host.
