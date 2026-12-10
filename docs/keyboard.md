# Workspace keyboard commands

Focus the canvas or another noneditable part of a mounted workspace to use its
shortcuts. Typing in a field keeps that field's native editing behavior. Merely
editing text never calls Run.

| Keys | Handler in `commands` |
| --- | --- |
| Delete or Backspace, without modifiers | `delete(event)` |
| Ctrl/Command+A | `selectAll(event)` |
| Ctrl/Command+Z | `undo(event)` |
| Ctrl/Command+Shift+Z or Ctrl/Command+Y | `redo(event)` |
| Ctrl/Command+K | `openSearch(event)` |
| Ctrl/Command+Enter | `run(event)` |

Control and Command are both accepted, independently of the operating system.
Alt, AltGraph, simultaneous Control+Command and extra Shift modifiers do not
match, except Shift+Z for redo. Plain Enter has no workspace command. Other keys,
including the browser's Find shortcut, are untouched.

## Binding API

Import the packaged browser module `plaina/web/shortcuts.js` from the URL where
your host serves that asset:

```javascript
import { bindShortcuts } from './shortcuts.js';

const workspace = document.querySelector('#workspace');
workspace.tabIndex = 0;
const binding = bindShortcuts({
  container: workspace,
  commands: {
    delete: () => selection.deleteSelected(),
    selectAll: () => selection.selectAll(),
    undo: () => history.undo(),
    redo: () => history.redo(),
    openSearch: () => search.open(),
    run: () => runner.requestRun(),
  },
});

// When closing this workspace view:
binding.destroy();
```

`selection`, `history`, `search` and `runner` above are illustrative host-owned
objects, not exports of this module. The host mounts the container, provides a
focusable canvas and decides when to focus it. Binding does not move focus,
change attributes or mount/remove DOM.

`bindShortcuts({container, commands = {}})` returns `{destroy()}`. `container`
must be a DOM Element. Every handler is optional; omit unavailable commands.
Own enumerable command properties must have one of the names in the table and
must be functions. Invalid options throw `TypeError` before any listeners are
attached. Inherited properties do not supply handlers. Functions are captured
at bind time; destroy and bind again to change the available commands.

A matching keydown calls its supplied handler once, passing the original
`KeyboardEvent`. Its default is canceled before invocation. No return value is
interpreted, and handlers receive no implicit receiver. Events still bubble to
observers; an already canceled event is ignored, including one consumed by a
nested binding. Missing handlers leave defaults and propagation untouched.

Holding a bound key consumes subsequent keydown events marked `repeat` without
invoking the handler again. Releasing and pressing again invokes it again.
This rule applies to every command, including undo/redo, so holding Run or Delete
cannot issue repeated work. There is no built-in history, selection, search UI,
backend call or execution fallback.

## Scope and lifecycle

Only events bubbling through the connected container are considered. Focus
outside it, including in another workspace or iframe, cannot invoke its handlers.
Detached roots are inactive; reattaching a root resumes its binding until
`destroy()` is called. Destroy removes all listeners and is safe to call more
than once. Each mounted view owns and destroys its binding.

Input, textarea, select, contenteditable (including inherited and plaintext-only
content) and elements declaring `textbox`, `searchbox`, `combobox` or `spinbutton`
role tokens keep their keys. The guard splits the `role` attribute on ASCII
whitespace (space, tab, newline, form feed and carriage return), including leading
and trailing whitespace. It conservatively protects any editing token anywhere
in the list: `role=" textbox "`, `role="unknown-role textbox"` and
`role="button textbox"` all fence workspace commands. This is a shortcut guard,
not a complete ARIA role resolver; it does not select the first supported role.
Only complete tokens match, so `textbox-extra` and `searchboxish` do not fence
commands. Removing the role or replacing it with `button` permits shortcuts on
the next eligible keydown.

The guard checks the event's composed path, protecting focusable descendants of
role-bearing editors as well as editors inside open shadow roots. Hosts of closed
shadow-root editors must expose an appropriate editing role or cancel handled
keydowns themselves because the internal target is hidden.
Custom editors with neither editable semantics nor an editing role must also
cancel their keys. Normal buttons and other noneditable workspace controls can
use the shortcuts.

Composition lifecycle events, `isComposing` and the legacy IME key code 229 inhibit
commands without canceling their defaults or propagation. Moving focus between
controls inside the bound container preserves the lifecycle guard, including
transfers into and out of open shadow roots. Composition ends on `compositionend`
or confirmed focus departure from the entire container. If a focusout has no
destination (`relatedTarget` is null), the binding checks actual focus in a
deferred task after the transition; an internal destination keeps the guard.
Leaving and returning restores eligible shortcuts even if `compositionend` was
missed, without rebinding. Composition state belongs to each binding independently;
destroy also clears it and cancels any pending focus check. Focus changes and
recovery invoke no command. The host must not remap text changes, previews,
autosave or restoration to Run.

Handlers own state validation, current selection, history policy, admission,
durability and visible error reporting. Dispatch is an attempted command, not
proof of accepted or completed work. Synchronous handler exceptions remain
browser errors; returned promises are not awaited or caught. Async handlers must
report their own failures and outcomes. This module does not restrict synthetic
events and is not an authorization boundary.

## Browser verification

From the checkout, with Node.js 22+ and Chromium installed:

```powershell
node --test tests/browser/test_shortcuts.mjs
```

The suite uses built-in Node APIs, a temporary loopback fixture server and a
hidden headless Chromium process with its own temporary profile. Chrome/Edge at
common installed locations are detected; `PLAINA_BROWSER` can name an explicit
Chromium executable. Missing prerequisites fail rather than skip. On Windows,
scratch profiles are created under `C:/tmp/` and removed after the suite.

Checks use real CDP key events for focus scope, both modifier families, native
text selection/deletion/undo, held keys, explicit Run, omitted handlers and
teardown. Custom-role fixtures check tokenized roles, descendants, open shadow
paths, role changes and retained editor key handling across two mounts; these
are interaction checks, not native text-editing or assistive-technology
conformance claims. Composition lifecycle and legacy/per-event IME flags are
injected into the real browser; these checks do not establish hardware IME
conformance. Nonediting controls exercise real focus transfers in light DOM and
open shadow roots while composition is injected, including real null-destination
focusouts. The checks independently observe callback counts, focused elements,
keydown cancellation, native button activation, form submissions and browser
network requests. Internal navigation and lifecycle recovery issue no host
command or network request; a later deliberate eligible Run invokes only the
supplied fixture handler once, without proving backend completion.
Command handlers are injected fixture boundaries. Application mounting,
selection/history/search integration, actual runtime acceptance, operating-system
shortcut delivery, closed shadow editors and assistive technology require
separate integration checks.
