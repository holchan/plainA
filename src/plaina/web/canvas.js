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
  // Reserve space for every percentage in 35..250 so painting a new zoom
  // cannot wrap the toolbar and change the viewport used by Fit graph.
  zoomReset.style.width = '4em';
  zoomReset.style.flexShrink = '0'; zoomReset.style.whiteSpace = 'nowrap';
  const fit = makeElement(document, 'button', 'plaina-canvas-fit', 'Fit graph');
  fit.type = 'button';
  const fitSelection = makeElement(document, 'button', 'plaina-canvas-fit-selection', 'Fit selection');
  fitSelection.type = 'button';
  const hint = makeElement(document, 'span', 'plaina-canvas-hint', 'Drag nodes · connect ports · Delete removes selection');
  const retry = makeElement(document, 'button', 'plaina-canvas-retry', 'Retry edit');
  retry.type = 'button'; retry.hidden = true; retry.disabled = true;
  toolbar.append(run, remove, zoomOut, zoomIn, zoomReset, fit, retry, fitSelection, hint);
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
  // Explicit toggles keep even empty/singleton membership independent of focus.
  let groupSelection = false;
  let interaction = null;
  let destroyed = false;
  let failedProposal = null;
  let reportGeneration = 0;
  let edgeSequence = 0;
  let pendingPort = null;
  let composing = false;
  let toggleHeld = false;
  let selectingByPointer = false;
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
      card.setAttribute('role', 'button');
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
      const selected = selection?.kind === 'node' && selection.ids.has(node.id);
      card.classList.toggle('is-selected', selected);
      card.setAttribute('aria-pressed', String(Boolean(selected)));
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
    fitSelection.disabled = selection?.kind !== 'node';
    run.setAttribute('aria-label', selection?.kind === 'node'
      ? (selection.ids.size === 1 ? 'Run selected node' : 'Run selected nodes') : 'Run all nodes');
    zoomReset.textContent = `${Math.round(view.zoom * 100)}%`;
  }

  function select(kind, id) {
    groupSelection = false;
    selection = kind === 'node' ? { kind, ids: new Set([id]) } : { kind, id };
    paint();
  }

  function toggleNode(id) {
    groupSelection = true;
    const ids = selection?.kind === 'node' ? new Set(selection.ids) : new Set();
    if (!ids.delete(id)) ids.add(id);
    selection = ids.size ? { kind: 'node', ids } : null;
    paint();
  }

  function selectedPositions(id) {
    const ids = selection?.kind === 'node' && selection.ids.has(id) ? selection.ids : new Set([id]);
    return snapshot.nodes.filter(node => ids.has(node.id)).map(({ id, x, y }) => ({ id, x, y }));
  }

  function translate(positions, dx, dy) {
    // Validate the whole proposal before changing even one member.
    const next = positions.map(node => ({ id: node.id, x: node.x + dx, y: node.y + dy }));
    if (!next.every(node => finiteNumber(node.x) && finiteNumber(node.y))) return false;
    for (const position of next) Object.assign(nodeById(position.id), position);
    return true;
  }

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
    groupSelection = false;
    status.textContent = 'Ports connected.';
    viewport.focus({ preventScroll: true });
    paint(); emit();
  }

  function cancelInteraction() {
    const current = interaction;
    interaction = null; pendingPort = null;
    if (current?.type === 'node') {
      translate(current.positions, 0, 0);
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

  function fitNodes(selectedIds) {
    cancelInteraction();
    const targets = selectedIds ? snapshot.nodes.filter(node => selectedIds.has(node.id)) : snapshot.nodes;
    const previous = { ...view };
    const scrollLeft = viewport.scrollLeft; const scrollTop = viewport.scrollTop;
    const retryFit = selectedIds ? 'then choose Fit selection again.' : 'then choose Fit graph again.';
    const geometryMessage = 'Node geometry cannot be fitted. Correct the graph, ' + retryFit;
    const extentMessage = selectedIds
      ? 'Selection is too large to fit at 35%. Select fewer nodes or enlarge the canvas, then choose Fit selection again.'
      : 'Graph is too large to fit at 35%. Enlarge the canvas or reduce its extent, then choose Fit graph again.';
    function refuse(message) {
      Object.assign(view, previous);
      status.textContent = message;
      paint();
      viewport.scrollLeft = scrollLeft; viewport.scrollTop = scrollTop;
      paint();
    }
    // Status wrapping changes the usable viewport in narrow mounts. Measure
    // with the final success message in place; refusals replace it synchronously.
    status.textContent = selectedIds ? 'Selection fitted.' : targets.length ? 'Graph fitted.' : 'Empty canvas reset to 100%.';
    // The supplied viewport has no borders or padding. Preserve fractional CSS
    // dimensions: clientWidth/clientHeight round and can lose the 24px margin
    // or reject a graph that fits exactly at minimum zoom.
    const { width, height } = viewport.getBoundingClientRect();
    if (![width, height].every(finiteNumber)) return refuse(geometryMessage);
    if (!viewport.checkVisibility({ visibilityProperty: true }) || width <= 48 || height <= 48) {
      return refuse('Show or enlarge the canvas, ' + retryFit);
    }
    let left = Infinity; let top = Infinity; let right = -Infinity; let bottom = -Infinity;
    let supported = true;
    const transform = scene.style.transform;
    try {
      // Measure world sizes without the current camera: dividing transformed
      // rectangles by zoom carries browser rounding into the 35% fit boundary.
      scene.style.transform = 'none';
      for (const node of targets) {
        const card = nodeElements.get(node.id);
        const { width: w, height: h } = card.getBoundingClientRect();
        // CSS layout clamps extreme coordinates. Do not fit a different rectangle
        // from the one authored, or use dimensions lost to transform precision.
        if (![w, h, node.x + w, node.y + h].every(finiteNumber) || w <= 0 || h <= 0
            || Math.abs(card.offsetLeft - node.x) > 1 || Math.abs(card.offsetTop - node.y) > 1
            || node.x + w <= node.x || node.y + h <= node.y) {
          supported = false; break;
        }
        left = Math.min(left, node.x); top = Math.min(top, node.y);
        right = Math.max(right, node.x + w); bottom = Math.max(bottom, node.y + h);
      }
    } finally {
      scene.style.transform = transform;
      // Measurement can clamp native scroll. Restore it with the camera before
      // deciding whether to keep a fit or preserve the post-cancellation view.
      viewport.scrollLeft = scrollLeft; viewport.scrollTop = scrollTop;
    }
    if (!supported) return refuse(geometryMessage);
    const next = { panX: 0, panY: 0, zoom: 1 };
    let minimumCandidate = false;
    if (targets.length) {
      const zoom = Math.min(2.5, (width - 48) / (right - left), (height - 48) / (bottom - top));
      if (!finiteNumber(zoom)) return refuse(geometryMessage);
      // Fractional origins can round an exact 35% fit just below the limit.
      // Try the minimum camera and let actual DOM containment decide whether
      // it fits; genuinely oversized graphs still roll back synchronously.
      minimumCandidate = zoom < 0.35;
      next.zoom = Math.max(0.35, zoom);
      next.panX = (width - (right - left) * next.zoom) / 2 - left * next.zoom;
      next.panY = (height - (bottom - top) * next.zoom) / 2 - top * next.zoom;
    }
    if (!Object.values(next).every(finiteNumber)) {
      return refuse(geometryMessage);
    }
    Object.assign(view, next);
    viewport.scrollLeft = 0; viewport.scrollTop = 0;
    paint();
    // Validate the actual CSS transform, including browser precision limits,
    // before keeping it. Rollback stays synchronous and publishes no edit.
    const origin = viewport.getBoundingClientRect();
    let visibleLeft = Infinity; let visibleTop = Infinity;
    let visibleRight = -Infinity; let visibleBottom = -Infinity;
    for (const node of targets) {
      const rect = nodeElements.get(node.id).getBoundingClientRect();
      if (![rect.left, rect.top, rect.right, rect.bottom].every(finiteNumber)) {
        return refuse(geometryMessage);
      }
      // Allow only sub-millipixel readback noise, not missing visible padding
      // when the arithmetic-selected zoom was below the minimum.
      const tolerance = minimumCandidate ? 0.001 : 0.1;
      if (rect.left < origin.left + 24 - tolerance || rect.top < origin.top + 24 - tolerance
          || rect.right > origin.right - 24 + tolerance || rect.bottom > origin.bottom - 24 + tolerance) {
        return refuse(minimumCandidate ? extentMessage : geometryMessage);
      }
      visibleLeft = Math.min(visibleLeft, rect.left); visibleTop = Math.min(visibleTop, rect.top);
      visibleRight = Math.max(visibleRight, rect.right); visibleBottom = Math.max(visibleBottom, rect.bottom);
    }
    if (targets.length && (
      Math.abs((visibleLeft + visibleRight) / 2 - origin.left - origin.width / 2) > 0.1
      || Math.abs((visibleTop + visibleBottom) / 2 - origin.top - origin.height / 2) > 0.1)) {
      return refuse(geometryMessage);
    }
  }

  function startPan(event) {
    absorbScroll();
    interaction = { type: 'pan', pointerId: event.pointerId, clientX: event.clientX, clientY: event.clientY, panX: view.panX, panY: view.panY, moved: false };
    viewport.setPointerCapture(event.pointerId);
  }

  listen(viewport, 'pointerdown', event => {
    if (event.defaultPrevented || interaction || (event.button !== 0 && event.button !== 1)) return;
    const nodeElement = event.target.closest?.('.plaina-canvas-node');
    if (event.button === 0 && event.shiftKey && !event.ctrlKey && !event.metaKey && !event.altKey
        && !event.getModifierState('AltGraph') && nodeElement && nodeElements.get(nodeElement.dataset.node) === nodeElement) {
      event.preventDefault();
      pendingPort = null;
      selectingByPointer = true;
      nodeElement.focus({ preventScroll: true });
      selectingByPointer = false;
      toggleNode(nodeElement.dataset.node);
      return;
    }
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
    if (nodeElement) {
      const node = nodeById(nodeElement.dataset.node); if (!node) return;
      absorbScroll();
      if (selection?.kind !== 'node' || !selection.ids.has(node.id)) select('node', node.id);
      nodeElement.focus({ preventScroll: true });
      const world = pointerWorld(event, viewport, view);
      interaction = { type: 'node', pointerId: event.pointerId, positions: selectedPositions(node.id), world, moved: false };
      viewport.setPointerCapture(event.pointerId); return;
    }
    if (event.target.closest?.('.plaina-canvas-edge')) { select('edge', event.target.closest('.plaina-canvas-edge').dataset.edge); return; }
    selection = null; groupSelection = false; paint(); startPan(event);
  });
  listen(viewport, 'pointermove', event => {
    if (!interaction || event.pointerId !== interaction.pointerId) return;
    if (interaction.type === 'pan') {
      const dx = event.clientX - interaction.clientX; const dy = event.clientY - interaction.clientY;
      if (Math.abs(dx) + Math.abs(dy) > 2) interaction.moved = true;
      view.panX = interaction.panX + dx; view.panY = interaction.panY + dy; paint();
    } else if (interaction.type === 'node') {
      const world = pointerWorld(event, viewport, view);
      const dx = world.x - interaction.world.x; const dy = world.y - interaction.world.y;
      const accepted = translate(interaction.positions, dx, dy);
      if (!accepted) translate(interaction.positions, 0, 0);
      interaction.moved = accepted && (dx !== 0 || dy !== 0);
      paint();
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
    // Physical card presses already selected/toggled before a possible drag.
    // Their trailing click must neither toggle again nor collapse the group.
    if (nodeElement) {
      if (event.detail === 0 && (selection?.kind !== 'node' || !selection.ids.has(nodeElement.dataset.node))) {
        select('node', nodeElement.dataset.node);
      }
      return;
    }
    const edgeElement = event.target.closest?.('.plaina-canvas-edge');
    if (edgeElement) select('edge', edgeElement.dataset.edge);
  });
  listen(viewport, 'focusin', event => {
    const edge = event.target.closest?.('.plaina-canvas-edge');
    const node = event.target.closest?.('.plaina-canvas-node');
    if (groupSelection || selectingByPointer) return;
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
      const removed = selection.ids;
      snapshot = { ...snapshot, nodes: snapshot.nodes.filter(node => !removed.has(node.id)),
        edges: snapshot.edges.filter(edge => !removed.has(edge.source.node) && !removed.has(edge.target.node)) };
    } else snapshot = { ...snapshot, edges: snapshot.edges.filter(edge => edge.id !== selection.id) };
    selection = null; groupSelection = false; viewport.focus({ preventScroll: true }); paint(); emit();
  }
  listen(root, 'compositionstart', () => { composing = true; });
  listen(root, 'compositionend', () => { composing = false; });
  listen(root, 'focusout', event => {
    // A compositionend outside this mount may never reach its listeners.
    if (!root.contains(event.relatedTarget)) { composing = false; toggleHeld = false; }
  });
  listen(root, 'keyup', event => { if (event.key === ' ' || event.code === 'Space') toggleHeld = false; });
  listen(document.defaultView, 'blur', () => { toggleHeld = false; });
  listen(viewport, 'keydown', event => {
    if (event.defaultPrevented || composing || event.isComposing || event.keyCode === 229
        || event.altKey || event.getModifierState('AltGraph')
        || destroyed || !root.isConnected) return;
    const focused = [...nodeElements].find(([, card]) => card === event.target
      && card === document.activeElement && viewport.contains(card));
    if (event.key === ' ' && event.ctrlKey !== event.metaKey && !event.shiftKey) {
      if (!focused || interaction || pendingPort || event.repeat || toggleHeld) return;
      event.preventDefault(); toggleHeld = true;
      toggleNode(focused[0]); return;
    }
    if (event.ctrlKey || event.metaKey) return;
    const delta = { ArrowLeft: [-1, 0], ArrowRight: [1, 0], ArrowUp: [0, -1], ArrowDown: [0, 1] }[event.key];
    if (delta) {
      if (interaction || pendingPort
          || event.target !== document.activeElement) return;
      // Match the current card itself by identity, excluding ports and stale DOM.
      const entry = focused;
      if (!entry) return;
      const node = nodeById(entry[0]);
      const step = event.shiftKey ? 10 : 1;
      if (!translate(selectedPositions(node.id), delta[0] * step, delta[1] * step)) return;
      event.preventDefault();
      if (selection?.kind !== 'node' || !selection.ids.has(node.id)) select('node', node.id);
      paint();
      // A synchronous host setState owns the final graph; do no local writes after emit.
      emit(); return;
    }
    if (event.shiftKey) return;
    if (event.key === 'Escape') { event.preventDefault(); cancelInteraction(); status.textContent = 'Gesture cancelled.'; return; }
    if (['Delete', 'Backspace'].includes(event.key) && selection) { event.preventDefault(); deleteSelection(); }
    if (['Enter', ' '].includes(event.key) && event.target.matches('.plaina-canvas-edge, .plaina-canvas-node')) {
      event.preventDefault();
      if (edgeElements.get(event.target.dataset.edge) === event.target) select('edge', event.target.dataset.edge);
      event.target.focus();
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
    onRun(snapshot.nodes.filter(node => selection?.kind !== 'node' || selection.ids.has(node.id)).map(node => node.id));
  });
  listen(zoomIn, 'click', () => { cancelInteraction(); view.zoom = Math.min(2.5, view.zoom * 1.1); paint(); });
  listen(zoomOut, 'click', () => { cancelInteraction(); view.zoom = Math.max(0.35, view.zoom / 1.1); paint(); });
  listen(zoomReset, 'click', () => { cancelInteraction(); view.zoom = 1; view.panX = 0; view.panY = 0; paint(); });
  listen(fit, 'click', () => fitNodes());
  listen(fitSelection, 'click', () => {
    if (selection?.kind === 'node') fitNodes(selection.ids);
  });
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
      snapshot = next; selection = null; groupSelection = false; toggleHeld = false; status.textContent = ''; paint(true);
      if (focusedNode) nodeElements.get(focusedNode)?.focus({ preventScroll: true });
    },
    destroy() {
      if (destroyed) return;
      reportGeneration += 1; failedProposal = null;
      events.abort(); layoutObserver.disconnect(); cancelInteraction();
      destroyed = true; root.remove();
      nodeElements.clear(); portElements.clear(); edgeElements.clear(); selection = null;
    },
  };
}
