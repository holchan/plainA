// The host owns storage. This view owns only an unsaved presentation buffer.
function copyState(state) {
  let values = 0;
  function validate(value, depth) {
    if (++values > 4096 || depth > 8) throw new TypeError('Presentation exceeds JSON limits.');
    if (value === null || typeof value === 'string' || typeof value === 'boolean' ||
        (typeof value === 'number' && Number.isFinite(value))) return;
    if (value && typeof value === 'object' && (Array.isArray(value) ||
        Object.getPrototypeOf(value) === Object.prototype || Object.getPrototypeOf(value) === null)) {
      for (const item of Array.isArray(value) ? value : Object.entries(value).flat()) validate(item, depth + 1);
      return;
    }
    throw new TypeError('Presentation must contain JSON values.');
  }
  validate(state, 0);
  const text = JSON.stringify(state);
  if (!state || Array.isArray(state) || typeof state !== 'object' ||
      new TextEncoder().encode(text).length > 65_536) {
    throw new TypeError('Presentation must be a bounded JSON object.');
  }
  return JSON.parse(text);
}

function parseEditorState(text) {
  // Bound scanning separately from compact state: indentation and escaped names
  // can expand a valid 64 KiB state, including the editor's own pretty printing.
  if (text.length > 1_048_576 || new TextEncoder().encode(text).length > 1_048_576) {
    throw new TypeError('Presentation exceeds JSON limits.');
  }
  // Scan strings and container boundaries before JSON.parse discards earlier
  // members. Sets keep decoded names object-local, including literal __proto__.
  // JSON.parse still owns syntax; copyState owns the existing JSON value limits.
  const containers = [];
  for (let index = 0; index < text.length; index += 1) {
    const token = text[index];
    const container = containers.at(-1);
    if (token === '"') {
      const start = index;
      index += 1;
      while (index < text.length && text[index] !== '"') {
        if (text[index] === '\\') index += 1;
        index += 1;
      }
      if (index >= text.length) throw new TypeError('Unterminated JSON string.');
      if (container?.expectName) {
        const name = JSON.parse(text.slice(start, index + 1));
        if (container.names.has(name)) throw new TypeError('Duplicate JSON name.');
        container.names.add(name);
        container.expectName = false;
      }
    } else if (token === '{' || token === '[') {
      if (containers.length > 8) throw new TypeError('Presentation exceeds JSON limits.');
      containers.push(token === '{' ? { names: new Set(), expectName: true } : null);
    } else if (token === '}' || token === ']') {
      containers.pop();
    } else if (token === ',' && container) {
      container.expectName = true;
    }
  }
  return copyState(JSON.parse(text));
}

function copySnapshot(snapshot) {
  if (!snapshot || (snapshot.revision !== null &&
      (typeof snapshot.revision !== 'string' || !/^[0-9a-f]{32}$/.test(snapshot.revision)))) {
    throw new TypeError('Expected a ViewStateStore snapshot.');
  }
  return { state: copyState(snapshot.state), revision: snapshot.revision };
}

const errorMessages = {
  conflict: 'Presentation changed elsewhere. Keep your draft, reload and reconcile before saving.',
  busy: 'Presentation is busy. Keep your draft and retry when the operation finishes.',
  invalid_state: 'Presentation is not valid. Correct the draft and save again.',
  invalid_revision: 'Presentation revision is invalid. Reload and reconcile before saving.',
  corrupt: 'Saved presentation cannot be read. Keep your draft and repair or restore the saved file.',
  incompatible: 'Saved presentation needs a compatible reader. Keep your draft.',
  unsaved: 'Keep or copy your unsaved draft before replacing it with the saved presentation.',
  superseded: 'Presentation changed while loading. Your newer draft has been kept.',
  io: 'Presentation could not be saved or loaded. Keep your draft, check storage and retry.',
};

