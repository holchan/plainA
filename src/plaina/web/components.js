/** Standalone browser views. The host owns drafts, operations and reconciliation. */
function node(document, tag, text, className) {
  const element = document.createElement(tag);
  if (text !== undefined) element.textContent = text;
  if (className) element.className = className;
  return element;
}

function button(document, label) {
  const element = node(document, 'button', label);
  element.type = 'button';
  return element;
}

function actionsSnapshot(actions) {
  if (!Array.isArray(actions) || actions.length > 32) {
    throw new TypeError('Actions must be an array of at most 32 options.');
  }
  const ids = new Set();
  return actions.map(action => {
    if (!action || typeof action.id !== 'string' || !action.id || ids.has(action.id)
        || typeof action.label !== 'string' || !action.label
        || typeof action.supported !== 'boolean'
        || (!action.supported && (typeof action.reason !== 'string' || !action.reason))) {
      throw new TypeError('Each action needs a unique id, label, support flag and unsupported reason.');
    }
    ids.add(action.id);
    return Object.freeze({ ...action });
  });
}

/**
 * Draft operations are synchronous and atomic in the host:
 * readDraft() -> {text, revision}; editDraft(text); clearDraft(revision) -> boolean.
 * submit({draft, action}) -> Promise<{status: 'accepted'|'rejected'|'unknown'}>.
 * See docs/view-components.md for lifecycle and failure semantics.
 */
