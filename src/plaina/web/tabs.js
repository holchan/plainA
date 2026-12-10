/** Workspace tab headers. The host owns tab contents and durable storage. */
function validateJSON(value, ancestors = new Set()) {
  if (value === null || typeof value === 'string' || typeof value === 'boolean'
      || (typeof value === 'number' && Number.isFinite(value))) return;
  if (typeof value !== 'object' || ancestors.has(value)) {
    throw new TypeError('Tabs state must contain only plain JSON data.');
  }
  const array = Array.isArray(value);
  const prototype = Object.getPrototypeOf(value);
  const keys = Reflect.ownKeys(value);
  if ((array ? prototype !== Array.prototype
    : prototype !== Object.prototype && prototype !== null)
      || (array && (keys.length !== value.length + 1
        || keys.some((key, index) => key !== (index === value.length ? 'length' : String(index)))))) {
    throw new TypeError('Tabs state must contain only plain JSON data.');
  }
  ancestors.add(value);
  for (const key of keys) {
    if (array && key === 'length') continue;
    const descriptor = Object.getOwnPropertyDescriptor(value, key);
    if (typeof key !== 'string' || !descriptor.enumerable || !Object.hasOwn(descriptor, 'value')) {
      throw new TypeError('Tabs state must contain only plain JSON data.');
    }
    validateJSON(descriptor.value, ancestors);
  }
  ancestors.delete(value);
}

function snapshot(state) {
  // structuredClone alone also accepts Maps, cycles and other non-JSON values.
  validateJSON(state);
  if (!state || !Array.isArray(state.tabs)) {
    throw new TypeError('Tabs state needs a tabs array and activeId.');
  }
  const ids = new Set();
  for (const tab of state.tabs) {
    if (!tab || typeof tab.id !== 'string' || !tab.id || ids.has(tab.id)
        || typeof tab.title !== 'string') {
      throw new TypeError('Each tab needs a unique nonempty string id and a string title.');
    }
    ids.add(tab.id);
  }
  if (state.tabs.length ? !ids.has(state.activeId) : state.activeId !== null) {
    throw new TypeError('activeId must name an open tab, or be null when no tabs are open.');
  }
  return structuredClone(state);
}