export function createAutosaveView({
  snapshot, load, save, onError = () => {}, debounceMs = 300, autosave = false,
  document: doc = globalThis.document,
} = {}) {
  if (typeof load !== 'function' || typeof save !== 'function' || typeof onError !== 'function' ||
      typeof autosave !== 'boolean' || !Number.isSafeInteger(debounceMs) ||
      debounceMs < 0 || debounceMs > 2_147_483_647) {
    throw new TypeError('Expected load/save callbacks and a bounded debounce interval.');
  }
  const initial = copySnapshot(snapshot);
  let state = initial.state;
  let expectedRevision = initial.revision;
  let revision = 0;
  let savedRevision = 0;
  let valid = true;
  let enabled = autosave;
  let error = null;
  let storageError = null;
  let timer = null;
  let pending = null;
  let operation = null;
  let queued = null;
  let destroyed = false;

  const element = doc.createElement('section');
  element.className = 'plaina-autosave';
  const label = doc.createElement('label');
  label.append('Presentation draft');
  const editor = doc.createElement('textarea');
  editor.value = JSON.stringify(state, null, 2);
  editor.spellcheck = false;
  label.append(editor);
  const status = doc.createElement('p');
  status.setAttribute('role', 'status');
  status.setAttribute('aria-live', 'polite');
  element.append(label, status);

  function cancelTimer() {
    clearTimeout(timer);
    timer = null;
  }

  function render() {
    if (destroyed) return;
    element.dataset.state = error ? 'error' : operation || (revision !== savedRevision ? 'unsaved' : 'saved');
    status.textContent = error ? errorMessages[error.code] : operation === 'save' ? 'Saving presentation…' :
      operation === 'restore' ? 'Loading presentation…' : revision !== savedRevision ? 'Unsaved presentation' :
        expectedRevision === null ? 'Presentation not saved' : 'Saved presentation';
  }

  function fail(code, action, storageFailure = false) {
    error = { code: Object.hasOwn(errorMessages, code) ? code : 'io', operation: action };
    if (storageFailure) storageError = error;
    queued = null;
    cancelTimer();
    render();
    onError({ ...error }); // No exception messages or presentation values cross this callback.
    return false;
  }

  function schedule() {
    cancelTimer();
    // A newer edit replaces even an already-due automatic follow-up.
    if (queued === 'automatic') queued = null;
    if (enabled && !storageError && !error && valid && revision !== savedRevision && !destroyed) {
      timer = setTimeout(() => { timer = null; saveDraft(true); }, debounceMs);
    }
  }

  function edited() {
    revision += 1; // Equal bytes are still a distinct local edit.
    // Storage failures pause automatic retries until the host explicitly retries/enables.
    if (error?.code === 'invalid_state' && valid) error = storageError;
    render();
    schedule();
  }

  function input() {
    try {
      state = parseEditorState(editor.value);
      valid = true;
    } catch {
      valid = false;
    }
    edited();
    if (!valid) fail('invalid_state', 'edit');
  }
  editor.addEventListener('input', input);

  function requestSave() {
    return saveDraft(false);
  }

  function saveDraft(automatic) {
    if (destroyed) return Promise.resolve(false);
    if (automatic && storageError) return Promise.resolve(false);
    if (!valid) return Promise.resolve(fail('invalid_state', 'save'));
    cancelTimer();
    if (operation) {
      if (operation === 'restore') return Promise.resolve(fail('busy', 'save'));
      const requestedRevision = revision;
      if (!automatic || queued === null) queued = automatic ? 'automatic' : 'explicit';
      // The older publication alone cannot satisfy a cancelled newer request.
      return pending.then(result => result && savedRevision >= requestedRevision);
    }
    if (revision === savedRevision && expectedRevision !== null) return Promise.resolve(true);
    const captured = { state: copyState(state), revision, expectedRevision };
    operation = 'save';
    storageError = null; // Only an explicit retry can reach here after a storage failure.
    error = null;
    render();
    pending = (async () => {
      try {
        const result = copySnapshot(await save(captured.state, { expected_revision: captured.expectedRevision }));
        if (result.revision === null || result.revision === captured.expectedRevision) {
          throw new TypeError('Save must return a fresh persisted revision.');
        }
        expectedRevision = result.revision;
        savedRevision = captured.revision;
        return true;
      } catch (cause) {
        return fail(cause?.code, 'save', true);
      } finally {
        operation = null;
        render();
      }
    })().then(result => {
      pending = null;
      const again = queued;
      queued = null;
      if (again && !error && !destroyed) return saveDraft(again === 'automatic');
      return result;
    });
    return pending;
  }

  async function restore({ discardDraft = false } = {}) {
    if (typeof discardDraft !== 'boolean') throw new TypeError('Discard draft must be a boolean.');
    if (destroyed) return false;
    if (operation) return fail('busy', 'restore');
    if (revision !== savedRevision && !discardDraft) return fail('unsaved', 'restore');
    cancelTimer();
    const capturedRevision = revision;
    operation = 'restore';
    error = null;
    render();
    try {
      const result = copySnapshot(await load());
      if (revision !== capturedRevision) return fail('superseded', 'restore');
      state = result.state;
      expectedRevision = result.revision;
      revision += 1;
      savedRevision = revision;
      valid = true;
      storageError = null;
      editor.value = JSON.stringify(state, null, 2);
      return true;
    } catch (cause) {
      return fail(cause?.code, 'restore', true);
    } finally {
      operation = null;
      render();
    }
  }

  render(); // Construction neither loads nor saves, even when autosave is enabled.
  return {
    element,
    readDraft() {
      return { state: valid ? copyState(state) : null, text: editor.value, revision,
        expectedRevision, dirty: revision !== savedRevision, error: error && { ...error } };
    },
    editDraft(value) {
      if (destroyed) throw new Error('Presentation view is destroyed.');
      const next = copyState(value);
      state = next;
      valid = true;
      editor.value = JSON.stringify(state, null, 2);
      edited();
    },
    requestSave,
    setAutosave(value) {
      if (typeof value !== 'boolean') throw new TypeError('Autosave must be a boolean.');
      if (destroyed) return;
      enabled = value;
      if (enabled && valid) {
        storageError = null;
        error = null;
      }
      if (!enabled) queued = null;
      render();
      schedule();
    },
    restore,
    destroy() {
      destroyed = true;
      cancelTimer();
      queued = null;
      editor.removeEventListener('input', input);
      element.remove();
    },
  };
}
