/** Standalone search view over generic node definitions. The host owns selection. */
function element(document, tag, text, className) {
  const value = document.createElement(tag);
  if (text !== undefined) value.textContent = text;
  if (className) value.className = className;
  return value;
}

function definitionsSnapshot(state) {
  if (!state || typeof state !== 'object' || Array.isArray(state)
      || !Array.isArray(state.definitions) || typeof state.query !== 'string') {
    throw new TypeError('Palette state needs a definitions array and string query.');
  }
  const ids = new Set();
  const titleCounts = new Map();
  // Visit holes as undefined so malformed arrays fail before any state adoption.
  const definitions = Array.from(state.definitions, definition => {
    if (!definition || typeof definition !== 'object' || Array.isArray(definition)
        || typeof definition.id !== 'string' || !definition.id || ids.has(definition.id)
        || typeof definition.title !== 'string' || !definition.title
        || !Array.isArray(definition.ports)) {
      throw new TypeError('Each node definition needs a unique id, title and ports array.');
    }
    ids.add(definition.id);
    titleCounts.set(definition.title, (titleCounts.get(definition.title) || 0) + 1);
    const portIds = new Set();
    const ports = Array.from(definition.ports, port => {
      if (!port || typeof port !== 'object' || Array.isArray(port)
          || typeof port.id !== 'string' || !port.id || portIds.has(port.id)
          || typeof port.label !== 'string' || !port.label
          || !['in', 'out'].includes(port.direction)) {
        throw new TypeError('Each node port needs a unique id, label and in/out direction.');
      }
      portIds.add(port.id);
      return { id: port.id, label: port.label, direction: port.direction };
    });
    return { id: definition.id, source: definition, title: definition.title, ports };
  });
  return { definitions, titleCounts, query: state.query };
}

const whitespaceNames = new Map([
  [' ', 'space'], ['\t', 'tab'], ['\n', 'line feed'], ['\r', 'carriage return'], ['\u00a0', 'nonbreaking space'],
]);

function whitespaceCue(id) {
  const characters = Array.from(id);
  const notes = [];
  for (let index = 0; index < characters.length;) {
    const start = index;
    const character = characters[index++];
    if (!/\s/u.test(character)) continue;
    while (characters[index] === character) index++;
    const count = index - start;
    const edge = start === 0 ? 'leading' : index === characters.length ? 'trailing' : '';
    if (!edge && character === ' ' && count === 1
        && /\S/u.test(characters[start - 1]) && /\S/u.test(characters[index])) continue;
    const name = whitespaceNames.get(character)
      || 'U+' + character.codePointAt(0).toString(16).toUpperCase().padStart(4, '0') + ' character';
    const units = count === 1 ? name : name + 's';
    notes.push(edge ? count + ' ' + edge + ' ' + units : count + ' ' + units + ' at position ' + (start + 1));
  }
  return notes.join('; ');
}

function resultId(document) {
  const suffix = [...document.defaultView.crypto.getRandomValues(new Uint32Array(4))].join('-');
  return `plaina-palette-results-${suffix}`;
}

/**
 * Mount a searchable list of node definitions. Searching changes only this
 * view; the host receives an unchanged definition only after explicit selection.
 */
