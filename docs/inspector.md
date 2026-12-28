# Node property inspector

Select a node to edit its label and inputs. Inputs are a JSON object: strings,
finite numbers, booleans, null, arrays and nested objects are supported. Quote
strings and keys with double quotes. Use `{}` to clear all inputs. Invalid JSON,
arrays or scalars at the top level, and numbers that overflow to infinity show
an error beside the editor. Correct the JSON before applying.

When you edit Inputs, each plain integer must convert exactly to a browser
number and serialize back to the same JSON integer (except for the zero sign
described below). This includes numbers inside objects and arrays. For example,
`{"job":9007199254740992}` works, but `{"job":9007199254740993}` would round.
**Integer would change** focuses Inputs on Apply and keeps both drafts without
proposing either edit. Correct the number and apply again, or **Reset draft**.
Use a quoted identifier only if the receiving input accepts strings. Fraction
and exponent notation retain the usual finite-number rules. A label-only edit
does not try to recover the original digits of numbers supplied by the caller.

Labels, string values and object keys at every depth must be Unicode scalar text.
Paired surrogate escapes such as `"\ud83d\ude80"` decode to the astral character
`"🚀"`. Lone high or low surrogates, including escaped values and nested keys,
are refused. A fixed error contains no draft payload, marks the affected editor
invalid and is associated with both editors for accessibility. Apply focuses an
invalid editor and sends no proposal; both exact drafts remain available. Correct
the label, key or value and explicitly **Apply changes**, or **Reset draft** to
restore the latest accepted values and clear errors without a callback. Text is
not normalized, trimmed, replaced or silently repaired.

Property names must be unique within each object, including objects nested in
arrays. Names are compared after JSON escape decoding: `"x"` and `"\u0078"` name
the same property. Repeating a name is refused even when both values are equal.
Separate objects may reuse names. Punctuation and JSON-looking text inside strings
remain ordinary string contents; `"__proto__"` is an ordinary literal property.
An ambiguous edit retains the exact inputs text and label draft and sends no
proposal. Rename or remove repeated names, then explicitly **Apply changes**, or
choose **Reset draft** to restore the latest accepted values without a callback.

Editing is a local draft. **Apply changes** emits one valid node proposal through
`onChange`; it does not execute the node or establish that anything was saved.
The caller accepts the proposal and supplies the resulting state with `setState`.
A thrown synchronous callback error retains the draft and shows a sanitized retry
message if the callback has not supplied valid state or destroyed the inspector.
After checking the host's outcome, use **Apply changes** to propose the retained
draft again, or choose **Reset
draft** to discard both editors' unsent changes and clear errors and proposal
status. Reset restores the latest accepted label and inputs, even after invalid
JSON or a failed Apply. It emits no callback and does not save or execute work.

A host can consume Apply by calling `preventDefault()` on the submit event in an
ancestor capture listener. An already-cancelled submit takes precedence over
inspector validation and reporting: it emits no proposal and leaves the exact
drafts, accepted state, validation errors, status and native activation focus
alone, including a retained callback-failure message. This boundary applies to
the submit event from pointer or Tab/Enter activation; it adds no key shortcut or
IME behavior. The host owns recovery. Removing cancellation does not retry:
deliberately **Apply changes** again to propose a valid draft. Correct invalid
text or use **Reset draft** before a later Apply. An unconsumed Apply still
prevents native form submission and publishes only valid inputs.

## Mounting

Serve `inspector.js` and `inspector.css` from `plaina/web`, then load the stylesheet
and import the named ES module export. The component uses native DOM controls and
has no framework dependencies.

```js
import { mountInspector } from './inspector.js';

let selected = { id: 'text-1', label: 'Summarize notes',
  inputs: { text: 'Release notes', concise: true } };
const inspector = mountInspector({
  container: document.querySelector('#properties'),
  state: { node: selected },
  onChange(updatedNode) {
    selected = updatedNode;
    inspector.setState({ node: selected });
  },
});

// On selection change:
inspector.setState({ node: null });
// On host teardown:
inspector.destroy();
```

`mountInspector({container, state, onChange})` requires a DOM element, plain JSON
state `{node: null | {id, label, inputs}}`, and a synchronous callback. A selected
node requires a nonempty string ID, string label and inputs object. Extra node
properties are retained in proposals. State and callback payloads are detached
copies: neither editing nor callback-side mutation changes caller state. Invalid
host state throws `TypeError` before changing the existing view. Supply valid,
resolved JSON data; functions, undefined, cycles, class instances and non-finite
numbers are unsupported. Malformed Unicode strings or keys anywhere in host state
(including IDs and extra metadata) also throw `TypeError`. A rejected mount leaves
the container untouched; a rejected `setState` preserves accepted state, pending
drafts, DOM and focus.

The returned handle exposes only `setState(state)` and `destroy()`. Mounting
appends one owned section and preserves existing container children. Destruction
removes that section and its listeners, is idempotent, and makes later state
updates inert. Separate mounts have independent DOM, drafts and callbacks.

## Selection and editing

