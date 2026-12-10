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
  let focusCheck;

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

  function ownsFocus(target) {
    // Follow shadow hosts as well as light-DOM parents.
    for (let node = target; node; node = node.parentNode || node.host) {
      if (node === container) return true;
    }
    return false;
  }

  const startComposition = () => {
    clearTimeout(focusCheck);
    composing = true;
  };
  const endComposition = () => {
    clearTimeout(focusCheck);
    composing = false;
  };
  function focusout(event) {
    if (!composing) return;
    clearTimeout(focusCheck);
    if (event.relatedTarget) {
      if (!ownsFocus(event.relatedTarget)) endComposition();
    } else {
      // During focusout activeElement may still be body. Check after the full
      // transition, in the container's own root to account for retargeting.
      focusCheck = setTimeout(() => {
        if (!ownsFocus(container.getRootNode().activeElement)) endComposition();
      }, 0);
    }
  }
  container.addEventListener('keydown', keydown);
  container.addEventListener('compositionstart', startComposition);
  container.addEventListener('compositionend', endComposition);
  container.addEventListener('focusout', focusout);

  return {
    destroy() {
      container.removeEventListener('keydown', keydown);
      container.removeEventListener('compositionstart', startComposition);
      container.removeEventListener('compositionend', endComposition);
      container.removeEventListener('focusout', focusout);
      endComposition();
    },
  };
}
