/** Read-only execution telemetry. The host owns execution state and delivery. */
const groups = {
  queued: new Set(['accepted', 'queued', 'pending']),
  active: new Set(['running', 'active']),
  finished: new Set(['succeeded', 'completed', 'finished', 'failed', 'cancelled', 'canceled', 'interrupted']),
};

function normalizeStatus(status) {
  return status.trim().toLowerCase();
}

function group(status) {
  const value = normalizeStatus(status);
  return Object.keys(groups).find(key => groups[key].has(value)) || 'other';
}

function observation(value) {
  return typeof value === 'string' && value.length > 0 ? value : 'Unknown';
}

function normalizeDispatch(value) {
  return typeof value === 'string' && value.trim() ? value.trim().toLowerCase() : 'unknown';
}

function record(value) {
  return value && typeof value === 'object' && !Array.isArray(value) ? value : {};
}

function capturedRef(value) {
  const { workspace, object } = record(value);
  return typeof workspace === 'string' && workspace && typeof object === 'string' && object
    ? { workspace, object } : null;
}

function sameRef(candidate, selected) {
  return candidate && candidate.workspace === selected.workspace && candidate.object === selected.object;
}

function sameAction(candidate, selected) {
  return candidate && sameRef(candidate.node, selected.node) && candidate.port === selected.port;
}

function capturedEvidence(execution) {
  const target = record(execution.target);
  const node = record(target.node);
  const nodeRef = capturedRef(node);
  const action = nodeRef && typeof target.port === 'string' && target.port
    ? { node: nodeRef, port: target.port } : null;
  const definition = record(execution.definition);
  const ref = record(definition.ref);
  const parent = record(execution.parent);
  const parentExecution = record(parent.execution);
  const root = execution.parent === null;
  const searchValues = [];
  const field = (title, value, fallback = 'Unknown') => {
    if (typeof value === 'string' && value.length > 0) {
      searchValues.push(value);
      return [title, value];
    }
    return [title, fallback];
  };
  const parentFallback = root ? 'Root execution' : 'Unknown';
  // Display fallbacks never become search evidence. Retain supplied scalar values only.
  const details = [
    field('Command ID', execution.command_id),
    field('Target workspace', node.workspace),
    field('Target node', node.object),
    field('Action port', target.port),
    field('Definition workspace', ref.workspace),
    field('Definition ID', ref.object),
    field('Definition revision', definition.revision),
    field('Parent workspace', parentExecution.workspace, parentFallback),
    field('Parent execution', parentExecution.object, parentFallback),
    field('Parent edge', parent.edge, parentFallback),
    ['Parent iteration', root ? 'Root execution'
      : Number.isInteger(parent.iteration) && parent.iteration >= 0 ? String(parent.iteration) : 'Unknown'],
    field('Execution error code', execution.error_code, 'No error code recorded'),
  ];
  return { details, searchValues, action, parentRef: capturedRef(parentExecution) };
}

function snapshot(state) {
  if (!state || !Array.isArray(state.executions)) {
    throw new TypeError('Dashboard state must contain an executions array.');
  }
  const ids = new Set();
  return state.executions.map(execution => {
    if (!execution || typeof execution.id !== 'string' || !execution.id || ids.has(execution.id)) {
      throw new TypeError('Executions must have unique, nonempty string IDs.');
    }
    ids.add(execution.id);
    const status = typeof execution.status === 'string' && execution.status.trim()
      ? execution.status : 'Unknown';
    const receipt = execution.receipt;
    const disposition = receipt && typeof receipt === 'object' && !Array.isArray(receipt)
      ? receipt.disposition : undefined;
    const captured = capturedEvidence(execution);
    return {
      id: execution.id,
      details: captured.details,
      action: captured.action,
      parentRef: captured.parentRef,
      ref: capturedRef(execution.ref),
      searchValues: [execution.id, execution.label, execution.status, ...captured.searchValues]
        .filter(value => typeof value === 'string' && value.length > 0)
        .map(value => value.toLowerCase()),
      label: typeof execution.label === 'string' ? execution.label : execution.id,
      status, exactStatus: normalizeStatus(status), group: group(status),
      localReceipt: receipt === null ? 'No receipt recorded' : observation(disposition),
      dispatch: observation(execution.dispatch),
      exactDispatch: normalizeDispatch(execution.dispatch),
      startedAt: timestamp(execution.startedAt),
      finishedAt: timestamp(execution.finishedAt),
      hasFinish: execution.finishedAt !== undefined && execution.finishedAt !== null,
      usage: execution.usage && typeof execution.usage === 'object' && !Array.isArray(execution.usage)
        ? Object.entries(execution.usage).map(([key, value]) => [key,
          typeof value === 'number' && Number.isFinite(value) && value >= 0 ? value : null])
        : [],
    };
  });
}