export function mountPalette({ container, state, onSelect }) {
  const document = container?.ownerDocument;
  if (!container || container.nodeType !== 1 || !document) {
    throw new TypeError('Palette container must be a DOM element.');
  }
  if (typeof onSelect !== 'function') throw new TypeError('Palette onSelect callback is required.');
  let snapshot = definitionsSnapshot(state);
  const root = element(document, 'section', undefined, 'plaina-node-palette');
  root.setAttribute('aria-label', 'Node palette');
  const searchLabel = element(document, 'label', 'Search nodes', 'plaina-palette-search-label');
  const search = element(document, 'input', undefined, 'plaina-palette-search');
  search.type = 'search';
  search.autocomplete = 'off';
  search.setAttribute('role', 'combobox');
  search.setAttribute('aria-autocomplete', 'list');
  search.setAttribute('aria-haspopup', 'listbox');
  const directionLabel = element(document, 'label', 'Port direction ');
  const direction = element(document, 'select');
  for (const [value, title] of [['all', 'All directions'], ['in', 'Has input'], ['out', 'Has output']]) {
    const option = element(document, 'option', title);
    option.value = value;
    direction.append(option);
  }
  directionLabel.append(direction);
  const results = element(document, 'div', undefined, 'plaina-palette-results');
  results.id = resultId(document);
  results.setAttribute('role', 'listbox');
  results.setAttribute('aria-label', 'Node definitions');
  search.setAttribute('aria-controls', results.id);
  const status = element(document, 'p', '', 'plaina-palette-status');
  status.setAttribute('role', 'status');
  status.setAttribute('aria-live', 'polite');
  searchLabel.append(search);
  root.append(searchLabel, directionLabel, results, status);
  container.append(root);

  const events = new (document.defaultView.AbortController)();
  const listen = (target, type, handler) => target.addEventListener(type, handler, { signal: events.signal });
  let query = snapshot.query;
  let portDirection = 'all';
  let activeIndex = -1;
  let dismissed = false;
  let composing = false;
  let destroyed = false;
  let matches = [];
  search.value = query;

  function matchingDefinitions() {
    const needle = query.trim().toLowerCase();
    return snapshot.definitions.filter(definition =>
      (portDirection === 'all' || definition.ports.some(port => port.direction === portDirection))
      && (!needle || definition.id.toLowerCase().includes(needle)
        || definition.title.toLowerCase().includes(needle)
        || definition.ports.some(port => port.id.toLowerCase().includes(needle)
          || port.label.toLowerCase().includes(needle))));
  }

  function updateActive(scroll = false) {
    const options = [...results.children];
    options.forEach((option, index) => option.setAttribute('aria-selected', String(index === activeIndex)));
    const active = !dismissed && options[activeIndex];
    if (active) {
      search.setAttribute('aria-activedescendant', active.id);
      if (scroll) active.scrollIntoView({ block: 'nearest' });
    } else {
      search.removeAttribute('aria-activedescendant');
    }
  }

  function revealActive() {
    const active = !dismissed && results.children[activeIndex];
    if (!active) return;
    // Reveal within the list only; presentation updates must not scroll the host page.
    const bounds = active.getBoundingClientRect();
    const top = results.getBoundingClientRect().top + results.clientTop;
    const bottom = top + results.clientHeight;
    // An oversized option spanning the viewport is already revealed.
    // Keep its visible portion instead of alternating edge alignments.
    const coversViewport = bounds.top <= top && bounds.bottom >= bottom;
    if (!coversViewport) {
      if (bounds.top < top) results.scrollTop += bounds.top - top;
      else if (bounds.bottom > bottom) results.scrollTop += bounds.bottom - bottom;
    }
  }

  function render(activeId) {
    matches = matchingDefinitions();
    if (activeId !== undefined) activeIndex = matches.findIndex(definition => definition.id === activeId);
    const shown = !dismissed && matches.length > 0;
    search.setAttribute('aria-expanded', String(shown));
    results.hidden = !shown;
    results.replaceChildren();
    matches.forEach((definition, index) => {
      const option = element(document, 'div', undefined, 'plaina-palette-option');
      option.id = `${results.id}-option-${index}`;
      option.dataset.paletteIndex = String(index);
      option.setAttribute('role', 'option');
      const title = element(document, 'span', definition.title, 'plaina-palette-title');
      option.append(title);
      if (snapshot.titleCounts.get(definition.title) > 1) {
        const identity = element(document, 'small', definition.id, 'plaina-palette-id');
        identity.style.whiteSpace = 'break-spaces';
        option.append(identity);
        const cue = whitespaceCue(definition.id);
        if (cue) option.append(element(document, 'small', cue, 'plaina-palette-whitespace'));
      }
      const ports = element(document, 'span', undefined, 'plaina-palette-ports');
      if (definition.ports.length) {
        for (const port of definition.ports) {
          ports.append(element(document, 'span',
            `${port.direction === 'in' ? 'Input' : 'Output'}: ${port.label}`,
            'plaina-palette-port'));
        }
      } else {
        ports.textContent = 'No ports';
      }
      option.append(ports);
      results.append(option);
    });

    const message = snapshot.definitions.length === 0
      ? 'No node definitions are available.'
      : matches.length === 0 ? 'No nodes match your search.' : '';
    status.textContent = message;
    status.hidden = dismissed || !message;
    updateActive();
  }

  function dismiss() {
    dismissed = true;
    activeIndex = -1;
    results.hidden = true;
    status.hidden = true;
    search.setAttribute('aria-expanded', 'false');
    updateActive();
  }

  function select(index) {
    const definition = matches[index];
    if (!definition || dismissed) return;
    dismiss();
    search.focus();
    onSelect(definition.source);
  }

  listen(search, 'input', () => {
    query = search.value;
    activeIndex = -1;
    dismissed = false;
    render();
  });
  listen(direction, 'change', () => {
    const activeId = matches[activeIndex]?.id;
    portDirection = direction.value;
    activeIndex = -1;
    render(activeId);
    revealActive();
  });
  listen(search, 'compositionstart', () => { composing = true; });
  listen(search, 'compositionend', () => { composing = false; });
  listen(root, 'focusout', event => {
    if (!root.contains(event.relatedTarget)) composing = false;
  });
  listen(search, 'keydown', event => {
    if (composing || event.defaultPrevented || event.isComposing || event.keyCode === 229) return;
    if (event.shiftKey || event.ctrlKey || event.metaKey || event.altKey || event.getModifierState('AltGraph')) {
      // Keep native text editing, but never submit an enclosing form via Enter.
      if (event.key === 'Enter') event.preventDefault();
      return;
    }
    if (event.key === 'Escape' && !dismissed) {
      event.preventDefault();
      event.stopPropagation();
      dismiss();
    } else if (matches.length && ['ArrowDown', 'ArrowUp', 'Home', 'End'].includes(event.key)) {
      event.preventDefault();
      dismissed = false;
      if (event.key === 'Home') activeIndex = 0;
      else if (event.key === 'End') activeIndex = matches.length - 1;
      else if (event.key === 'ArrowDown') {
        activeIndex = activeIndex < 0 ? 0 : (activeIndex + 1) % matches.length;
      } else {
        activeIndex = activeIndex < 0 ? matches.length - 1 : (activeIndex + matches.length - 1) % matches.length;
      }
      results.hidden = false;
      search.setAttribute('aria-expanded', 'true');
      updateActive(true);
    } else if (event.key === 'Enter') {
      // A palette inside a host form must not submit it, including when empty.
      event.preventDefault();
      if (!event.repeat && !dismissed) select(activeIndex < 0 ? 0 : activeIndex);
    }
  });
  listen(results, 'click', event => {
    const option = event.target.closest('[data-palette-index]');
    if (option && results.contains(option)) select(Number(option.dataset.paletteIndex));
  });

  render();
  return {
    setState(state, options = {}) {
      if (destroyed) throw new Error('Palette has been destroyed.');
      if (!options || typeof options !== 'object' || Array.isArray(options)
          || ![Object.prototype, null].includes(Object.getPrototypeOf(options))
          || Reflect.ownKeys(options).some(key => key !== 'preserveNavigation')
          || ('preserveNavigation' in options && typeof options.preserveNavigation !== 'boolean')) {
        throw new TypeError('Palette options allow only a boolean preserveNavigation.');
      }
      const preserveNavigation = options.preserveNavigation === true;
      const next = definitionsSnapshot(state);
      const preserve = preserveNavigation && next.query === query;
      const activeId = preserve ? matches[activeIndex]?.id : undefined;
      const scrollTop = results.scrollTop;
      snapshot = next;
      query = next.query;
      if (search.value !== query) search.value = query;
      activeIndex = -1;
      if (!preserve) dismissed = false;
      render(activeId);
      if (preserve) {
        results.scrollTop = scrollTop;
        revealActive();
      }
    },
    destroy() {
      if (destroyed) return;
      destroyed = true;
      events.abort();
      root.remove();
    },
  };
}
