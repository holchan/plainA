/** Selection-driven property editor. The caller owns selection and accepted state. */
const unicodeError = 'Text must contain valid Unicode characters. Correct unpaired surrogates or use Reset draft.';

function scalarText(value) {
  if (!value.isWellFormed()) throw new TypeError(unicodeError);
  return value;
}

function snapshot(value, ancestors = new Set()) {
  if (typeof value === 'string') return scalarText(value);
  if (value === null || typeof value === 'boolean') return value;
  if (typeof value === 'number' && Number.isFinite(value)) return value;
  if (typeof value !== 'object' || ancestors.has(value)
      || (!Array.isArray(value) && Object.getPrototypeOf(value) !== Object.prototype)) {
    throw new TypeError('Inspector state must contain only JSON-compatible values.');
  }
  ancestors.add(value);
  const copy = Array.isArray(value)
    ? Array.from(value, item => snapshot(item, ancestors))
    : Object.fromEntries(Object.entries(value).map(([key, item]) => [scalarText(key), snapshot(item, ancestors)]));
  ancestors.delete(value);
  return copy;
}

function stateSnapshot(state) {
  const copy = snapshot(state);
  const node = copy?.node;
  if (!copy || Array.isArray(copy) || (node !== null && (!node || Array.isArray(node)
      || typeof node.id !== 'string' || !node.id || typeof node.label !== 'string'
      || !node.inputs || typeof node.inputs !== 'object' || Array.isArray(node.inputs)))) {
    throw new TypeError('Inspector state needs node: null or a node with id, label and inputs object.');
  }
  return copy;
}

function equalJSON(a, b) {
  if (Object.is(a, b)) return true;
  if (!a || !b || typeof a !== 'object' || typeof b !== 'object'
      || Array.isArray(a) !== Array.isArray(b)) return false;
  const keys = Object.keys(a);
  return keys.length === Object.keys(b).length
    && keys.every(key => Object.hasOwn(b, key) && equalJSON(a[key], b[key]));
}

function formatJSON(value, depth = 0) {
  // State is already validated and detached. Stringify individual primitives so
  // JSON escaping stays native, while numeric -0 remains a numeric token.
  if (value === null || typeof value !== 'object') {
    return Object.is(value, -0) ? '-0' : JSON.stringify(value);
  }
  const array = Array.isArray(value);
  const entries = Object.entries(value);
  if (!entries.length) return array ? '[]' : '{}';
  const indent = '  '.repeat(depth + 1);
  const items = entries.map(([key, item]) => indent
    + (array ? '' : `${JSON.stringify(key)}: `) + formatJSON(item, depth + 1));
  return (array ? '[\n' : '{\n') + items.join(',\n') + '\n'
    + '  '.repeat(depth) + (array ? ']' : '}');
}

function integerWouldChange(token) {
  if (!/^-?\d+$/.test(token)) return false;
  const number = Number(token);
  if (Number.isSafeInteger(number)) return false;
  return !Number.isFinite(number) || BigInt(number).toString() !== token || JSON.stringify(number) !== token;
}

function scanInputs(text) {
  const scopes = [];
  let changedInteger = false;
  // Advance through each quoted span once, even if unfinished. Retrying a whole-
  // string regex at escaped quotes makes ordinary incomplete drafts quadratic.
  for (let offset = 0; offset < text.length; offset++) {
    const token = text[offset];
    if (token === '"') {
      const start = offset;
      for (offset++; offset < text.length; offset++) {
        if (text[offset] === '\\') offset++;
        else if (text[offset] === '"') break;
      }
      if (offset >= text.length) break;
      const scope = scopes.at(-1);
      if (scope?.needsName) {
        const name = JSON.parse(text.slice(start, offset + 1));
        if (scope.names.has(name)) return {duplicateNames: true};
        scope.names.add(name);
        scope.needsName = false;
      }
    } else if (token === '-' || (token >= '0' && token <= '9')) {
      const start = offset;
      while (offset + 1 < text.length && /[0-9.eE+-]/.test(text[offset + 1])) offset++;
      changedInteger ||= integerWouldChange(text.slice(start, offset + 1));
    } else if (token === '{') {
      scopes.push({names: new Set(), needsName: true});
    } else if (token === '[') {
      scopes.push(null);
    } else if (token === '}' || token === ']') {
      scopes.pop();
    } else {
      const scope = scopes.at(-1);
      if (scope && token === ',') {
        scope.needsName = true;
      }
    }
  }
  return {changedInteger};
}

function parseInputs(text) {
  let inputs;
  let scan;
  try {
    scan = scanInputs(text);
    if (!scan.duplicateNames) inputs = JSON.parse(text);
  } catch {
    throw new TypeError('Invalid JSON. Use double-quoted keys and values, without trailing commas.');
  }
  if (scan.duplicateNames) {
    throw new TypeError('Duplicate property names are not allowed in the same JSON object. Rename or remove repeated names, or use Reset draft.');
  }
  if (!inputs || typeof inputs !== 'object' || Array.isArray(inputs)) {
    throw new TypeError('Inputs must be a JSON object, for example {"text": "Notes"}.');
  }
  if (scan.changedInteger) {
    throw new TypeError('Integer would change. Correct the number or use Reset draft.');
  }
  // JSON.parse accepts overflowing numbers (for example 1e400) as Infinity.
  return snapshot(inputs);
}