function timestamp(value) {
  if (typeof value === 'number' && Number.isFinite(value) && Math.abs(value) <= 8.64e15) return value;
  // Require an explicit clock domain; do not interpret local dates or numeric strings.
  if (typeof value !== 'string') return null;
  const match = /^(\d{4})-(\d{2})-(\d{2})T(?:[01]\d|2[0-3]):[0-5]\d:[0-5]\d(?:\.\d+)?(?:Z|[+-](?:[01]\d|2[0-3]):[0-5]\d)$/i.exec(value);
  if (!match) return null;
  const [year, month, day] = match.slice(1).map(Number);
  const leap = year % 4 === 0 && (year % 100 !== 0 || year % 400 === 0);
  const days = [31, leap ? 29 : 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31];
  // Date.parse normalizes some impossible dates, such as February 30.
  if (month < 1 || month > 12 || day < 1 || day > days[month - 1]) return null;
  const parsed = Date.parse(value);
  return Number.isFinite(parsed) ? parsed : null;
}

function duration(execution, now) {
  const end = execution.hasFinish ? execution.finishedAt : execution.group === 'active' ? now : null;
  if (execution.startedAt === null || end === null || !Number.isFinite(end) || end < execution.startedAt) return 'Unknown';
  const elapsed = end - execution.startedAt;
  if (elapsed < 1000) return `${Math.floor(elapsed)} ms`;
  const seconds = Math.floor(elapsed / 1000);
  if (seconds < 60) return `${seconds} s`;
  if (seconds < 3600) return `${Math.floor(seconds / 60)} m ${seconds % 60} s`;
  return `${Math.floor(seconds / 3600)} h ${Math.floor(seconds % 3600 / 60)} m ${seconds % 60} s`;
}

