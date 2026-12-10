import { mountCanvas } from './canvas.js';
import { mountTabs } from './tabs.js';
import { mountInspector } from './inspector.js';
import { mountPalette } from './palette.js';
import { mountDashboard } from './dashboard.js';

const clone = value => JSON.parse(JSON.stringify(value));
const record = value => value !== null && typeof value === 'object' && !Array.isArray(value);
const id = value => typeof value === 'string' && value.length > 0;
const check = (condition, message) => { if (!condition) throw new TypeError(message); };

class ViewRecoveryError extends AggregateError {}

function json(value) {
  check(value === null || ['string', 'boolean', 'number', 'object'].includes(typeof value), 'State must be plain JSON');
  if (typeof value === 'number') check(Number.isFinite(value), 'State numbers must be finite');
  if (value && typeof value === 'object') {
    check(Array.isArray(value) || Object.getPrototypeOf(value) === Object.prototype || Object.getPrototypeOf(value) === null, 'State must be plain JSON');
    for (const item of Object.values(value)) json(item);
  }
}

function unique(items, label) {
  check(Array.isArray(items), `${label} must be an array`);
  const ids = new Set();
  for (const item of items) {
    check(record(item) && id(item.id) && !ids.has(item.id), `${label} require unique nonempty IDs`);
    ids.add(item.id);
  }
}

function ports(items, requireLabel = false) {
  unique(items, 'Ports');
  for (const port of items) check(typeof port.label === 'string' && (!requireLabel || port.label.length > 0)
    && ['in', 'out'].includes(port.direction), 'Invalid port');
}

function canvasGraph(value) {
  return {nodes: value.nodes.map(({id, label, x, y, ports}) => ({id, label, x, y, ports: clone(ports)})),
    edges: clone(value.edges)};
}

function graph(value) {
  check(record(value), 'Graph must be an object');
  unique(value.nodes, 'Nodes'); unique(value.edges, 'Edges');
  for (const node of value.nodes) {
    check(typeof node.label === 'string' && Number.isFinite(node.x) && Number.isFinite(node.y), 'Invalid node label or position');
    check(node.inputs === undefined || record(node.inputs), 'Node inputs must be an object');
    ports(node.ports);
  }
  for (const edge of value.edges) for (const [name, direction] of [['source', 'out'], ['target', 'in']]) {
    const endpoint = edge[name];
    const node = value.nodes.find(item => item.id === endpoint?.node);
    check(node?.ports.some(port => port.id === endpoint.port && port.direction === direction), 'Edge must connect an output to an existing input');
  }
}

function snapshot(value) {
  // Validate before adoption; invalid loads never replace the accepted workspace.
  json(value);
  check(record(value) && value.version === 1, 'Unsupported workspace version (expected 1)');
  check(record(value.tabs), 'Workspace tabs are required');
  unique(value.tabs.tabs, 'Tabs'); unique(value.pages, 'Pages');
  check(value.tabs.tabs.length ? value.tabs.tabs.some(tab => tab.id === value.tabs.activeId) : value.tabs.activeId === null, 'Invalid active tab');
  for (const tab of value.tabs.tabs) check(typeof tab.title === 'string' && value.pages.some(page => page.id === tab.id), 'Each tab needs a title and page');
  for (const page of value.pages) {
    graph(page.graph);
    check(page.selectedId === null || page.graph.nodes.some(node => node.id === page.selectedId), 'Invalid selected node');
  }
  unique(value.definitions, 'Definitions');
  for (const definition of value.definitions) {
    check(id(definition.title), 'Definition title must be a nonempty string');
    ports(definition.ports, true);
    check(definition.inputs === undefined || record(definition.inputs), 'Definition inputs must be an object');
  }
  unique(value.executions, 'Executions');
  return clone(value);
}