export function mountInspector({ container, state, onChange }) {
  if (!container || container.nodeType !== 1 || !container.ownerDocument) {
    throw new TypeError('Inspector container must be a DOM element.');
  }
  if (typeof onChange !== 'function') throw new TypeError('Inspector onChange callback is required.');
  let current = stateSnapshot(state);
  let stateGeneration = 0;
  let destroyed = false;
  const document = container.ownerDocument;
  const element = (tag, text) => {
    const result = document.createElement(tag);
    if (text !== undefined) result.textContent = text;
    return result;
  };
  const root = element('section');
  root.className = 'plaina-inspector';
  root.setAttribute('aria-label', 'Node properties');
  const empty = element('p', 'Select a node to edit its properties.');
  const form = element('form');
  const labelField = element('label', 'Label');
  const label = element('textarea');
  label.name = 'label';
  label.rows = 2;
  labelField.append(label);
  const inputsField = element('label', 'Inputs (JSON object)');
  const inputs = element('textarea');
  inputs.name = 'inputs';
  inputs.rows = 10;
  inputs.spellcheck = false;
  inputsField.append(inputs);
  const error = element('p', '');
  error.className = 'plaina-inspector-error';
  const errorId = document.defaultView.crypto.getRandomValues(new Uint32Array(4));
  error.id = `plaina-inspector-error-${Array.from(errorId, part => part.toString(16)).join('-')}`;
  error.setAttribute('role', 'alert');
  label.setAttribute('aria-describedby', error.id);
  inputs.setAttribute('aria-describedby', error.id);
  const apply = element('button', 'Apply changes');
  apply.type = 'submit';
  const reset = element('button', 'Reset draft');
  reset.type = 'button';
  const status = element('p', '');
  status.setAttribute('role', 'status');
  form.append(labelField, inputsField, error, apply, reset, status);
  root.append(element('h2', 'Node properties'), empty, form);
  const events = new document.defaultView.AbortController();

  let renderedInputs = null;

  function restoreInputs() {
    renderedInputs = formatJSON(current.node.inputs);
    inputs.value = renderedInputs;
  }

  function validateDraft() {
    let parsed = null;
    let inputError = '';
    try {
      parsed = inputs.value === renderedInputs ? current.node.inputs : parseInputs(inputs.value);
    } catch (cause) {
      inputError = cause.message;
    }
    const labelError = label.value.isWellFormed() ? '' : unicodeError;
    error.textContent = inputError || labelError;
    inputs.setAttribute('aria-invalid', String(!!inputError));
    label.setAttribute('aria-invalid', String(!!labelError));
    return inputError || labelError ? null : parsed;
  }

  function render(previous) {
    const node = current.node;
    empty.hidden = node !== null;
    form.hidden = node === null;
    reset.disabled = node === null;
    if (!node) {
      renderedInputs = null;
      label.value = '';
      inputs.value = '';
      error.textContent = '';
      inputs.setAttribute('aria-invalid', 'false');
      label.setAttribute('aria-invalid', 'false');
      status.textContent = '';
      return;
    }
    const changedSelection = previous?.id !== node.id;
    if (changedSelection || previous.label !== node.label) {
      if (label.value !== node.label) label.value = node.label;
    }
    const changedInputs = changedSelection || !equalJSON(previous.inputs, node.inputs);
    if (changedInputs) {
      let draftMatches = false;
      try { draftMatches = equalJSON(parseInputs(inputs.value), node.inputs); } catch { /* Replace superseded invalid draft. */ }
      if (changedSelection || !draftMatches) restoreInputs();
    }
    if (changedInputs || previous.label !== node.label) validateDraft();
    if (changedSelection || !equalJSON(previous, node)) status.textContent = '';
  }

  form.addEventListener('submit', event => {
    if (event.defaultPrevented) return;
    event.preventDefault();
    if (destroyed || !current.node) return;
    const applyGeneration = stateGeneration;
    const parsed = validateDraft();
    if (parsed === null) {
      (inputs.getAttribute('aria-invalid') === 'true' ? inputs : label).focus();
      return;
    }
    const updated = snapshot({ ...current.node, label: label.value, inputs: parsed });
    status.textContent = '';
    try {
      onChange(updated);
      if (!destroyed && current.node?.id === updated.id) status.textContent = 'Changes proposed.';
    } catch {
      // The host may have accepted state or torn down the view before throwing.
      if (!destroyed && stateGeneration === applyGeneration) {
        status.textContent = 'Could not apply changes. Your draft is retained; try again.';
      }
    }
  }, { signal: events.signal });
  reset.addEventListener('click', () => {
    if (destroyed || !current.node) return;
    label.value = current.node.label;
    restoreInputs();
    validateDraft();
    status.textContent = '';
  }, { signal: events.signal });
  inputs.addEventListener('input', () => {
    renderedInputs = null;
    status.textContent = '';
    validateDraft();
  }, { signal: events.signal });
  label.addEventListener('input', () => {
    status.textContent = '';
    validateDraft();
  }, { signal: events.signal });
  render(null);
  container.append(root);

  return {
    setState(nextState) {
      if (destroyed) return;
      const next = stateSnapshot(nextState);
      const previous = current.node;
      current = next;
      stateGeneration++;
      render(previous);
    },
    destroy() {
      if (destroyed) return;
      destroyed = true;
      events.abort();
      root.remove();
    },
  };
}