/** Mount into container without replacing host content. See docs/dashboard.md. */
export function mountDashboard({ container, state, now = Date.now }) {
  if (!container || container.nodeType !== 1 || !container.ownerDocument) {
    throw new TypeError('Dashboard container must be a DOM element.');
  }
  if (typeof now !== 'function') throw new TypeError('Dashboard now must be a clock function.');
  let executions = snapshot(state);
  let disposed = false;
  let selectedParent = null;
  let selectedAction = null;
  const document = container.ownerDocument;
  const element = (tag, text, className) => {
    const node = document.createElement(tag);
    if (text !== undefined) node.textContent = text;
    if (className) node.className = className;
    return node;
  };
  const root = element('section', undefined, 'plaina-dashboard');
  root.setAttribute('aria-label', 'Execution telemetry');
  root.append(element('h2', 'Executions'));
  const summary = element('dl', undefined, 'plaina-dashboard-counts');
  const counts = new Map();
  for (const [key, title] of Object.entries({ total: 'Total', queued: 'Queued', active: 'Active', finished: 'Finished', other: 'Other' })) {
    const item = element('div');
    const count = element('dd');
    item.append(element('dt', title), count);
    summary.append(item);
    counts.set(key, count);
  }
  const controls = element('div', undefined, 'plaina-dashboard-controls');
  const searchLabel = element('label', 'Search executions');
  const search = element('input');
  search.type = 'search';
  searchLabel.append(search);
  const filterLabel = element('label', 'Execution status');
  const filter = element('select');
  for (const [value, text] of Object.entries({ all: 'All statuses', queued: 'Queued', active: 'Active', finished: 'Finished', other: 'Other / unknown' })) {
    const option = element('option', text);
    option.value = value;
    filter.append(option);
  }
  filterLabel.append(filter);
  const exactLabel = element('label', 'Exact execution status');
  const exact = element('select');
  exactLabel.append(exact);
  const dispatchLabel = element('label', 'Exact dispatch observation');
  const dispatch = element('select');
  dispatchLabel.append(dispatch);
  const clear = element('button', 'Clear filters');
  clear.type = 'button';
  const orderLabel = element('label', 'Execution order');
  const order = element('select');
  for (const [value, text] of Object.entries({
    supplied: 'Supplied order', oldest: 'Started oldest first', newest: 'Started newest first',
  })) {
    const option = element('option', text);
    option.value = value;
    order.append(option);
  }
  orderLabel.append(order);
  controls.append(searchLabel, filterLabel, exactLabel, dispatchLabel, clear, orderLabel);
  const result = element('p');
  result.setAttribute('role', 'status');
  const navigation = element('p');
  const parentLabel = element('span');
  const removeParent = element('button', 'Remove parent filter');
  removeParent.type = 'button';
  navigation.append(parentLabel, removeParent);
  const actionFilter = element('p');
  const actionLabel = element('span');
  const removeAction = element('button', 'Remove action filter');
  removeAction.type = 'button';
  actionFilter.append(actionLabel, removeAction);
  const scroll = element('div', undefined, 'plaina-dashboard-table');
  scroll.tabIndex = 0;
  scroll.setAttribute('role', 'region');
  scroll.setAttribute('aria-label', 'Execution details');
  const table = element('table');
  const caption = element('caption', 'Execution telemetry from the supplied snapshot');
  const head = element('thead');
  const headings = element('tr');
  for (const title of ['Execution', 'Status', 'Local receipt', 'Dispatch', 'Elapsed', 'Usage']) {
    const cell = element('th', title);
    cell.scope = 'col';
    headings.append(cell);
  }
  head.append(headings);
  const body = element('tbody');
  table.append(caption, head, body);
  scroll.append(table);
  const empty = element('p');
  root.append(summary, controls, navigation, actionFilter, result, scroll, empty);
  const rows = new Map();
  const events = new document.defaultView.AbortController();

  function updateExactOptions(select, values, prefix, title) {
    const selected = select.value;
    const observations = new Set(values);
    // Keep an absent selection available until the user chooses another filter.
    if (selected) observations.add(selected.slice(prefix.length));
    const all = element('option', title);
    all.value = '';
    const options = [all];
    for (const observation of [...observations].sort()) {
      const option = element('option', observation === 'unknown' ? 'Unknown' : observation);
      // Prefix every literal observation so even a supplied "all" cannot mean All.
      option.value = `${prefix}${observation}`;
      options.push(option);
    }
    select.replaceChildren(...options);
    select.value = selected;
  }

  function updateOptions() {
    updateExactOptions(exact, executions.map(execution => execution.exactStatus), 'status:', 'All execution statuses');
    updateExactOptions(dispatch, executions.map(execution => execution.exactDispatch), 'dispatch:', 'All dispatch observations');
  }

  function render() {
    const observedAt = now();
    const totals = { total: executions.length, queued: 0, active: 0, finished: 0, other: 0 };
    const query = search.value.trim().toLowerCase();
    const retained = new Set();
    const top = scroll.scrollTop;
    const left = scroll.scrollLeft;
    const focused = document.activeElement;
    let shown = 0;
    let hasChildren = false;
    let hasAction = false;
    let cursor = body.firstChild;
    const ordered = order.value === 'supplied' ? executions : [...executions].sort((a, b) => {
      // Unknown starts stay last; stable sorting preserves supplied ties in both directions.
      if (a.startedAt === null) return b.startedAt === null ? 0 : 1;
      if (b.startedAt === null) return -1;
      return order.value === 'oldest' ? a.startedAt - b.startedAt : b.startedAt - a.startedAt;
    });
    for (const execution of ordered) {
      totals[execution.group]++;
      retained.add(execution.id);
      let row = rows.get(execution.id);
      if (!row) {
        const node = element('tr');
        node.dataset.executionId = execution.id;
        const label = element('span');
        const id = element('small');
        const identity = element('th');
        identity.scope = 'row';
        const details = element('details');
        const fields = element('ul');
        const values = execution.details.map(([title]) => {
          const field = element('li');
          const value = element('span');
          field.append(element('strong', title), document.createTextNode(': '), value);
          fields.append(field);
          return value;
        });
        details.append(element('summary', 'Execution details'), fields);
        const children = element('button', 'Show direct children');
        children.type = 'button';
        const follow = element('button', 'Same action');
        follow.type = 'button';
        identity.append(label, id, details, children, follow);
        const status = element('td');
        const localReceipt = element('td');
        const dispatch = element('td');
        const elapsed = element('td');
        const usage = element('td');
        node.append(identity, status, localReceipt, dispatch, elapsed, usage);
        row = { node, label, id, values, status, localReceipt, dispatch, elapsed, usage, children, follow };
        rows.set(execution.id, row);
      }
      row.label.textContent = execution.label;
      row.id.textContent = execution.label === execution.id ? '' : execution.id;
      execution.details.forEach(([, value], index) => { row.values[index].textContent = value; });
      row.children.hidden = !execution.ref;
      row.follow.hidden = !execution.action;
      row.status.textContent = execution.status;
      row.localReceipt.textContent = execution.localReceipt;
      row.dispatch.textContent = execution.dispatch;
      row.elapsed.textContent = duration(execution, observedAt);
      row.usage.textContent = execution.usage.length
        ? execution.usage.map(([key, value]) => `${key}: ${value === null ? 'Unknown' : value}`).join('; ')
        : 'Unknown';
      const matchesParent = !selectedParent || sameRef(execution.parentRef, selectedParent);
      const matchesAction = !selectedAction || sameAction(execution.action, selectedAction.target);
      if (matchesParent) hasChildren = true;
      if (matchesAction) hasAction = true;
      row.node.hidden = !matchesParent || !matchesAction || (filter.value !== 'all' && filter.value !== execution.group)
        || (exact.value !== '' && exact.value !== `status:${execution.exactStatus}`)
        || (dispatch.value !== '' && dispatch.value !== `dispatch:${execution.exactDispatch}`)
        || !execution.searchValues.some(value => value.includes(query));
      if (!row.node.hidden) shown++;
      // Leave already ordered rows in place so refresh does not detach DOM/focus.
      if (row.node !== cursor) body.insertBefore(row.node, cursor);
      cursor = row.node.nextSibling;
    }
    for (const [id, row] of rows) {
      if (!retained.has(id)) {
        row.node.remove();
        rows.delete(id);
      }
    }
    for (const [key, node] of counts) node.textContent = String(totals[key]);
    const message = `Showing ${shown} of ${executions.length} executions`;
    if (result.textContent !== message) result.textContent = message;
    empty.hidden = shown > 0;
    empty.textContent = selectedParent && !hasChildren ? 'No direct children in this supplied page.'
      : selectedAction && !hasAction ? 'No executions of this action in this supplied page.'
      : executions.length ? 'No executions match the filters.' : 'No executions yet.';
    navigation.hidden = !selectedParent;
    parentLabel.textContent = selectedParent
      ? 'Direct children of ' + selectedParent.object + ' in workspace ' + selectedParent.workspace + ' ' : '';
    actionFilter.hidden = !selectedAction;
    if (selectedAction) {
      const { node, port } = selectedAction.target;
      actionLabel.textContent = 'Same action: ' + port + ' on ' + node.object + ' in workspace ' + node.workspace + ' ';
    }
    // Moving a retained row can blur its summary in browsers using insertBefore.
    if (body.contains(focused) && !focused.closest('[hidden]') && document.activeElement !== focused) {
      focused.focus({ preventScroll: true });
    }
    scroll.scrollTop = top;
    scroll.scrollLeft = left;
  }

  search.addEventListener('input', render, { signal: events.signal });
  filter.addEventListener('change', render, { signal: events.signal });
  exact.addEventListener('change', render, { signal: events.signal });
  dispatch.addEventListener('change', render, { signal: events.signal });
  order.addEventListener('change', render, { signal: events.signal });
  clear.addEventListener('click', () => {
    search.value = '';
    filter.value = 'all';
    exact.value = '';
    dispatch.value = '';
    selectedParent = null;
    selectedAction = null;
    render();
    search.focus();
  }, { signal: events.signal });
  body.addEventListener('click', event => {
    const button = event.target.closest('button');
    if (!button) return;
    const id = button.closest('tr').dataset.executionId;
    const execution = executions.find(execution => execution.id === id);
    const row = rows.get(id);
    if (button === row?.follow && execution?.action) {
      selectedAction = { target: execution.action, origin: id };
    } else if (button === row?.children && execution?.ref) {
      selectedParent = execution.ref;
    } else return;
    render();
    scroll.scrollTop = 0;
    (button === row.follow ? removeAction : removeParent).focus();
  }, { signal: events.signal });
  removeAction.addEventListener('click', () => {
    if (!selectedAction) return;
    const { origin, target } = selectedAction;
    selectedAction = null;
    render();
    const row = rows.get(origin);
    if (row && !row.node.hidden && sameAction(executions.find(item => item.id === origin)?.action, target)) {
      row.follow.focus();
    } else search.focus();
  }, { signal: events.signal });
  removeParent.addEventListener('click', () => {
    if (!selectedParent) return;
    const parent = executions.find(execution => sameRef(execution.ref, selectedParent));
    selectedParent = null;
    render();
    const row = parent && rows.get(parent.id);
    if (row && !row.node.hidden) row.children.focus();
    else search.focus();
  }, { signal: events.signal });
  updateOptions();
  render();
  container.append(root);
  // Only elapsed cells tick; snapshots and controls remain caller/instance owned.
  const timer = document.defaultView.setInterval(() => {
    const observedAt = now();
    for (const execution of executions) rows.get(execution.id).elapsed.textContent = duration(execution, observedAt);
  }, 1000);

  return {
    setState(nextState) {
      if (disposed) return;
      executions = snapshot(nextState);
      updateOptions();
      render();
    },
    destroy() {
      if (disposed) return;
      disposed = true;
      document.defaultView.clearInterval(timer);
      events.abort();
      root.remove();
      rows.clear();
      executions = [];
    },
  };
}