export function createTextView({ document = globalThis.document, readDraft, editDraft,
  clearDraft, submit, actions = [], label = 'Text', maxLength = 200_000,
  clearAfterAccept = true }) {
  for (const operation of [readDraft, editDraft, clearDraft, submit]) {
    if (typeof operation !== 'function') throw new TypeError('Draft and submission operations are required.');
  }
  if (!Number.isSafeInteger(maxLength) || maxLength < 1) throw new TypeError('Invalid maxLength.');
  if (typeof clearAfterAccept !== 'boolean') throw new TypeError('Invalid clearAfterAccept.');
  let choices = actionsSnapshot(actions);
  let selectedId = choices[0]?.id;
  const root = node(document, 'section', undefined, 'plaina-text-view');
  const fieldLabel = node(document, 'label', label);
  const editor = node(document, 'textarea');
  editor.maxLength = maxLength;
  fieldLabel.append(editor);
  const previewDetails = node(document, 'details');
  const preview = node(document, 'pre', '', 'plaina-view-text');
  const previewText = preview.firstChild || preview.appendChild(document.createTextNode(''));
  previewDetails.append(node(document, 'summary', 'Preview'), preview);
  const toolbar = node(document, 'div', undefined, 'plaina-view-toolbar');
  const play = button(document, 'Play');
  const options = button(document, '▾');
  const retry = button(document, 'Retry draft edit');
  options.setAttribute('aria-label', 'Play options');
  options.setAttribute('aria-expanded', 'false');
  const menu = node(document, 'div', undefined, 'plaina-view-options');
  menu.setAttribute('role', 'group');
  menu.setAttribute('aria-label', 'Play options');
  menu.hidden = true;
  const status = node(document, 'p', '');
  status.setAttribute('role', 'status');
  toolbar.append(play, options, retry);
  root.append(fieldLabel, previewDetails, toolbar, menu, status);
  const events = new (document.defaultView.AbortController)();
  const listen = (element, name, handler, capture = false) =>
    element.addEventListener(name, handler, { signal: events.signal, capture });
  let disposed = false;
  let dirty = false;
  let pending = null;
  let uncertain = null;
  let holdTimer;
  let held = false;
  let composing = false;
  let displayedDraft = null;
  let displayedText = '';
  let draftStatus = '';
  let submissionStatus = '';

  function renderStatus() {
    status.textContent = [draftStatus, submissionStatus].filter(Boolean).join(' ');
  }

  function snapshot() {
    const value = readDraft();
    if (!value || typeof value.text !== 'string' || value.text.length > maxLength
        || typeof value.revision !== 'string' || !value.revision) {
      throw new TypeError('Draft needs bounded text and a nonempty revision string.');
    }
    return Object.freeze({ text: value.text, revision: value.revision });
  }

  function refresh() {
    if (disposed || dirty || composing) return false;
    try {
      const draft = snapshot();
      // Avoid resetting native focus, selection, scroll and undo on ordinary refreshes.
      if (editor.value !== draft.text.replace(/\r\n?/g, '\n')) {
        const start = editor.selectionStart;
        const end = editor.selectionEnd;
        const direction = editor.selectionDirection;
        editor.value = draft.text;
        editor.setSelectionRange(start, end, direction);
      }
      // The DOM normalizes line endings; it must not become the canonical source.
      displayedDraft = draft;
      displayedText = editor.value;
      if (previewText.data !== draft.text) previewText.data = draft.text;
      draftStatus = '';
      renderStatus();
      return true;
    } catch {
      draftStatus = 'Draft unavailable. Check the draft source and refresh.';
      renderStatus();
      return false;
    }
  }

  function closeMenu(returnFocus = false) {
    menu.hidden = true;
    options.setAttribute('aria-expanded', 'false');
    if (returnFocus) options.focus();
  }

  function updateButtons() {
    const blocked = Boolean(pending || uncertain || dirty || composing);
    retry.hidden = !dirty;
    retry.disabled = !dirty || composing;
    const selected = choices.find(action => action.id === selectedId);
    play.disabled = blocked || !selected?.supported;
    play.textContent = selected ? `Play: ${selected.label}` : 'Play';
    for (const item of menu.querySelectorAll('button')) {
      item.disabled = blocked || item.dataset.supported !== 'true';
      item.setAttribute('aria-pressed', String(item.dataset.action === selectedId));
    }
  }

  function openMenu() {
    if (disposed) return;
    menu.hidden = false;
    options.setAttribute('aria-expanded', 'true');
    (menu.querySelector('button:not(:disabled)') || options).focus();
  }

  function receipt(value) {
    if (!value || !['accepted', 'rejected', 'unknown'].includes(value.status)) return 'unknown';
    return value.status;
  }

  function settle(attempt, outcome) {
    if (outcome === 'unknown') {
      uncertain = attempt;
      if (!disposed) submissionStatus = 'Submission outcome unknown. Check with the recipient before sending again.';
    } else if (outcome === 'accepted') {
      if (!clearAfterAccept) {
        if (!disposed) {
          submissionStatus = 'Accepted. Draft kept.';
          renderStatus();
          updateButtons();
        }
        return;
      }
      try {
        const cleared = clearDraft(attempt.draft.revision);
        if (typeof cleared !== 'boolean') throw new TypeError('clearDraft must return a boolean.');
        if (!disposed) {
          submissionStatus = cleared ? 'Accepted.' : 'Accepted. Your newer draft was kept.';
          refresh();
        }
      } catch {
        if (!disposed) submissionStatus = 'Accepted, but draft clearing failed. Check the draft before sending again.';
      }
    } else if (!disposed) {
      submissionStatus = 'Submission rejected. Draft kept; check the recipient before trying again.';
    }
    if (!disposed) { renderStatus(); updateButtons(); }
  }

  async function send(actionId) {
    if (disposed || pending || uncertain || dirty || composing) return;
    const action = choices.find(item => item.id === actionId);
    if (!action?.supported) {
      submissionStatus = action?.reason || 'No supported action is available. Open Play options.';
      renderStatus();
      return;
    }
    let draft;
    try {
      draft = snapshot();
      if (!displayedDraft || draft.revision !== displayedDraft.revision
          || draft.text !== displayedDraft.text || editor.value !== displayedText) {
        refresh();
        draftStatus = 'Draft changed elsewhere. Review it before pressing Play again.';
        renderStatus();
        return;
      }
    } catch {
      draftStatus = 'Draft unavailable. Check the draft source and refresh.';
      renderStatus();
      return;
    }
    if (draft.text === '') {
      draftStatus = 'Enter text before pressing Play.';
      renderStatus();
      return;
    }
    const attempt = Object.freeze({ draft, action: action.id });
    pending = attempt;
    // Native disabling blurs a focused button. Keep keyboard users at the draft
    // for their next edit, without moving focus again when an async result arrives.
    if (document.activeElement === play || menu.contains(document.activeElement)) editor.focus();
    closeMenu();
    draftStatus = '';
    submissionStatus = 'Awaiting acceptance…';
    renderStatus();
    updateButtons();
    let outcome;
    try {
      outcome = receipt(await submit(attempt));
    } catch {
      // A thrown transport error does not establish that nothing was accepted.
      outcome = 'unknown';
    }
    pending = null;
    settle(attempt, outcome);
  }

  function setActions(actions) {
    const next = actionsSnapshot(actions);
    if (disposed) return;
    choices = next;
    if (!choices.some(action => action.id === selectedId)) selectedId = choices[0]?.id;
    closeMenu(menu.contains(document.activeElement));
    menu.replaceChildren();
    if (!choices.length) menu.append(node(document, 'p', 'No recipient actions are available.'));
    for (const action of choices) {
      const item = button(document, action.label);
      item.dataset.supported = String(action.supported);
      item.dataset.action = action.id;
      item.onclick = () => {
        if (disposed || pending || uncertain || dirty || composing || !action.supported) return;
        selectedId = action.id;
        closeMenu();
        updateButtons();
        play.focus();
      };
      const row = node(document, 'div');
      row.append(item);
      if (!action.supported) row.append(node(document, 'span', `Unavailable: ${action.reason}`));
      menu.append(row);
    }
    updateButtons();
  }

  function editBuffer(retrying = false) {
    previewText.data = editor.value;
    // A synchronous host notification may refresh displayedDraft during editDraft.
    const previousRevision = displayedDraft?.revision;
    try {
      editDraft(editor.value);
      const draft = snapshot();
      if (draft.text !== editor.value || draft.revision === previousRevision) {
        throw new TypeError('Host did not adopt the edited text with a fresh revision.');
      }
      displayedDraft = draft;
      displayedText = editor.value;
      dirty = false;
      draftStatus = retrying ? 'Draft edit recovered.' : '';
      if (!retrying && !pending && !uncertain) submissionStatus = '';
    } catch {
      dirty = true;
      draftStatus = 'Draft edit failed. Text remains here; use Retry draft edit or retry editing before sending.';
    }
    renderStatus();
    updateButtons();
  }
  listen(editor, 'input', () => editBuffer());
  listen(retry, 'click', () => {
    if (disposed || !dirty || composing) return;
    editBuffer(true);
  });
  listen(editor, 'compositionstart', () => { composing = true; updateButtons(); });
  listen(editor, 'compositionend', () => { composing = false; updateButtons(); });
  // Confirm an outside destination, including after a blur with no relatedTarget.
  // Clicking a disabled control can blur to body without actually leaving the view.
  // Observe capture so an outside host control can contain its bubbling focusin.
  listen(document, 'focusin', event => {
    if (composing && !root.contains(event.target)) {
      composing = false;
      updateButtons();
    }
  }, true);
  listen(play, 'pointerdown', event => {
    if (event.button !== 0) return;
    held = false;
    clearTimeout(holdTimer);
    holdTimer = setTimeout(() => { held = true; openMenu(); }, 450);
  });
  for (const name of ['pointerup', 'pointercancel', 'pointerleave']) {
    listen(play, name, () => clearTimeout(holdTimer));
  }
  listen(play, 'click', event => {
    if (held && event.detail !== 0) { held = false; return; }
    void send(selectedId);
  });
  listen(options, 'click', () => menu.hidden ? openMenu() : closeMenu());
  listen(root, 'keydown', event => {
    if (event.defaultPrevented || composing || event.isComposing || event.keyCode === 229
        || event.getModifierState('AltGraph') || event.shiftKey || event.ctrlKey
        || event.metaKey || event.altKey) return;
    if (event.key === 'Escape' && !menu.hidden) {
      event.preventDefault();
      closeMenu(true);
    } else if (event.key === 'ArrowDown' && (event.target === play || event.target === options)) {
      event.preventDefault();
      openMenu();
    } else if (menu.contains(event.target) && ['ArrowDown', 'ArrowUp', 'Home', 'End'].includes(event.key)) {
      const items = [...menu.querySelectorAll('button:not(:disabled)')];
      if (!items.length) return;
      event.preventDefault();
      const index = items.indexOf(document.activeElement);
      const next = event.key === 'Home' ? 0 : event.key === 'End' ? items.length - 1
        : (index + (event.key === 'ArrowDown' ? 1 : -1) + items.length) % items.length;
      items[next].focus();
    }
  });
  listen(root, 'focusout', event => {
    // Native focus transfer can run a microtask before activeElement reaches the
    // destination. An internal relatedTarget is not a departure from this view.
    if (root.contains(event.relatedTarget)) return;
    if (event.relatedTarget && composing) {
      composing = false;
      updateButtons();
    }
    queueMicrotask(() => {
      if (disposed || root.contains(document.activeElement)) return;
      closeMenu();
    });
  });
  setActions(choices);
  refresh();
  return Object.freeze({
    element: root, refresh, setActions,
    resolveSubmission(attempt, result) {
      const outcome = receipt(result);
      if (!uncertain || uncertain !== attempt || outcome === 'unknown') return false;
      uncertain = null;
      settle(attempt, outcome);
      return true;
    },
    destroy() {
      disposed = true;
      clearTimeout(holdTimer);
      events.abort();
      // Release per-option closures too, even if a caller retains the detached element.
      for (const item of menu.querySelectorAll('button')) item.onclick = null;
      root.remove();
    },
  });
}

