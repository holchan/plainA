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
  let authorityGeneration = 0;
  let reportGeneration = 0;
  let unconfirmed = null;
  let composing = false;
  let replacingHeaders = false;
  let gesture = null;
  let suppressClick = false;
  const document = container.ownerDocument;
  const window = document.defaultView;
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
  const closeOthers = document.createElement('button');
  closeOthers.type = 'button';
  closeOthers.textContent = 'Close other tabs';
  closeOthers.dataset.action = 'close-others';
  const closedTabs = document.createElement('button');
  closedTabs.type = 'button';
  closedTabs.textContent = 'Closed tabs';
  closedTabs.dataset.action = 'closed-tabs';
  closedTabs.setAttribute('aria-expanded', 'false');
  const chooser = document.createElement('div');
  chooser.className = 'plaina-tabs-chooser';
  chooser.hidden = true;
  const choiceLabel = document.createElement('label');
  choiceLabel.textContent = 'Choose a closed tab';
  const choices = document.createElement('select');
  choices.size = 6;
  const entries = new WeakMap();
  choiceLabel.append(choices);
  const recover = document.createElement('button');
  recover.type = 'button';
  recover.textContent = 'Reopen selected tab';
  recover.dataset.action = 'recover';
  const dismiss = document.createElement('button');
  dismiss.type = 'button';
  dismiss.textContent = 'Dismiss';
  chooser.append(choiceLabel, recover, dismiss);
  const reporting = document.createElement('div');
  reporting.setAttribute('role', 'alert');
  reporting.hidden = true;
  const reportingMessage = document.createElement('span');
  reportingMessage.textContent = 'Tab edit report is unconfirmed. ';
  const retry = document.createElement('button');
  retry.type = 'button';
  retry.textContent = 'Retry tab edit';
  retry.dataset.action = 'retry';
  reporting.append(reportingMessage, retry);
  root.append(list, reopen, closeOthers, closedTabs, chooser, reporting);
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
    closedTabs.disabled = closed.length === 0;
    chooser.hidden = true;
    closedTabs.setAttribute('aria-expanded', 'false');
    choices.replaceChildren();
    for (const [index, entry] of [...closed].reverse().entries()) {
      const option = document.createElement('option');
      option.textContent = `${index + 1}. ${entry.tab.title}`;
      entries.set(option, entry);
      choices.append(option);
    }
    choices.selectedIndex = -1;
    recover.disabled = true;
    closeOthers.disabled = current.tabs.length <= 1;
    if (focus) {
      const target = [...list.querySelectorAll('button')].find(element =>
        element.dataset.id === focus.id && element.dataset.action === focus.action);
      const control = focus.action === 'retry' && unconfirmed ? retry
        : focus.action === 'reopen' && !reopen.disabled ? reopen
        : focus.action === 'close-others' && !closeOthers.disabled ? closeOthers
        : target || list.querySelector('[aria-selected="true"]') || reopen;
      control.focus();
      control.scrollIntoView({ block: 'nearest', inline: 'nearest' });
    }
    if (!root.contains(document.activeElement)) composing = false;
  }

  function setReport(proposal) {
    unconfirmed = proposal;
    reporting.hidden = !unconfirmed;
    if (!unconfirmed && document.activeElement === retry) {
      (list.querySelector('[aria-selected="true"]') || reopen).focus();
    }
  }

  function report(next) {
    // Retain an exact proposal separately from the host's mutable argument.
    const proposal = structuredClone(next);
    const authority = authorityGeneration;
    const attempt = ++reportGeneration;
    let failed = false;
    try {
      onChange(structuredClone(proposal));
    } catch {
      // The host may already have acted; this is an unconfirmed report only.
      failed = true;
    }
    // Synchronous authority, a newer report or teardown supersedes this result.
    if (disposed || authority !== authorityGeneration || attempt !== reportGeneration) return;
    setReport(failed ? proposal : null);
  }

  function publish(next, focus) {
    cancelGesture();
    current = next;
    render(focus);
    report(current);
  }

  function activate(id) {
    if (id === current.activeId) return;
    publish({ ...current, activeId: id }, { action: 'activate', id });
  }

  function moveTab(id, offset) {
    const index = current.tabs.findIndex(tab => tab.id === id);
    moveTo(id, index + offset);
  }

  function moveTo(id, destination) {
    const index = current.tabs.findIndex(tab => tab.id === id);
    if (index < 0 || destination < 0 || destination >= current.tabs.length) return;
    if (index === destination) return;
    const tabs = [...current.tabs];
    const [tab] = tabs.splice(index, 1);
    tabs.splice(destination, 0, tab);
    publish({ ...current, tabs }, { action: 'activate', id });
  }

  function cancelGesture() {
    const previous = gesture;
    if (!previous) return;
    gesture = null;
    previous.events.abort();
    window.cancelAnimationFrame(previous.frame);
    previous.marker?.remove();
    list.classList.remove('plaina-tabs-dragging');
    if (list.hasPointerCapture(previous.pointerId)) list.releasePointerCapture(previous.pointerId);
  }

  function insideStrip(x, y) {
    const box = list.getBoundingClientRect();
    return x >= box.left && x < box.left + list.clientWidth
      && y >= box.top && y < box.top + list.clientHeight;
  }

  function previewInsertion() {
    const { x, y, id, marker } = gesture;
    marker.hidden = !insideStrip(x, y);
    const headers = [...list.querySelectorAll('[role="tab"]')]
      .filter(header => header.dataset.id !== id);
    const index = headers.findIndex(header => {
      const box = header.getBoundingClientRect();
      return x < box.left + box.width / 2;
    });
    gesture.destination = index < 0 ? headers.length : index;
    const next = headers[gesture.destination];
    const boundary = next ? next.parentElement.getBoundingClientRect().left
      : list.querySelector('.plaina-tabs-item:last-of-type').getBoundingClientRect().right;
    marker.style.left = `${boundary - list.getBoundingClientRect().left + list.scrollLeft}px`;
  }

  function scrollDuringDrag(time) {
    if (!gesture?.dragging) return;
    const box = list.getBoundingClientRect();
    const elapsed = Math.min(time - (gesture.time ?? time), 32);
    gesture.time = time;
    if (insideStrip(gesture.x, gesture.y)) {
      const edge = Math.min(32, list.clientWidth / 4);
      const left = Math.max(0, 1 - (gesture.x - box.left) / edge);
      const right = Math.max(0, 1 - (box.left + list.clientWidth - gesture.x) / edge);
      // scrollLeft is clamped by the browser to this strip's actual bounds.
      list.scrollLeft += (right - left) * elapsed * 0.6;
      previewInsertion();
    }
    gesture.frame = window.requestAnimationFrame(scrollDuringDrag);
  }

  list.addEventListener('pointerdown', event => {
    if (gesture || event.defaultPrevented || composing || event.pointerType !== 'mouse'
        || !event.isPrimary || event.button !== 0 || event.altKey || event.ctrlKey
        || event.metaKey || event.shiftKey || event.getModifierState('AltGraph')) return;
    const header = event.target.closest('[role="tab"]');
    if (!header || !list.contains(header)) return;
    const listeners = new window.AbortController();
    gesture = { id: header.dataset.id, pointerId: event.pointerId,
      startX: event.clientX, startY: event.clientY, x: event.clientX, y: event.clientY,
      dragging: false, events: listeners, frame: 0 };
    const options = { signal: listeners.signal };
    window.addEventListener('pointermove', move => {
      if (move.pointerId !== gesture.pointerId) return;
      if (!(move.buttons & 1)) { cancelGesture(); return; }
      gesture.x = move.clientX;
      gesture.y = move.clientY;
      if (!gesture.dragging) {
        if (Math.hypot(gesture.x - gesture.startX, gesture.y - gesture.startY) < 5) return;
        gesture.dragging = true;
        suppressClick = true;
        list.setPointerCapture(gesture.pointerId);
        list.classList.add('plaina-tabs-dragging');
        gesture.marker = document.createElement('span');
        gesture.marker.className = 'plaina-tabs-insertion';
        gesture.marker.setAttribute('aria-hidden', 'true');
        list.append(gesture.marker);
        gesture.frame = window.requestAnimationFrame(scrollDuringDrag);
      }
      move.preventDefault();
      previewInsertion();
    }, options);
    window.addEventListener('pointerup', up => {
      if (up.pointerId !== gesture.pointerId) return;
      const { id, dragging } = gesture;
      let destination;
      if (dragging && insideStrip(up.clientX, up.clientY)) {
        gesture.x = up.clientX;
        gesture.y = up.clientY;
        previewInsertion();
        destination = gesture.destination;
      }
      cancelGesture();
      if (destination !== undefined) moveTo(id, destination);
    }, options);
    const cancelPointer = signal => {
      if (signal.pointerId === gesture.pointerId) cancelGesture();
    };
    window.addEventListener('pointercancel', cancelPointer, options);
    list.addEventListener('lostpointercapture', cancelPointer, options);
    window.addEventListener('dragstart', drag => drag.preventDefault(), options);
    window.addEventListener('keydown', key => {
      if (key.key !== 'Escape' || key.defaultPrevented || composing || key.isComposing
          || key.keyCode === 229 || key.altKey || key.ctrlKey || key.metaKey || key.shiftKey
          || key.getModifierState('AltGraph')) return;
      key.preventDefault();
      cancelGesture();
    }, options);
  }, { signal: events.signal });

  // Capture can retarget the trailing click, and rendering can replace its header.
  // Keep suppression through cancellation, but never consume the next separate press.
  root.addEventListener('pointerdown', () => { suppressClick = false; },
    { capture: true, signal: events.signal });

  function closeTab(id) {
    const index = current.tabs.findIndex(tab => tab.id === id);
    if (index < 0) return;
    closed.push({ tab: structuredClone(current.tabs[index]), index });
    const tabs = current.tabs.filter(tab => tab.id !== id);
    const activeId = id === current.activeId
      ? (tabs[index] || tabs[index - 1])?.id ?? null : current.activeId;
    publish({ ...current, tabs, activeId }, { action: 'activate', id: activeId });
  }

  function reopenTab(entry) {
    const index = closed.indexOf(entry);
    if (index < 0) return;
    cancelGesture();
    const destination = Math.min(entry.index, current.tabs.length);
    // Later closes recorded positions while this older tab was absent.
    // Account for its insertion so their eventual recovery retains that order.
    for (const later of closed.slice(index + 1)) {
      if (later.index >= entry.index) later.index++;
    }
    closed.splice(index, 1);
    const tabs = [...current.tabs];
    tabs.splice(destination, 0, entry.tab);
    publish({ ...current, tabs, activeId: entry.tab.id }, { action: 'activate', id: entry.tab.id });
  }

  function closeOtherTabs() {
    cancelGesture();
    if (current.tabs.length <= 1) return;
    // Stack the original positions so Reopen visits removed tabs left to right.
    for (let index = current.tabs.length - 1; index >= 0; index--) {
      const tab = current.tabs[index];
      if (tab.id !== current.activeId) closed.push({ tab: structuredClone(tab), index });
    }
    const tabs = current.tabs.filter(tab => tab.id === current.activeId);
    publish({ ...current, tabs }, { action: 'activate', id: current.activeId });
  }

  function recoverChoice() {
    reopenTab(entries.get(choices.selectedOptions[0]));
  }

  function dismissChooser() {
    chooser.hidden = true;
    closedTabs.setAttribute('aria-expanded', 'false');
    closedTabs.focus();
  }

  chooser.addEventListener('keydown', event => {
    if (event.key !== 'Escape' || event.defaultPrevented || composing || event.isComposing
        || event.keyCode === 229 || event.altKey || event.ctrlKey || event.metaKey
        || event.shiftKey || event.getModifierState('AltGraph')) return;
    event.preventDefault();
    dismissChooser();
  }, { signal: events.signal });

  choices.addEventListener('change', () => {
    recover.disabled = !entries.has(choices.selectedOptions[0]);
  }, { signal: events.signal });
  choices.addEventListener('keydown', event => {
    if (event.key !== 'Enter' || event.defaultPrevented || composing || event.isComposing
        || event.keyCode === 229 || event.altKey || event.ctrlKey || event.metaKey
        || event.shiftKey || event.getModifierState('AltGraph')) return;
    event.preventDefault();
    if (!recover.disabled) recoverChoice();
  }, { signal: events.signal });

  root.addEventListener('click', event => {
    if (suppressClick && event.detail > 0) {
      suppressClick = false;
      event.preventDefault();
      event.stopPropagation();
      return;
    }
    const button = event.target.closest('button');
    if (!button || !root.contains(button)) return;
    if (button.dataset.action === 'activate') activate(button.dataset.id);
    else if (button.dataset.action === 'close') closeTab(button.dataset.id);
    else if (button === reopen) reopenTab(closed.at(-1));
    else if (button === closeOthers) closeOtherTabs();
    else if (button === closedTabs) {
      chooser.hidden = !chooser.hidden;
      closedTabs.setAttribute('aria-expanded', String(!chooser.hidden));
      if (!chooser.hidden) choices.focus();
    } else if (button === dismiss) dismissChooser();
    else if (button === recover && !recover.disabled) recoverChoice();
    else if (button === retry && unconfirmed) {
      cancelGesture();
      report(unconfirmed);
    }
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
      authorityGeneration++;
      cancelGesture();
      const openIds = new Set(next.tabs.map(tab => tab.id));
      closed = closed.filter(entry => !openIds.has(entry.tab.id));
      current = next;
      render();
      setReport(null);
    },
    destroy() {
      if (disposed) return;
      disposed = true;
      cancelGesture();
      events.abort();
      closed = [];
      unconfirmed = null;
      root.remove();
    },
  };
}