/** Mount with {container, state: {tabs: [{id, title}], activeId}, onChange}. */
export function mountTabs({ container, state, onChange }) {
  if (container?.nodeType !== 1 || !container.ownerDocument) {
    throw new TypeError('container must be a DOM element.');
  }
  if (typeof onChange !== 'function') throw new TypeError('onChange must be a function.');
  let current = snapshot(state);
  let closed = [];
  let disposed = false;
  let composing = false;
  let replacingHeaders = false;
  const document = container.ownerDocument;
  const root = document.createElement('div');
  root.className = 'plaina-tabs';
  const list = document.createElement('div');
  list.className = 'plaina-tabs-list';
  list.setAttribute('role', 'tablist');
  list.setAttribute('aria-label', 'Workspace tabs');
  list.setAttribute('aria-orientation', 'horizontal');
  const reopen = document.createElement('button');
  reopen.type = 'button';
  reopen.className = 'plaina-tabs-reopen';
  reopen.textContent = 'Reopen closed tab';
  reopen.dataset.action = 'reopen';
  root.append(list, reopen);
  const events = new document.defaultView.AbortController();

  function focusedControl() {
    const element = document.activeElement;
    return root.contains(element) ? { action: element.dataset.action, id: element.dataset.id } : null;
  }

  function render(focus = focusedControl()) {
    // Removing a focused header fires focusout before its replacement takes focus.
    replacingHeaders = true;
    try {
      list.replaceChildren();
    } finally {
      replacingHeaders = false;
    }
    for (const tab of current.tabs) {
      const item = document.createElement('div');
      item.className = 'plaina-tabs-item';
      item.setAttribute('role', 'presentation');
      const active = tab.id === current.activeId;
      const select = document.createElement('button');
      select.type = 'button';
      select.setAttribute('role', 'tab');
      select.setAttribute('aria-selected', String(active));
      select.tabIndex = active ? 0 : -1;
      select.textContent = tab.title;
      select.dataset.action = 'activate';
      select.dataset.id = tab.id;
      const close = document.createElement('button');
      close.type = 'button';
      close.className = 'plaina-tabs-close';
      close.textContent = '\u00d7';
      close.setAttribute('aria-label', `Close ${tab.title}`);
      close.tabIndex = active ? 0 : -1;
      close.dataset.action = 'close';
      close.dataset.id = tab.id;
      item.append(select, close);
      list.append(item);
    }
    reopen.disabled = closed.length === 0;
    if (focus) {
      const target = [...list.querySelectorAll('button')].find(element =>
        element.dataset.id === focus.id && element.dataset.action === focus.action);
      const control = focus.action === 'reopen' && !reopen.disabled ? reopen
        : target || list.querySelector('[aria-selected="true"]') || reopen;
      control.focus();
      control.scrollIntoView({ block: 'nearest', inline: 'nearest' });
    }
    if (!root.contains(document.activeElement)) composing = false;
  }

  function publish(next, focus) {
    current = next;
    render(focus);
    // The receiver can retain/mutate this value or synchronously call setState.
    onChange(structuredClone(current));
  }

  function activate(id) {
    if (id === current.activeId) return;
    publish({ ...current, activeId: id }, { action: 'activate', id });
  }

  function moveTab(id, offset) {
    const index = current.tabs.findIndex(tab => tab.id === id);
    const destination = index + offset;
    if (index < 0 || destination < 0 || destination >= current.tabs.length) return;
    const tabs = [...current.tabs];
    const [tab] = tabs.splice(index, 1);
    tabs.splice(destination, 0, tab);
    publish({ ...current, tabs }, { action: 'activate', id });
  }

  function closeTab(id) {
    const index = current.tabs.findIndex(tab => tab.id === id);
    if (index < 0) return;
    closed.push({ tab: structuredClone(current.tabs[index]), index });
    const tabs = current.tabs.filter(tab => tab.id !== id);
    const activeId = id === current.activeId
      ? (tabs[index] || tabs[index - 1])?.id ?? null : current.activeId;
    publish({ ...current, tabs, activeId }, { action: 'activate', id: activeId });
  }

  function reopenTab() {
    const entry = closed.pop();
    if (!entry) return;
    const tabs = [...current.tabs];
    tabs.splice(Math.min(entry.index, tabs.length), 0, entry.tab);
    publish({ ...current, tabs, activeId: entry.tab.id }, { action: 'activate', id: entry.tab.id });
  }

  root.addEventListener('click', event => {
    const button = event.target.closest('button');
    if (!button || !root.contains(button)) return;
    if (button.dataset.action === 'activate') activate(button.dataset.id);
    else if (button.dataset.action === 'close') closeTab(button.dataset.id);
    else if (button === reopen) reopenTab();
  }, { signal: events.signal });

  root.addEventListener('compositionstart', () => { composing = true; }, { signal: events.signal });
  root.addEventListener('compositionend', () => { composing = false; }, { signal: events.signal });
  root.addEventListener('focusout', event => {
    if (!replacingHeaders && !root.contains(event.relatedTarget)) composing = false;
  }, { signal: events.signal });

  list.addEventListener('keydown', event => {
    if (event.defaultPrevented || composing || event.isComposing || event.keyCode === 229
        || event.getModifierState('AltGraph')) return;
    const tab = event.target.closest('[role="tab"]');
    if (!tab || event.altKey || event.metaKey) return;
    if (event.ctrlKey) {
      if (event.shiftKey && (event.key === 'ArrowLeft' || event.key === 'ArrowRight')) {
        event.preventDefault();
        moveTab(tab.dataset.id, event.key === 'ArrowLeft' ? -1 : 1);
      }
      return;
    }
    const index = current.tabs.findIndex(item => item.id === tab.dataset.id);
    let next;
    if (event.key === 'ArrowRight') next = (index + 1) % current.tabs.length;
    else if (event.key === 'ArrowLeft') next = (index - 1 + current.tabs.length) % current.tabs.length;
    else if (event.key === 'Home') next = 0;
    else if (event.key === 'End') next = current.tabs.length - 1;
    else if (event.key === 'Delete') {
      event.preventDefault();
      closeTab(tab.dataset.id);
      return;
    } else return;
    event.preventDefault();
    if (current.tabs[next].id === current.activeId) {
      list.querySelector('[aria-selected="true"]').focus();
      return;
    }
    activate(current.tabs[next].id);
  }, { signal: events.signal });

  render();
  container.append(root);
  return {
    setState(state) {
      if (disposed) return;
      const next = snapshot(state);
      const openIds = new Set(next.tabs.map(tab => tab.id));
      closed = closed.filter(entry => !openIds.has(entry.tab.id));
      current = next;
      render();
    },
    destroy() {
      if (disposed) return;
      disposed = true;
      events.abort();
      closed = [];
      root.remove();
    },
  };
}