export function createExampleState() {
  return {
    version: 1,
    tabs: {tabs: [{id: 'notes', title: 'Notes graph'}], activeId: 'notes'},
    pages: [{id: 'notes', selectedId: 'notes-text', graph: {
      nodes: [
        {id: 'notes-text', definitionId: 'text', label: 'Release notes', x: 60, y: 70,
          inputs: {text: 'Describe the next release.'}, ports: [{id: 'text', label: 'Text', direction: 'out'}]},
        {id: 'notes-display', definitionId: 'display', label: 'Review text', x: 370, y: 160,
          inputs: {}, ports: [{id: 'text', label: 'Text', direction: 'in'}]},
      ],
      edges: [{id: 'notes-link', source: {node: 'notes-text', port: 'text'}, target: {node: 'notes-display', port: 'text'}}],
    }}],
    definitions: [
      {id: 'text', title: 'Text', inputs: {text: ''}, ports: [{id: 'text', label: 'Text', direction: 'out'}]},
      {id: 'display', title: 'Display', inputs: {}, ports: [{id: 'text', label: 'Text', direction: 'in'}]},
    ],
    executions: [],
  };
}

export function mountWorkspace({container, state = createExampleState(), adapter}) {
  check(container?.nodeType === 1, 'container must be a DOM element');
  for (const method of ['load', 'save', 'run']) check(typeof adapter?.[method] === 'function', `adapter.${method} is required`);
  let current = snapshot(state), revision = 0, sequence = 0, destroyed = false, pending = false, unknown = null, viewFailed = false;
  const doc = container.ownerDocument;
  const make = (tag, text, className) => {
    const node = doc.createElement(tag);
    if (text !== undefined) node.textContent = text;
    if (className) node.className = className;
    return node;
  };
  const root = make('main', undefined, 'wb-workspace');
  const heading = make('h1', 'Node workspace');
  const toolbar = make('div', undefined, 'wb-toolbar');
  const status = make('p', 'Local workspace. Editing does not run nodes.', 'wb-status');
  status.setAttribute('role', 'status');
  const action = (text, callback) => {
    const button = make('button', text); button.type = 'button';
    button.addEventListener('click', callback, {signal: listeners.signal});
    toolbar.append(button); return button;
  };
  const listeners = new AbortController();
  const load = action('Load', () => void perform('load'));
  const save = action('Save', () => void perform('save'));
  const run = action('Run graph', () => void perform('run', active()?.graph.nodes.map(node => node.id) || []));
  const reconcile = action('Check run outcome', () => void perform('reconcile'));
  action('New graph', addPage);
  const titleLabel = make('label', 'Graph title ');
  const title = make('input'); title.type = 'text'; titleLabel.append(title);
  toolbar.append(titleLabel);
  const rename = action('Rename graph', renameGraph);
  const titleError = make('p', undefined, 'wb-title-error');
  const titleErrorId = doc.defaultView.crypto.getRandomValues(new Uint32Array(4));
  titleError.id = `wb-title-error-${Array.from(titleErrorId, part => part.toString(16)).join('-')}`;
  titleError.setAttribute('role', 'alert'); titleError.hidden = true;
  title.setAttribute('aria-describedby', titleError.id);
  toolbar.append(titleError);
  const tabsHost = make('div', undefined, 'wb-tabs');
  const body = make('div', undefined, 'wb-body');
  const paletteHost = make('aside', undefined, 'wb-palette');
  const center = make('section', undefined, 'wb-editor');
  const selectionLabel = make('label', 'Inspect node ');
  const selection = make('select'); selection.setAttribute('aria-label', 'Inspect node'); selectionLabel.append(selection);
  const connections = make('fieldset', undefined, 'wb-connections');
  connections.append(make('legend', 'Connect ports'));
  const sourceLabel = make('label', 'Output '), targetLabel = make('label', 'Input ');
  const sourcePort = make('select'), targetPort = make('select'), connect = make('button', 'Connect');
  sourcePort.setAttribute('aria-label', 'Source output'); targetPort.setAttribute('aria-label', 'Target input');
  connect.type = 'button'; sourceLabel.append(sourcePort); targetLabel.append(targetPort);
  connections.append(sourceLabel, targetLabel, connect);
  const canvasHost = make('div', undefined, 'wb-canvas');
  const inspectorHost = make('aside', undefined, 'wb-inspector');
  const dashboardHost = make('section', undefined, 'wb-dashboard');
  const empty = make('p', 'No open graph. Reopen a closed tab or create a graph.');
  center.append(selectionLabel, canvasHost, connections, empty); body.append(paletteHost, center, inspectorHost);
  root.append(heading, toolbar, status, tabsHost, body, dashboardHost);
  const handles = [];
  const active = (state = current) => state.pages.find(page => page.id === state.tabs.activeId);
  const selected = (state = current) => {
    const page = active(state);
    const node = page?.graph.nodes.find(item => item.id === page.selectedId);
    return node ? {...clone(node), inputs: clone(node.inputs || {})} : null;
  };
  const nextId = prefix => {
    const ids = new Set(current.pages.flatMap(page => [page.id, ...page.graph.nodes.map(node => node.id)]));
    let result; do { result = `${prefix}-${++sequence}`; } while (ids.has(result)); return result;
  };
  const message = text => { if (!destroyed) status.textContent = text; };
  const edit = () => { revision++; message('Local changes. Use Save to persist or Run to submit.'); };
  const guard = callback => value => {
    if (destroyed) return;
    try { callback(value); } catch { message('Change rejected: invalid component state.'); }
  };
  let canvas, tabs, inspector, palette, dashboard;
  // Geometry-based components must mount into a connected, styled container.
  container.append(root);
  try {
    canvas = mountCanvas({container: canvasHost, state: canvasGraph(active()?.graph || {nodes: [], edges: []}),
      onChange: guard(changeGraph), onRun: guard(ids => void perform('run', ids))}); handles.push(canvas);
    tabs = mountTabs({container: tabsHost, state: clone(current.tabs), onChange: guard(changeTabs)}); handles.push(tabs);
    inspector = mountInspector({container: inspectorHost, state: {node: selected()}, onChange: guard(changeNode)}); handles.push(inspector);
    palette = mountPalette({container: paletteHost, state: {definitions: clone(current.definitions), query: ''}, onSelect: guard(addNode)}); handles.push(palette);
    dashboard = mountDashboard({container: dashboardHost, state: {executions: clone(current.executions)}}); handles.push(dashboard);
    refresh();
  } catch (error) {
    listeners.abort(); for (const handle of handles) handle.destroy(); root.remove(); throw error;
  }

  function refresh(state = current) {
    const page = active(state);
    canvas.setState(canvasGraph(page?.graph || {nodes: [], edges: []}));
    inspector.setState({node: selected(state)});
    selection.replaceChildren(make('option', 'No selection'));
    selection.firstChild.value = '';
    for (const node of page?.graph.nodes || []) {
      const option = make('option', node.label); option.value = node.id; selection.append(option);
    }
    selection.value = page?.selectedId || '';
    sourcePort.replaceChildren(); targetPort.replaceChildren();
    for (const node of page?.graph.nodes || []) for (const port of node.ports) {
      const option = make('option', `${node.label} · ${port.label}`);
      option.value = JSON.stringify({node: node.id, port: port.id});
      (port.direction === 'out' ? sourcePort : targetPort).append(option);
    }
    connect.disabled = !sourcePort.options.length || !targetPort.options.length;
    selection.disabled = !page;
    canvasHost.hidden = !page; selectionLabel.hidden = !page; empty.hidden = Boolean(page);
    connections.hidden = !page;
    paletteHost.hidden = !page; inspectorHost.hidden = !page;
    refreshTitle(state);
    controls();
  }
  function refreshTitle(state = current) {
    const tab = state.tabs.tabs.find(tab => tab.id === state.tabs.activeId);
    title.value = tab?.title ?? '';
    title.disabled = rename.disabled = !tab;
    title.setAttribute('aria-invalid', 'false');
    titleError.textContent = ''; titleError.hidden = true;
  }
  function renameGraph() {
    if (destroyed) return;
    const tab = current.tabs.tabs.find(tab => tab.id === current.tabs.activeId);
    if (!tab) return;
    if (!title.value.trim()) {
      titleError.textContent = 'Enter a graph title containing at least one non-whitespace character, then choose Rename graph.';
      titleError.hidden = false; title.setAttribute('aria-invalid', 'true');
      return;
    }
    titleError.textContent = ''; titleError.hidden = true;
    title.setAttribute('aria-invalid', 'false');
    if (title.value === tab.title) return;
    const next = clone(current.tabs);
    next.tabs.find(item => item.id === tab.id).title = title.value;
    // setState preserves closed history; leave unrelated views and their drafts alone.
    tabs.setState(next);
    current.tabs = next; edit();
  }
  function controls() {
    load.disabled = pending || Boolean(unknown); save.disabled = pending;
    run.disabled = pending || Boolean(unknown) || viewFailed || !active()?.graph.nodes.length;
    reconcile.hidden = !unknown;
    reconcile.disabled = pending || typeof adapter.reconcile !== 'function';
    if (unknown && !adapter.reconcile) reconcile.title = 'The adapter must reconcile the unknown run before another run.';
  }
  function changeGraph(next) {
    const page = active();
    if (!page) return;
    json(next);
    const accepted = canvasGraph(next);
    graph(accepted);
    // Only canvas-owned fields can supersede existing values, even in stale proposals.
    accepted.nodes = accepted.nodes.map(node => ({...page.graph.nodes.find(old => old.id === node.id), ...node}));
    const endpoint = (next, old) => ({
      ...(old?.node === next.node && old?.port === next.port ? old : {}),
      node: next.node, port: next.port,
    });
    accepted.edges = accepted.edges.map(({id, source, target}) => {
      const old = page.graph.edges.find(edge => edge.id === id);
      return {...old, id, source: endpoint(source, old?.source), target: endpoint(target, old?.target)};
    });
    page.graph = {...page.graph, ...accepted};
    if (!accepted.nodes.some(node => node.id === page.selectedId)) page.selectedId = null;
    edit(); refresh();
  }
  function changeTabs(next) {
    const candidate = snapshot({...current, tabs: next});
    current = candidate; edit(); refresh();
  }
  function replaceWorkspace(next) {
    const candidate = snapshot(next);
    const stage = make('div');
    tabsHost.append(stage);
    let replacementTabs;
    try {
      palette.setState({definitions: clone(candidate.definitions), query: ''});
      dashboard.setState({executions: clone(candidate.executions)});
      refresh(candidate);
      // Keep the existing tab history until every candidate view has accepted state.
      replacementTabs = mountTabs({container: stage, state: clone(candidate.tabs), onChange: guard(changeTabs)});
    } catch (error) {
      replacementTabs?.destroy(); stage.remove();
      const failures = [];
      for (const restore of [
        () => palette.setState({definitions: clone(current.definitions), query: ''}),
        () => dashboard.setState({executions: clone(current.executions)}),
        () => refresh(),
      ]) {
        try { restore(); } catch (failure) { failures.push(failure); }
      }
      if (failures.length) {
        viewFailed = true; controls();
        message('Workspace retained, but views could not be restored. Remount the workspace.');
        throw new ViewRecoveryError([error, ...failures], 'Workspace view recovery failed');
      }
      throw error;
    }
    tabs.destroy(); tabsHost.append(...stage.childNodes); stage.remove();
    tabs = replacementTabs; handles[1] = tabs;
    current = candidate; revision++; viewFailed = false; controls();
  }
  function changeNode(node) {
    const page = active();
    if (!page || node.id !== page.selectedId) return;
    const next = clone(current), target = next.pages.find(item => item.id === page.id);
    target.graph.nodes = target.graph.nodes.map(old => old.id === node.id ? {...old, label: node.label, inputs: node.inputs} : old);
    current = snapshot(next); edit(); refresh();
  }
  function addNode(definition) {
    const page = active(), known = current.definitions.find(item => item.id === definition.id);
    if (!page || !known) return;
    const node = {id: nextId('node'), definitionId: known.id, label: known.title,
      x: 80 + (page.graph.nodes.length % 4) * 100, y: 80 + Math.floor(page.graph.nodes.length / 4) * 120,
      ports: clone(known.ports), inputs: clone(known.inputs || {})};
    page.graph.nodes.push(node); page.selectedId = node.id; edit(); refresh();
  }
  function addPage() {
    if (destroyed) return;
    const pageId = nextId('graph');
    current.pages.push({id: pageId, selectedId: null, graph: {nodes: [], edges: []}});
    current.tabs.tabs.push({id: pageId, title: 'Untitled graph'}); current.tabs.activeId = pageId;
    tabs.setState(clone(current.tabs)); edit(); refresh();
  }
  selection.addEventListener('change', () => {
    if (!active()) return;
    active().selectedId = selection.value || null; edit(); inspector.setState({node: selected()});
  }, {signal: listeners.signal});
  connect.addEventListener('click', () => {
    if (!active() || !sourcePort.value || !targetPort.value) return;
    const source = JSON.parse(sourcePort.value), target = JSON.parse(targetPort.value);
    const next = clone(active().graph);
    if (next.edges.some(edge => edge.source.node === source.node && edge.source.port === source.port && edge.target.node === target.node && edge.target.port === target.port)) {
      message('These ports are already connected.'); return;
    }
    let edgeId;
    do { edgeId = `edge-${++sequence}`; } while (next.edges.some(edge => edge.id === edgeId));
    next.edges.push({id: edgeId, source, target}); changeGraph(next);
  }, {signal: listeners.signal});

  function receipt(value) {
    check(record(value) && ['accepted', 'rejected', 'unknown'].includes(value.status), 'Invalid run acknowledgement');
    if (value.executions !== undefined) {
      const next = snapshot({...current, executions: value.executions});
      current.executions = next.executions;
      dashboard.setState({executions: clone(current.executions)});
    }
    return value.status;
  }
  async function perform(operation, ids) {
    if (destroyed || pending || ((operation === 'run' || operation === 'load') && unknown)) return;
    if (operation === 'run' && (viewFailed || !active() || !Array.isArray(ids) || !ids.length || ids.some(value => !active().graph.nodes.some(node => node.id === value)))) return;
    if (operation === 'reconcile' && (!unknown || typeof adapter.reconcile !== 'function')) return;
    const capturedRevision = revision;
    let request = null;
    if (operation === 'run') {
      let requestId;
      try { requestId = doc.defaultView.crypto.randomUUID(); }
      catch {
        message('Run not submitted: secure identity generation is unavailable. Use a browser with cryptographic UUID support on HTTPS or localhost, then choose Run again.');
        return;
      }
      request = {id: requestId, pageId: active().id, ids: [...new Set(ids)], graph: clone(active().graph)};
    }
    pending = true; controls(); message(`${operation === 'run' ? 'Run submission' : operation} pending...`);
    try {
      if (operation === 'load') {
        const loaded = snapshot(await adapter.load());
        if (destroyed) return;
        if (revision !== capturedRevision) { message('Load not applied: local changes were made while loading. Load again to replace them.'); return; }
        replaceWorkspace(loaded); message('Loaded workspace.');
      } else if (operation === 'save') {
        const result = await adapter.save(clone(current));
        if (destroyed) return;
        check(result?.status === 'saved', 'Save was not acknowledged');
        message(revision === capturedRevision ? 'Saved workspace.' : 'Saved captured workspace; newer local changes remain unsaved.');
      } else {
        const result = await (operation === 'run' ? adapter.run(clone(request)) : adapter.reconcile(clone(unknown)));
        if (destroyed) return;
        const outcome = receipt(result);
        unknown = outcome === 'unknown' ? (request || unknown) : null;
        const detail = typeof result.message === 'string' ? ` ${result.message}` : '';
        message(`Run ${outcome}.${detail}`);
      }
    } catch (error) {
      if (destroyed) return;
      if (operation === 'run' || operation === 'reconcile') {
        unknown = request || unknown;
        message('Run outcome unknown. Check the outcome before submitting again.');
      } else if (!(error instanceof ViewRecoveryError)) {
        const recovery = viewFailed ? ' Views could not be restored. Remount the workspace before running.' : '';
        message(`${operation === 'save' ? 'Save' : 'Load'} failed. Local workspace retained; check the adapter and retry.${recovery}`);
      }
    } finally {
      pending = false; if (!destroyed) controls();
    }
  }
  return {
    getState() { return clone(current); },
    setState(next) {
      if (destroyed) return;
      replaceWorkspace(next);
    },
    destroy() {
      if (destroyed) return;
      destroyed = true; listeners.abort(); for (const handle of handles) handle.destroy(); root.remove();
    },
  };
}

// Explicit browser storage adapter: no access occurs until Load or Save is clicked.
export function createLocalAdapter(storage, key = 'plaina.workspace.v1') {
  return {
    load() {
      const value = storage.getItem(key);
      if (value === null) throw new Error('No saved workspace');
      return JSON.parse(value);
    },
    save(state) { storage.setItem(key, JSON.stringify(state)); return {status: 'saved'}; },
    run() { return {status: 'rejected', message: 'No execution adapter configured. Editing and saving are available locally.'}; },
  };
}
