/* A self-contained, DOM-only graph canvas. The host owns the graph snapshot. */

function finiteNumber(value) {
  return typeof value === 'number' && Number.isFinite(value);
}
function copy(value) {
  return JSON.parse(JSON.stringify(value));
}

function denseArray(value, name) {
  if (!Array.isArray(value)) throw new TypeError(`Canvas ${name} must be a dense array.`);
  for (let index = 0; index < value.length; index += 1) {
    if (!Object.prototype.hasOwnProperty.call(value, index)) {
      throw new TypeError(`Canvas ${name} must be a dense array.`);
    }
  }
  return value;
}

function validateState(value) {
  if (!value || typeof value !== 'object' || Array.isArray(value)) {
    throw new TypeError('Canvas state needs nodes and edges arrays.');
  }
  const inputNodes = denseArray(value.nodes, 'nodes');
  const inputEdges = denseArray(value.edges, 'edges');
  const nodes = new Map();
  const ports = new Map();
  const cleanNodes = inputNodes.map(node => {
    if (!node || typeof node !== 'object' || Array.isArray(node)
        || typeof node.id !== 'string' || !node.id || nodes.has(node.id)
        || typeof node.label !== 'string' || !finiteNumber(node.x) || !finiteNumber(node.y)
        || !Array.isArray(node.ports)) {
      throw new TypeError('Each canvas node needs a unique id, label, position and ports.');
    }
    const nodePorts = new Map();
    const cleanPorts = denseArray(node.ports, 'ports').map(port => {
      if (!port || typeof port !== 'object' || Array.isArray(port)
          || typeof port.id !== 'string' || !port.id || nodePorts.has(port.id)
          || typeof port.label !== 'string' || !['in', 'out'].includes(port.direction)) {
        throw new TypeError('Each canvas port needs a unique id, label and direction.');
      }
      const clean = { ...copy(port), id: port.id, label: port.label, direction: port.direction };
      nodePorts.set(port.id, clean);
      return clean;
    });
    const clean = { ...copy(node), id: node.id, label: node.label, x: node.x, y: node.y, ports: cleanPorts };
    nodes.set(node.id, clean);
    ports.set(node.id, nodePorts);
    return clean;
  });
  const edgeIds = new Set();
  const cleanEdges = inputEdges.map(edge => {
    if (!edge || typeof edge !== 'object' || Array.isArray(edge)
        || typeof edge.id !== 'string' || !edge.id || edgeIds.has(edge.id)
        || !edge.source || !edge.target || typeof edge.source.node !== 'string'
        || typeof edge.source.port !== 'string' || typeof edge.target.node !== 'string'
        || typeof edge.target.port !== 'string') {
      throw new TypeError('Each canvas edge needs a unique id and source and target ports.');
    }
    const source = ports.get(edge.source.node)?.get(edge.source.port);
    const target = ports.get(edge.target.node)?.get(edge.target.port);
    if (!source || !target || source.direction !== 'out' || target.direction !== 'in') {
      throw new TypeError('Canvas edges must connect an output to an input.');
    }
    edgeIds.add(edge.id);
    return {
      ...copy(edge),
      id: edge.id,
      source: { node: edge.source.node, port: edge.source.port },
      target: { node: edge.target.node, port: edge.target.port },
    };
  });
  return { nodes: cleanNodes, edges: cleanEdges };
}

function makeElement(document, tag, className, text) {
  const element = document.createElement(tag);
  if (className) element.className = className;
  if (text !== undefined) element.textContent = text;
  return element;
}

function pointerWorld(event, viewport, view) {
  const bounds = viewport.getBoundingClientRect();
  return {
    // Keyboard focus can scroll even an overflow:hidden viewport.
    x: (event.clientX - bounds.left + viewport.scrollLeft - view.panX) / view.zoom,
    y: (event.clientY - bounds.top + viewport.scrollTop - view.panY) / view.zoom,
  };
}