/** Plain and raw are caller-supplied strings, never HTML or an execution source. */
export function createOutputView({ document = globalThis.document, label = 'Output',
  maxLength = 200_000 } = {}) {
  if (!Number.isSafeInteger(maxLength) || maxLength < 1) throw new TypeError('Invalid maxLength.');
  const root = node(document, 'section', undefined, 'plaina-output-view');
  root.setAttribute('aria-label', label);
  const toolbar = node(document, 'div', undefined, 'plaina-view-toolbar');
  const plain = button(document, 'Plain');
  const raw = button(document, 'Raw');
  const content = node(document, 'pre', '', 'plaina-view-text');
  content.tabIndex = 0;
  const text = content.appendChild(document.createTextNode(''));
  const notice = node(document, 'p', '');
  notice.setAttribute('role', 'status');
  toolbar.append(plain, raw);
  root.append(toolbar, content, notice);
  let values = { plain: '', raw: '' };
  let truncated = { plain: false, raw: false };
  let mode = 'plain';
  let disposed = false;
  function render() {
    if (text.data !== values[mode]) text.data = values[mode];
    plain.setAttribute('aria-pressed', String(mode === 'plain'));
    raw.setAttribute('aria-pressed', String(mode === 'raw'));
    notice.textContent = truncated[mode] ? `Showing the first ${maxLength} characters. Full output remains at the source.` : '';
  }
  plain.onclick = () => { mode = 'plain'; render(); };
  raw.onclick = () => { mode = 'raw'; render(); };
  render();
  return Object.freeze({
    element: root,
    setOutput(value) {
      if (disposed) return;
      if (!value || typeof value.plain !== 'string' || typeof value.raw !== 'string') {
        throw new TypeError('Output needs plain and raw strings.');
      }
      values = { plain: value.plain.slice(0, maxLength), raw: value.raw.slice(0, maxLength) };
      truncated = { plain: value.plain.length > maxLength, raw: value.raw.length > maxLength };
      render();
    },
    destroy() {
      disposed = true;
      plain.onclick = raw.onclick = null;
      values = { plain: '', raw: '' };
      root.remove();
    },
  });
}
