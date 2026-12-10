const commandNames = ['delete', 'selectAll', 'undo', 'redo', 'openSearch', 'run'];
const editingRoles = ['textbox', 'searchbox', 'combobox', 'spinbutton'];

function commandFor(event) {
  // AltGraph and mixed modifiers must not turn typing into a command.
  if (event.altKey || event.getModifierState('AltGraph') || (event.ctrlKey && event.metaKey)) return;
  const modified = event.ctrlKey || event.metaKey;
  if (!modified) {
    if (!event.shiftKey && ['Delete', 'Backspace'].includes(event.key)) return 'delete';
    return;
  }
  const key = event.key.toLowerCase();
  if (key === 'z') return event.shiftKey ? 'redo' : 'undo';
  if (event.shiftKey) return;
  return { a: 'selectAll', y: 'redo', k: 'openSearch', enter: 'run' }[key];
}

function isEditor(element) {
  return element?.nodeType === 1 && (
    ['INPUT', 'TEXTAREA', 'SELECT'].includes(element.tagName)
    || element.isContentEditable
    // Conservatively protect any editing token, including fallback roles.
    || (element.getAttribute('role') || '').split(/[\t\n\f\r ]+/)
      .some(role => editingRoles.includes(role))
  );
}

/** Bind optional host commands to one mounted workspace; see docs/keyboard.md. */
export function bindShortcuts({ container, commands = {} }) {
  if (!container || container.nodeType !== 1 || typeof container.addEventListener !== 'function') {
    throw new TypeError('container must be a workspace Element.');
  }
  if (!commands || typeof commands !== 'object' || Array.isArray(commands)) {
    throw new TypeError('commands must be an object of optional handlers.');
  }
  const handlers = Object.create(null);
  for (const name of Object.keys(commands)) {
    if (!commandNames.includes(name) || typeof commands[name] !== 'function') {
      throw new TypeError(`Invalid shortcut command: ${name}`);
    }
    handlers[name] = commands[name];
  }
  let composing = false;

  function keydown(event) {
    if (!container.isConnected || event.defaultPrevented || composing
        || event.isComposing || event.keyCode === 229) return;
    // composedPath also exposes editors inside open shadow roots.
    if (event.composedPath().some(isEditor)) return;
    const name = commandFor(event);
    const handler = handlers[name];
    if (!handler) return;
    event.preventDefault();
    // Consume repeats of bound keys without repeating destructive/effectful work.
    if (!event.repeat) handler(event);
  }

  const startComposition = () => { composing = true; };
  const endComposition = () => { composing = false; };
  container.addEventListener('keydown', keydown);
  container.addEventListener('compositionstart', startComposition);
  container.addEventListener('compositionend', endComposition);
  container.addEventListener('focusout', endComposition);

  return {
    destroy() {
      container.removeEventListener('keydown', keydown);
      container.removeEventListener('compositionstart', startComposition);
      container.removeEventListener('compositionend', endComposition);
      container.removeEventListener('focusout', endComposition);
      composing = false;
    },
  };
}