/** Mount an editable graph. Graph changes are local until reported by onChange. */
export function mountCanvas({ container, state, onChange, onRun }) {
  const document = container?.ownerDocument;
  if (!container || container.nodeType !== 1 || !document) {
    throw new TypeError('Canvas container must be a DOM element.');
  }
  if (typeof onChange !== 'function' || typeof onRun !== 'function') {
    throw new TypeError('Canvas onChange and onRun callbacks are required.');
  }
  let snapshot = validateState(state);
  const root = makeElement(document, 'section', 'plaina-canvas');
  root.setAttribute('aria-label', 'Graph canvas');
  const toolbar = makeElement(document, 'div', 'plaina-canvas-toolbar');
  const run = makeElement(document, 'button', 'plaina-canvas-run', 'Run');
  run.type = 'button';
  const remove = makeElement(document, 'button', 'plaina-canvas-delete', 'Delete selection');
  remove.type = 'button';
  const zoomOut = makeElement(document, 'button', 'plaina-canvas-zoom-out', '−');
  zoomOut.type = 'button'; zoomOut.setAttribute('aria-label', 'Zoom out');
  const zoomIn = makeElement(document, 'button', 'plaina-canvas-zoom-in', '+');
  zoomIn.type = 'button'; zoomIn.setAttribute('aria-label', 'Zoom in');
  const zoomReset = makeElement(document, 'button', 'plaina-canvas-zoom-reset', '100%');
  zoomReset.type = 'button'; zoomReset.setAttribute('aria-label', 'Reset zoom');
  const hint = makeElement(document, 'span', 'plaina-canvas-hint', 'Drag nodes · connect ports · Delete removes selection');
  const retry = makeElement(document, 'button', 'plaina-canvas-retry', 'Retry edit');
  retry.type = 'button'; retry.hidden = true; retry.disabled = true;
  toolbar.append(run, remove, zoomOut, zoomIn, zoomReset, retry, hint);
  const status = makeElement(document, 'span', 'plaina-canvas-status');
  status.setAttribute('role', 'status');
  const reportStatus = makeElement(document, 'span', 'plaina-canvas-report-status');
  reportStatus.setAttribute('role', 'status');
  const viewport = makeElement(document, 'div', 'plaina-canvas-viewport');
  viewport.tabIndex = 0;
  viewport.setAttribute('aria-label', 'Canvas workspace');
  const scene = makeElement(document, 'div', 'plaina-canvas-scene');
  const edgesSvg = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
  edgesSvg.setAttribute('class', 'plaina-canvas-edges');
  edgesSvg.setAttribute('aria-label', 'Connections');
  scene.append(edgesSvg);
  viewport.append(scene);
  root.append(toolbar, viewport, status, reportStatus);
  container.append(root);

  const AbortController = document.defaultView.AbortController;
  const events = new AbortController();
  const listen = (target, type, handler, options = {}) =>
    target.addEventListener(type, handler, { ...options, signal: events.signal });
  const view = { panX: 0, panY: 0, zoom: 1 };
  let selection = null;
  let interaction = null;
  let destroyed = false;
  let failedProposal = null;
  let reportGeneration = 0;
  let edgeSequence = 0;
  let pendingPort = null;
  let composing = false;
  const nodeElements = new Map();
  const portElements = new Map();
  const edgeElements = new Map();
  const preview = document.createElementNS('http://www.w3.org/2000/svg', 'path');
  preview.setAttribute('class', 'plaina-canvas-preview');
  preview.setAttribute('aria-hidden', 'true');
  edgesSvg.append(preview);

  function reportingFailure(proposal) {
    failedProposal = proposal;
    retry.hidden = !proposal; retry.disabled = !proposal;
    reportStatus.textContent = proposal
      ? 'Edit reporting is unconfirmed. Check with the host before choosing Retry edit.' : '';
  }

  function emit(proposal = copy(snapshot)) {
    const generation = ++reportGeneration;
    let failed = false;
    try { onChange(copy(proposal)); }
    catch { failed = true; }
    // Authoritative replacement (even followed by a throw) and destruction win.
    if (destroyed || generation !== reportGeneration) return;
    reportingFailure(failed ? proposal : null);
  }

  function nodeById(id) { return snapshot.nodes.find(node => node.id === id); }

  function portPosition(nodeId, portId) {
    const port = portElements.get(nodeId).get(portId);
    const bounds = port.getBoundingClientRect();
    return pointerWorld({
      clientX: port.dataset.direction === 'out' ? bounds.right : bounds.left,
      clientY: bounds.top + bounds.height / 2,
    }, viewport, view);
  }

  function curvePath(source, target) {
    const curve = Math.max(40, Math.abs(target.x - source.x) * 0.45);
    return `M ${source.x} ${source.y} C ${source.x + curve} ${source.y}, ${target.x - curve} ${target.y}, ${target.x} ${target.y}`;
  }

  function paint(rebuild = false) {
    if (destroyed) return;
    scene.style.transform = `translate(${view.panX}px, ${view.panY}px) scale(${view.zoom})`;
    viewport.style.backgroundPosition = `${view.panX}px ${view.panY}px`;
    viewport.style.backgroundSize = `${20 * view.zoom}px ${20 * view.zoom}px`;
    if (rebuild) {
      for (const element of nodeElements.values()) { layoutObserver.unobserve(element); element.remove(); }
      nodeElements.clear(); portElements.clear();
    }
    const nodeIds = new Set(snapshot.nodes.map(node => node.id));
    for (const [id, element] of nodeElements) {
      if (!nodeIds.has(id)) { layoutObserver.unobserve(element); element.remove(); nodeElements.delete(id); portElements.delete(id); }
    }

    for (const node of snapshot.nodes) {
      if (nodeElements.has(node.id)) continue;
      const card = makeElement(document, 'article', 'plaina-canvas-node');
      card.dataset.node = node.id;
      card.tabIndex = 0; card.setAttribute('aria-label', `Node ${node.label}`);
      const title = makeElement(document, 'h3', 'plaina-canvas-node-title', node.label);
      card.append(title);
      const portsBox = makeElement(document, 'div', 'plaina-canvas-ports');
      const buttons = new Map();
      for (const port of node.ports) {
        const portButton = makeElement(document, 'button', `plaina-canvas-port ${port.direction}`, port.label);
        portButton.type = 'button'; portButton.dataset.node = node.id; portButton.dataset.port = port.id;
        portButton.dataset.direction = port.direction;
        portButton.setAttribute('aria-label', `${port.direction === 'in' ? 'Input' : 'Output'} ${port.label}`);
        buttons.set(port.id, portButton);
        portsBox.append(portButton);
      }
      card.append(portsBox); scene.append(card);
      layoutObserver.observe(card);
      nodeElements.set(node.id, card); portElements.set(node.id, buttons);
    }
    for (const node of snapshot.nodes) {
      const card = nodeElements.get(node.id);
      card.style.left = `${node.x}px`; card.style.top = `${node.y}px`;
      card.classList.toggle('is-selected', selection?.kind === 'node' && selection.id === node.id);
      for (const [id, button] of portElements.get(node.id)) {
        const active = pendingPort?.node === node.id && pendingPort.port === id;
        button.setAttribute('aria-pressed', String(active));
      }
    }
    const edgeIds = new Set(snapshot.edges.map(edge => edge.id));
    for (const [id, path] of edgeElements) {
      if (!edgeIds.has(id)) { path.remove(); edgeElements.delete(id); }
    }
    for (const edge of snapshot.edges) {
      let path = edgeElements.get(edge.id);
      if (!path) {
        path = document.createElementNS('http://www.w3.org/2000/svg', 'path');
        path.dataset.edge = edge.id; path.setAttribute('tabindex', '0');
        path.setAttribute('role', 'button');
        edgesSvg.append(path); edgeElements.set(edge.id, path);
      }
      path.setAttribute('aria-label', `Connection from ${nodeById(edge.source.node).label} to ${nodeById(edge.target.node).label}`);
      path.setAttribute('d', curvePath(portPosition(edge.source.node, edge.source.port), portPosition(edge.target.node, edge.target.port)));
      path.setAttribute('class', `plaina-canvas-edge${selection?.kind === 'edge' && selection.id === edge.id ? ' is-selected' : ''}`);
    }
    preview.style.display = interaction?.type === 'connect' ? '' : 'none';
    if (interaction?.type === 'connect') {
      const anchor = portPosition(interaction.port.node, interaction.port.port);
      const end = interaction.end || anchor;
      preview.setAttribute('d', interaction.port.direction === 'out' ? curvePath(anchor, end) : curvePath(end, anchor));
    }
    remove.disabled = !selection;
    run.setAttribute('aria-label', selection?.kind === 'node' ? 'Run selected node' : 'Run all nodes');
    zoomReset.textContent = `${Math.round(view.zoom * 100)}%`;
  }

  function select(kind, id) { selection = { kind, id }; paint(); }

  function newEdgeId() {
    const used = new Set(snapshot.edges.map(edge => edge.id));
    let id; do { edgeSequence += 1; id = `edge-${edgeSequence}`; } while (used.has(id));
    return id;
  }

  function connect(first, second) {
    const source = first.direction === 'out' ? first : second;
    const target = first.direction === 'in' ? first : second;
    if (first.direction === second.direction) {
      status.textContent = 'Connect an output to an input.'; return;
    }
    if (!source || !target || source.direction !== 'out' || target.direction !== 'in') return;
    if (source.node === target.node && source.port === target.port) return;
    const duplicate = snapshot.edges.some(edge => edge.source.node === source.node && edge.source.port === source.port
      && edge.target.node === target.node && edge.target.port === target.port);
    if (duplicate) { status.textContent = 'These ports are already connected.'; return; }
    snapshot = { ...snapshot, edges: [...snapshot.edges, {
      id: newEdgeId(), source: { node: source.node, port: source.port }, target: { node: target.node, port: target.port },
    }] };
    selection = { kind: 'edge', id: snapshot.edges[snapshot.edges.length - 1].id };
    status.textContent = 'Ports connected.';
    viewport.focus({ preventScroll: true });
    paint(); emit();
  }

  function cancelInteraction() {
    const current = interaction;
    interaction = null; pendingPort = null;
    if (current?.type === 'node') {
      const node = nodeById(current.id);
      if (node) { node.x = current.x; node.y = current.y; }
    } else if (current?.type === 'pan') {
      view.panX = current.panX; view.panY = current.panY;
    }
    if (current && viewport.hasPointerCapture(current.pointerId)) viewport.releasePointerCapture(current.pointerId);
    paint();
  }

  function absorbScroll() {
    // Keep gestures in one coordinate frame: scene edits and scaling can shrink
    // the scroll extent and clamp native focus scrolling between pointer events.
    view.panX -= viewport.scrollLeft; view.panY -= viewport.scrollTop;
    viewport.scrollLeft = 0; viewport.scrollTop = 0;
    paint();
  }

  function startPan(event) {
    absorbScroll();
    interaction = { type: 'pan', pointerId: event.pointerId, clientX: event.clientX, clientY: event.clientY, panX: view.panX, panY: view.panY, moved: false };
    viewport.setPointerCapture(event.pointerId);
  }

  listen(viewport, 'pointerdown', event => {
    if (interaction || (event.button !== 0 && event.button !== 1)) return;
    event.preventDefault();
    viewport.focus({ preventScroll: true });
    pendingPort = null; status.textContent = '';
    if (event.button === 1) { startPan(event); return; }
    const port = event.target.closest?.('.plaina-canvas-port');
    if (port) {
      const direction = port.dataset.direction;
      if (direction !== 'out' && direction !== 'in') return;
      interaction = { type: 'connect', pointerId: event.pointerId, port: { node: port.dataset.node, port: port.dataset.port, direction } };
      viewport.setPointerCapture(event.pointerId);
      status.textContent = 'Drop on a port with the opposite direction. Escape cancels.';
      paint(); return;
    }
    const nodeElement = event.target.closest?.('.plaina-canvas-node');
    if (nodeElement) {
      const node = nodeById(nodeElement.dataset.node); if (!node) return;
      absorbScroll();
      select('node', node.id);
      nodeElement.focus({ preventScroll: true });
      const world = pointerWorld(event, viewport, view);
      interaction = { type: 'node', pointerId: event.pointerId, id: node.id, x: node.x, y: node.y, dx: world.x - node.x, dy: world.y - node.y, moved: false };
      viewport.setPointerCapture(event.pointerId); return;
    }
    if (event.target.closest?.('.plaina-canvas-edge')) { select('edge', event.target.closest('.plaina-canvas-edge').dataset.edge); return; }
    selection = null; paint(); startPan(event);
  });
  listen(viewport, 'pointermove', event => {
    if (!interaction || event.pointerId !== interaction.pointerId) return;
    if (interaction.type === 'pan') {
      const dx = event.clientX - interaction.clientX; const dy = event.clientY - interaction.clientY;
      if (Math.abs(dx) + Math.abs(dy) > 2) interaction.moved = true;
      view.panX = interaction.panX + dx; view.panY = interaction.panY + dy; paint();
    } else if (interaction.type === 'node') {
      const world = pointerWorld(event, viewport, view); const node = nodeById(interaction.id);
      if (node) {
        node.x = world.x - interaction.dx; node.y = world.y - interaction.dy;
        interaction.moved = node.x !== interaction.x || node.y !== interaction.y;
        paint();
      }
    } else if (interaction.type === 'connect') {
      interaction.end = pointerWorld(event, viewport, view); paint();
    }
  });
  listen(viewport, 'pointerup', event => {
    if (!interaction || event.pointerId !== interaction.pointerId) return;
    const current = interaction;
    interaction = null;
    if (viewport.hasPointerCapture(event.pointerId)) viewport.releasePointerCapture(event.pointerId);
    paint();
    if (current.type === 'node' && current.moved) emit();
    if (current.type === 'connect') {
      const targetElement = document.elementFromPoint(event.clientX, event.clientY)?.closest?.('.plaina-canvas-port');
      if (targetElement && viewport.contains(targetElement)) {
        connect(current.port, { node: targetElement.dataset.node, port: targetElement.dataset.port, direction: targetElement.dataset.direction });
      } else status.textContent = 'Connection cancelled.';
    }
  });
  for (const type of ['pointercancel', 'lostpointercapture']) {
    listen(viewport, type, event => {
      if (interaction?.pointerId === event.pointerId) cancelInteraction();
    });
  }
  listen(viewport, 'click', event => {
    const port = event.target.closest?.('.plaina-canvas-port');
    if (port) {
      if (event.detail !== 0) return;
      const next = {node: port.dataset.node, port: port.dataset.port, direction: port.dataset.direction};
      if (pendingPort) { const first = pendingPort; pendingPort = null; connect(first, next); }
      else { pendingPort = next; status.textContent = 'Choose a port with the opposite direction. Escape cancels.'; }
      paint(); return;
    }
    const nodeElement = event.target.closest?.('.plaina-canvas-node');
    if (nodeElement) { select('node', nodeElement.dataset.node); return; }
    const edgeElement = event.target.closest?.('.plaina-canvas-edge');
    if (edgeElement) select('edge', edgeElement.dataset.edge);
  });
  listen(viewport, 'focusin', event => {
    const edge = event.target.closest?.('.plaina-canvas-edge');
    const node = event.target.closest?.('.plaina-canvas-node');
    if (edge) select('edge', edge.dataset.edge);
    else if (node) select('node', node.dataset.node);
  });
  listen(viewport, 'wheel', event => {
    event.preventDefault();
    if (interaction || event.deltaY === 0) return;
    absorbScroll();
    const bounds = viewport.getBoundingClientRect(); const before = pointerWorld(event, viewport, view);
    const nextZoom = Math.min(2.5, Math.max(0.35, view.zoom * (event.deltaY < 0 ? 1.1 : 1 / 1.1)));
    view.zoom = nextZoom;
    view.panX = event.clientX - bounds.left + viewport.scrollLeft - before.x * view.zoom;
    view.panY = event.clientY - bounds.top + viewport.scrollTop - before.y * view.zoom;
    paint();
  }, { passive: false });
  listen(viewport, 'scroll', () => paint());
  function deleteSelection() {
    if (!selection) return;
    cancelInteraction();
    if (selection.kind === 'node') {
      const removed = selection.id; snapshot = { nodes: snapshot.nodes.filter(node => node.id !== removed), edges: snapshot.edges.filter(edge => edge.source.node !== removed && edge.target.node !== removed) };
    } else snapshot = { ...snapshot, edges: snapshot.edges.filter(edge => edge.id !== selection.id) };
    selection = null; viewport.focus({ preventScroll: true }); paint(); emit();
  }
  listen(root, 'compositionstart', () => { composing = true; });
  listen(root, 'compositionend', () => { composing = false; });
  listen(root, 'focusout', event => {
    // A compositionend outside this mount may never reach its listeners.
    if (!root.contains(event.relatedTarget)) composing = false;
  });
  listen(viewport, 'keydown', event => {
    if (event.defaultPrevented || composing || event.isComposing || event.keyCode === 229
        || event.ctrlKey || event.metaKey || event.altKey || event.getModifierState('AltGraph')
        || destroyed || !root.isConnected) return;
    const delta = { ArrowLeft: [-1, 0], ArrowRight: [1, 0], ArrowUp: [0, -1], ArrowDown: [0, 1] }[event.key];
    if (delta) {
      if (interaction || pendingPort
          || event.target !== document.activeElement) return;
      // Match the current card itself by identity, excluding ports and stale DOM.
      const entry = [...nodeElements].find(([, card]) => card === event.target && viewport.contains(card));
      if (!entry) return;
      const node = nodeById(entry[0]);
      const step = event.shiftKey ? 10 : 1;
      const x = node.x + delta[0] * step; const y = node.y + delta[1] * step;
      if (!finiteNumber(x) || !finiteNumber(y)) return;
      event.preventDefault();
      node.x = x; node.y = y;
      selection = { kind: 'node', id: node.id };
      paint();
      // A synchronous host setState owns the final graph; do no local writes after emit.
      emit(); return;
    }
    if (event.shiftKey) return;
    if (event.key === 'Escape') { event.preventDefault(); cancelInteraction(); status.textContent = 'Gesture cancelled.'; return; }
    if (['Delete', 'Backspace'].includes(event.key) && selection) { event.preventDefault(); deleteSelection(); }
    if (['Enter', ' '].includes(event.key) && event.target.matches('.plaina-canvas-edge, .plaina-canvas-node')) {
      event.preventDefault(); event.target.focus();
    }
  });
  listen(remove, 'click', deleteSelection);
  listen(retry, 'click', () => {
    if (!failedProposal) return;
    cancelInteraction();
    emit(failedProposal);
  });
  listen(run, 'click', () => {
    cancelInteraction();
    onRun(selection?.kind === 'node' ? [selection.id] : snapshot.nodes.map(node => node.id));
  });
  listen(zoomIn, 'click', () => { cancelInteraction(); view.zoom = Math.min(2.5, view.zoom * 1.1); paint(); });
  listen(zoomOut, 'click', () => { cancelInteraction(); view.zoom = Math.max(0.35, view.zoom / 1.1); paint(); });
  listen(zoomReset, 'click', () => { cancelInteraction(); view.zoom = 1; view.panX = 0; view.panY = 0; paint(); });
  // Hidden tabs have no port layout yet; refresh once shown, resized, or reflowed.
  const layoutObserver = new document.defaultView.ResizeObserver(() => {
    if (!destroyed) paint();
  });
  layoutObserver.observe(viewport);
  paint();

  return {
    setState(nextState) {
      if (destroyed) return;
      const next = validateState(nextState);
      reportGeneration += 1;
      reportingFailure(null);
      const focusedNode = [...nodeElements].find(([, card]) => card === document.activeElement)?.[0];
      cancelInteraction();
      if (scene.contains(document.activeElement)) viewport.focus({ preventScroll: true });
      snapshot = next; selection = null; status.textContent = ''; paint(true);
      if (focusedNode) nodeElements.get(focusedNode)?.focus({ preventScroll: true });
    },
    destroy() {
      if (destroyed) return;
      destroyed = true; reportGeneration += 1; failedProposal = null;
      events.abort(); layoutObserver.disconnect(); cancelInteraction(); root.remove();
      nodeElements.clear(); portElements.clear(); edgeElements.clear(); selection = null;
    },
  };
}