The caller owns accepted state and selection. For the same node ID, a field's
unchanged accepted value leaves its draft, DOM element, focus and cursor intact,
including incomplete JSON, duplicate names and malformed Unicode. JSON object key
order alone is not a value change. When an accepted field changes externally,
only that field's draft is replaced.
An echoed inputs proposal preserves matching JSON formatting and cursor. Textareas
use the browser's native LF newline representation.

Numeric equality distinguishes positive and negative zero. Mounting, selection
changes, accepted input changes and Reset render negative zero as the JSON number
`-0` and positive zero as `0`, including nested values. Strings such as `"-0"`
remain strings. For example, accepted inputs
`{value: -0, nested: [0, -0], literal: '-0', other: null}` keep both negative-zero
signs in the proposal when you edit only the label and apply:
`Object.is(updatedNode.inputs.value, -0)` and
`Object.is(updatedNode.inputs.nested[1], -0)` are both true.
A same-ID accepted change from `0` to `-0` (or back) refreshes the inputs draft;
an unchanged sign or object key reordering preserves it. Matching echoes retain
raw numeric spelling such as `-0.0` and the cursor. This is the inspector's local
proposal contract; it does not establish sign preservation in host storage,
`JSON.stringify`-based browser storage or backend integration.

**Reset draft** explicitly replaces both drafts from the current accepted node,
including after same-ID `setState` notifications that preserved an unsent draft.
Inputs return to indented JSON rather than retaining draft formatting. Reset does
not accept the last proposal: only mounting and valid `setState` calls establish
accepted state. If Apply synchronously calls `setState` to echo or override a
proposal, reset uses that resulting state. Later proposals retain the latest host
metadata. Invalid `setState` calls leave accepted state and drafts intact.

The synchronous `onChange` callback may call `setState` or `destroy` before
returning or throwing. Every valid `setState` establishes current authority,
including an unchanged same-ID notification that preserves unsent drafts. If the
callback then throws, that accepted state, rendering and status take precedence:
Apply does not write a stale retry banner or restore its old proposal. Invalid
`setState` does not establish authority, so an otherwise failed callback retains
the ordinary retry message. Callback argument mutation alone never accepts state.
After `destroy`, neither callback return path changes the retained DOM or drafts.

A thrown callback does not prove that the host refused or rolled back its work.
The host may already have saved or otherwise acted before throwing; check or
reconcile that outcome before a deliberate retry. The inspector does not retry
automatically or interpret a callback return value as an acknowledgement.

Switching IDs replaces both drafts. Clearing selection hides the controls, clears
drafts and shows “Select a node to edit its properties.” There is no per-node draft
cache; the host must protect unsent drafts before switching selection or teardown
if it needs recovery. `setState` never emits a change callback.

All user strings are literal text or textarea values. Labels are associated with
their controls; validation errors have an alert role, an editor description and
`aria-invalid`. Tab reaches Apply, then Reset draft; Enter activates either button.
Reset uses `type="button"` and cannot submit the inspector or an enclosing form.
It is disabled and hidden with the other controls when no node is selected. No run
callback, implicit fetch, persistence, model request or global instance is used.
The callback's return value is ignored; asynchronous persistence and visible save
results belong to the host. The editor does not validate definition-specific input
schemas or resolve concurrent host writes; there is no revision/conflict protocol.

## Verification

From the repository root, with Node.js 22+ and Chromium installed:

```powershell
node --test tests/browser/test_inspector.mjs
$env:PYTHONPATH = 'src'
python -B -m pytest tests/test_workflow_integer_draft.py -q -p no:cacheprovider
```

The tests use actual pointer/keyboard input through CDP, a loopback server and an
isolated headless browser profile. Missing browser or asset prerequisites fail;
there are no skipped acceptance cases. Profiles use the system temporary
directory. Set `PLAINA_BROWSER` to a Chromium executable outside the standard
Chrome/Edge locations. Set `PLAINA_INSPECTOR_ASSETS` to an explicit `plaina/web`
directory to exercise installed assets; missing files fail without source fallback.

Checks cover valid proposals, invalid JSON, duplicate decoded names, lone surrogate
values/keys/labels, valid astral escape pairs, atomic Unicode host-state refusal,
overflowing numbers, zero signs in rendered inputs and proposals with browser-side `Object.is`
and reciprocal-sign oracles, synchronous validation stalls on escape-heavy
unfinished strings, caller immutability, unchanged and echoed update stability,
changed selection and empty
selection, reset after invalid edits, reentrant accepted updates followed by
callback failure, invalid reentrant state, literal malicious text, separate
instances and mutation-free callback teardown with reattached controls. Host
capture cancellation is observed independently of callbacks for pointer and Tab/Enter
Apply, including retained status, invalid drafts, explicit recovery and synchronous
echo/override/destroy callbacks on the next eligible activation. Host selection
wiring for other selections, definition validation, assistive technology and IME
interaction need application-level verification.

The pytest case uses the loopback host and the Notes graph. It checks rejection,
correction, Reset, raw browser storage and explicit Load after fresh navigation,
with no command requests or SQLite executions. Save here is browser-local, not
a server-side graph write or a provider call.
