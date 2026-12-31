import assert from 'node:assert/strict';
import { after, before, test } from 'node:test';
import { access, mkdtemp, readFile, rm, writeFile } from 'node:fs/promises';
import { spawn, spawnSync } from 'node:child_process';
import { delimiter, join, resolve } from 'node:path';
import { once } from 'node:events';

function requireEnvironment(name) {
  const value = process.env[name];
  if (!value) throw new Error(name + ' must be set by the pytest browser entry point');
  return resolve(value);
}
const scratch = requireEnvironment('PLAINA_TEST_TMPDIR');
const python = requireEnvironment('PLAINA_PYTHON');
const installedTarget = requireEnvironment('PLAINA_INSTALLED_TARGET');
const testsTarget = requireEnvironment('PLAINA_TESTS_TARGET');
let host, workspace, browser, cdp, profile, separationRef, hostAddress;
const commandStarts = [];

class CDP {
  constructor(socket) {
    this.socket = socket; this.id = 0; this.pending = new Map(); this.handlers = new Map();
    socket.addEventListener('message', event => {
      const message = JSON.parse(event.data);
      if (message.method) {
        for (const handler of this.handlers.get(message.method) || []) handler(message.params);
        return;
      }
      const pending = this.pending.get(message.id);
      if (!pending) return; this.pending.delete(message.id);
      message.error ? pending.reject(new Error(JSON.stringify(message.error))) : pending.resolve(message.result);
    });
  }
  on(method, handler) {
    if (!this.handlers.has(method)) this.handlers.set(method, new Set());
    this.handlers.get(method).add(handler);
  }
  call(method, params = {}) {
    const id = ++this.id;
    return new Promise((resolve, reject) => {
      const timer = setTimeout(() => { this.pending.delete(id); reject(new Error('Timed out: ' + method)); }, 8000);
      this.pending.set(id, {resolve: value => { clearTimeout(timer); resolve(value); }, reject: error => { clearTimeout(timer); reject(error); }});
      this.socket.send(JSON.stringify({id, method, params}));
    });
  }
  async callFunction(functionDeclaration, args = []) {
    const result = await this.call('Runtime.callFunctionOn', {
      objectId: (await this.call('Runtime.evaluate', {expression: 'window', returnByValue: false})).result.objectId,
      functionDeclaration: typeof functionDeclaration === 'function' ? functionDeclaration.toString() : functionDeclaration, arguments: args.map(value => ({value})), awaitPromise: true, returnByValue: true,
    });
    if (result.exceptionDetails) throw new Error(result.exceptionDetails.exception?.description || result.exceptionDetails.text);
    return result.result.value;
  }
}

async function waitFor(check, message) {
  const deadline = Date.now() + 8000;
  while (Date.now() < deadline) { if (await check()) return; await new Promise(resolve => setTimeout(resolve, 20)); }
  throw new Error(message);
}
function exited(child) { return !child || child.pid === undefined || child.exitCode !== null || child.signalCode !== null; }
async function waitForExit(child, milliseconds) {
  if (exited(child)) return true;
  let timer;
  try {
    await Promise.race([
      once(child, 'exit'),
      new Promise(resolve => { timer = setTimeout(resolve, milliseconds); }),
    ]);
  } finally {
    clearTimeout(timer);
  }
  return exited(child);
}
async function stopProcessTree(child, label) {
  if (exited(child)) return;
  if (process.platform === 'win32') {
    const result = spawnSync('taskkill.exe', ['/PID', String(child.pid), '/T', '/F'], {
      encoding: 'utf8', timeout: 5000, windowsHide: true,
    });
    if (result.error) {
      if (await waitForExit(child, 1000)) return;
      throw new Error('Could not stop ' + label + ': ' + result.error.message, {cause: result.error});
    }
    if (result.status !== 0 && !(await waitForExit(child, 1000))) {
      throw new Error('Could not stop ' + label + ': ' + (result.stderr || 'taskkill exited ' + result.status));
    }
  } else {
    child.kill('SIGTERM');
  }
  if (await waitForExit(child, 4000)) return;
  if (process.platform !== 'win32') child.kill('SIGKILL');
  if (!(await waitForExit(child, 2000))) throw new Error(label + ' did not exit after termination');
}
function readHostAddress(child) { return new Promise((resolve, reject) => {
  let text = '';
  const timer = setTimeout(() => { cleanup(); reject(new Error('Loopback host did not publish its address')); }, 8000);
  const cleanup = () => {
    clearTimeout(timer);
    child.stdout.off('data', onData);
    child.off('error', onError);
    child.off('exit', onExit);
  };
  const onData = chunk => {
    text += chunk;
    if (!text.includes('\n')) return;
    const line = text.split(/\r?\n/)[0];
    if (line) { cleanup(); resolve(line); }
  };
  const onError = error => { cleanup(); reject(new Error('Could not start loopback host: ' + error.message, {cause: error})); };
  const onExit = (code, signal) => {
    cleanup(); reject(new Error('Loopback host exited before publishing its address (code ' + code + ', signal ' + signal + ')'));
  };
  child.stdout.on('data', onData);
  child.once('error', onError);
  child.once('exit', onExit);
}); }
const state = {
  version: 1,
  tabs: {tabs: [{id: 'notes', title: 'Notes graph'}], activeId: 'notes'},
  pages: [{id: 'notes', selectedId: null, graph: {nodes: [
    {id: 'node-1', label: 'Source', x: 60, y: 70, inputs: {}, ports: [{id: 'out', label: 'Output', direction: 'out'}]},
    {id: 'notes-display', label: 'Review text', x: 370, y: 160, inputs: {}, ports: [{id: 'in', label: 'Input', direction: 'in'}]},
    {id: 'node-2', label: 'Text', x: 280, y: 80, inputs: {}, ports: [{id: 'out', label: 'Output', direction: 'out'}]},
    {id: 'node-3', label: 'Sink', x: 380, y: 80, inputs: {}, ports: [{id: 'in', label: 'Input', direction: 'in'}]},
  ], edges: [{id: 'notes-link', source: {node: 'node-1', port: 'out'}, target: {node: 'notes-display', port: 'in'}}]}}],
  definitions: [
    {id: 'text', title: 'Text', inputs: {}, ports: [{id: 'out', label: 'Output', direction: 'out'}]},
    {id: 'display', title: 'Display', inputs: {}, ports: [{id: 'in', label: 'Input', direction: 'in'}]},
  ], executions: [],
};
const adopted = structuredClone(state);
adopted.pages[0].graph.nodes[2].y = 266;
adopted.pages[0].graph.nodes[3].y = 372;

before(async () => {
  await access(scratch);
  await access(python);
  await access(installedTarget);
  await access(testsTarget);
  workspace = await mkdtemp(join(scratch, 'plaina-separation-host-'));
  const producerSource = [
    'def execute(context, inputs):',
    '    current = context.runtime.read({"kind": "state_current", "instance": context.instance})',
    '    return {"value": {"value": {"kind": "json", "value": current["value"]["value"]["request"]}, "sources": current["sources"]}}',
  ].join('\n');
  const setup = String.raw`import json
import sys
from plaina import layout
from plaina.runtime import open_workspace
from test_layout_node import retained
from test_runtime import add, binding, definition, edit, page, port, put

graph = json.loads(sys.argv[1])
request = {'graph': graph, 'node_ids': ['node-3', 'node-2'], 'node_dimensions': {node['id']: [180, 90] for node in graph['nodes']}, 'gap': 16}
source = json.loads(sys.argv[2])
schema = {'type': 'object', 'required': ['kind', 'value'], 'additionalProperties': False, 'properties': {'kind': {'const': 'json'}, 'value': {'type': 'object'}}}
with open_workspace(sys.argv[3]) as runtime:
    root = page(runtime)
    code = retained(runtime, root, layout)
    leaf = put(runtime, layout.separation_definition(code))
    producer = definition(runtime, runtime.sources, source, [port('value', schema=schema)], state={'schema': {'type': 'object', 'required': ['request'], 'additionalProperties': False, 'properties': {'request': {'type': 'object'}}}, 'initial': {'request': request}})
    refs = edit(runtime, root, [add('producer', producer), add('separation', leaf)])['refs']
    edit(runtime, root, [binding(('producer', 'value'), ('separation', 'request'))])
    print(json.dumps(refs['separation']))`;
  const prepared = spawnSync(python, ['-B', '-c', setup, JSON.stringify(state.pages[0].graph), JSON.stringify(producerSource), workspace], {
    cwd: resolve('.'), env: {...process.env, PYTHONPATH: [installedTarget, testsTarget].join(delimiter)}, encoding: 'utf8',
    timeout: 30000, windowsHide: true,
  });
  assert.ifError(prepared.error);
  assert.equal(prepared.status, 0, prepared.stderr);
  separationRef = JSON.parse(prepared.stdout.trim().split(/\r?\n/).at(-1));
  host = spawn(python, ['-B', '-m', 'plaina.host', workspace, '--port', '0'], {
    cwd: resolve('.'), env: {...process.env, PYTHONPATH: [installedTarget, testsTarget].join(delimiter)},
    stdio: ['ignore', 'pipe', 'inherit'], windowsHide: true,
  });
  const output = await readHostAddress(host);
  hostAddress = output;
  const executable = requireEnvironment('PLAINA_BROWSER');
  try { await access(executable); } catch (error) {
    throw new Error('Configured Chrome executable is unavailable: ' + executable, {cause: error});
  }
  profile = await mkdtemp(join(scratch, 'plaina-separation-browser-'));
  browser = spawn(executable, ['--headless=new', '--no-first-run', '--no-default-browser-check', '--disable-background-networking', '--remote-debugging-address=127.0.0.1', '--remote-debugging-port=0', '--user-data-dir=' + profile, 'about:blank'], {windowsHide: true, stdio: 'ignore'});
  let browserStartFailure;
  browser.once('error', error => { browserStartFailure = error; });
  let devtoolsPort;
  await waitFor(async () => {
    if (browserStartFailure) throw new Error('Could not start Chrome: ' + browserStartFailure.message, {cause: browserStartFailure});
    if (exited(browser)) throw new Error('Chrome exited before publishing DevTools (code ' + browser.exitCode + ', signal ' + browser.signalCode + ')');
    try {
      devtoolsPort = (await readFile(join(profile, 'DevToolsActivePort'), 'utf8')).split('\n')[0];
      return /^\d+$/.test(devtoolsPort);
    } catch (error) {
      if (error.code === 'ENOENT') return false;
      throw error;
    }
  }, 'browser did not publish a DevTools port');
  let pages;
  await waitFor(async () => {
    try {
      const response = await fetch('http://127.0.0.1:' + devtoolsPort + '/json/list');
      if (!response.ok) throw new Error('DevTools returned HTTP ' + response.status);
      pages = await response.json();
      return pages.length > 0;
    } catch (error) {
      if (error.cause?.code === 'ECONNREFUSED') return false;
      throw error;
    }
  }, 'DevTools did not accept connections');
  const page = pages.find(item => item.type === 'page');
  if (!page) throw new Error('DevTools did not expose a browser page');
  const socket = new WebSocket(page.webSocketDebuggerUrl);
  let socketTimer;
  try {
    await Promise.race([
    once(socket, 'open'),
    once(socket, 'error').then(([error]) => Promise.reject(new Error('Could not connect to Chrome DevTools: ' + error.message, {cause: error}))),
      new Promise((_, reject) => { socketTimer = setTimeout(() => reject(new Error('Timed out connecting to Chrome DevTools')), 8000); }),
    ]);
  } finally {
    clearTimeout(socketTimer);
  }
  cdp = new CDP(socket);
  await cdp.call('Emulation.setDeviceMetricsOverride', {width: 1440, height: 900, deviceScaleFactor: 1, mobile: false});
  await cdp.call('Network.enable');
  cdp.on('Network.requestWillBeSent', request => {
    if (new URL(request.request.url).pathname === '/api/command') commandStarts.push(request.requestId);
  });
  const navigation = await cdp.call('Page.navigate', {url: output + '/'});
  if (navigation.errorText) throw new Error('Host navigation failed: ' + navigation.errorText);
  await waitFor(() => cdp.callFunction('function(expected) { return document.readyState === "complete" && location.href === expected; }', [output + "/"]), 'host page did not load at the loopback URL');
});

after(async () => {
  const closed = await Promise.allSettled(cdp ? [cdp.call('Browser.close')] : []);
  if (closed[0]?.status === 'fulfilled') await waitForExit(browser, 4000);
  const stopped = await Promise.allSettled([stopProcessTree(browser, 'Chrome'), stopProcessTree(host, 'loopback host')]);
  const removals = [];
  if (profile && exited(browser)) removals.push(rm(profile, {recursive: true, force: true, maxRetries: 3}));
  if (workspace && exited(host)) removals.push(rm(workspace, {recursive: true, force: true}));
  const removed = await Promise.allSettled(removals);
  const failures = [...closed, ...stopped, ...removed].filter(result => result.status === 'rejected').map(result => result.reason);
  if (failures.length) {
    const details = failures.map(error => error.name + ': ' + error.message).join('; ');
    throw new AggregateError(failures, 'Browser separation cleanup failed: ' + details);
  }
});

test('separate and reopen in Chrome', async () => {
  await cdp.callFunction('async function(initialState, reference) { const {mountWorkspace, createLocalAdapter} = await import("/workbench.js"); const container = document.querySelector("#workspace"); container.replaceChildren(); const adapter = createLocalAdapter(localStorage, "workflow-separation-test"); window.view = mountWorkspace({container, state: initialState, adapter}); window.separationRef = reference; }', [state, separationRef]);
  const observed = await cdp.callFunction(async function previewSeparation() {
    const before = window.view.getState();
    const response = await fetch('/api/evaluate', {method: 'POST', headers: {'content-type': 'application/json'}, body: JSON.stringify({port: {node: window.separationRef, port: 'value'}, frame: null})});
    const preview = await response.json();
    return {before, after: window.view.getState(), preview, status: response.status};
  });
  observed.commandRequests = commandStarts.length;
  assert.equal(observed.status, 200);
  assert.deepEqual(observed.before.pages[0].graph.nodes.map(item=>item.y), [70, 160, 80, 80]);
  assert.deepEqual(observed.after, observed.before);
  assert.deepEqual(observed.preview.value.value.nodes.map(item=>item.y), [70, 160, 266, 372]);
  assert.deepEqual(observed.preview.value.value.nodes.map(item=>item.x), [60, 370, 280, 380]);
  assert.equal(observed.commandRequests, 0);
  assert.equal(commandStarts.length, 0);
  const overlapHit = await cdp.callFunction(function measureOverlap() {const cards=[...document.querySelectorAll(".wb-canvas article")];const first=cards.find((item,index)=>cards.slice(index+1).some(other=>{const a=item.getBoundingClientRect(),b=other.getBoundingClientRect();return a.left<b.right&&b.left<a.right&&a.top<b.bottom&&b.top<a.bottom}));const second=cards.find((item,index)=>cards.indexOf(item)>cards.indexOf(first)&&(()=>{const a=first.getBoundingClientRect(),b=item.getBoundingClientRect();return a.left<b.right&&b.left<a.right&&a.top<b.bottom&&b.top<a.bottom})());const a=first.getBoundingClientRect(),b=second.getBoundingClientRect(),x=(Math.max(a.left,b.left)+Math.min(a.right,b.right))/2,y=(Math.max(a.top,b.top)+Math.min(a.bottom,b.bottom))/2,elements=document.elementsFromPoint(x,y);return {top:elements.find(item=>item.matches("article"))?.dataset.node,visible:elements.filter(item=>item.matches("article")).map(item=>item.dataset.node)}});
  assert.equal(overlapHit.top, 'node-3');
  assert.ok(overlapHit.visible.includes('node-2'));
  await cdp.callFunction('function(graph){const current=window.view.getState();current.pages[0].graph=graph;window.view.setState(current);}', [observed.preview.value.value]);
  const placed = await cdp.callFunction(function measurePlacedCards() {const cards=[...document.querySelectorAll(".wb-canvas article")].map(item=>item.getBoundingClientRect());return {ys:[...document.querySelectorAll(".wb-canvas article")].map(item=>Number.parseFloat(item.style.top)),titles:[...document.querySelectorAll(".wb-canvas article h3")].map(item=>item.textContent),overlap:cards.flatMap((a,i)=>cards.slice(i+1).filter(b=>a.left<b.right&&b.left<a.right&&a.top<b.bottom&&b.top<a.bottom)).length}});
  assert.deepEqual(placed.ys, [70, 160, 266, 372]);
  assert.deepEqual(placed.titles, ['Source', 'Review text', 'Text', 'Sink']);
  assert.equal(placed.overlap, 0);
  const hit = await cdp.callFunction(function hitTitles() {const result={}; for (const card of document.querySelectorAll(".wb-canvas article")) { const title=card.querySelector("h3"), r=title.getBoundingClientRect(); result[card.dataset.node]=document.elementsFromPoint(r.left+r.width/2,r.top+r.height/2).includes(title); } return result;});
  assert.deepEqual(hit, {'node-1': true, 'notes-display': true, 'node-2': true, 'node-3': true});
  const adoptionCommands = commandStarts.length;
  assert.equal(adoptionCommands, 0);
  assert.equal(commandStarts.length, 0);
  await cdp.callFunction(function saveWorkspace() { return ([...document.querySelectorAll(".wb-toolbar button")].find(button=>button.textContent==="Save")).click(); });
  await waitFor(() => cdp.callFunction(function savedStatus() { return document.querySelector(".wb-status")?.textContent === "Saved workspace."; }), 'Save was not acknowledged');
  assert.deepEqual(await cdp.callFunction(function readSavedState() { return window.view.getState(); }), adopted);
  const documentBeforeReload = await cdp.callFunction(function readDocumentIdentity() { return performance.timeOrigin; });
  const frameBeforeReload = (await cdp.call('Page.getFrameTree')).frameTree.frame;
  await cdp.call('Page.reload');
  await waitFor(async function newHostDocument() {
    const current = (await cdp.call('Page.getFrameTree')).frameTree.frame;
    return current.loaderId !== frameBeforeReload.loaderId && current.url === hostAddress + '/';
  }, 'reload did not create a new host document');
  await waitFor(() => cdp.callFunction('function(expected, previous) { return document.readyState === "complete" && location.href === expected && performance.timeOrigin !== previous; }', [hostAddress + '/', documentBeforeReload]), 'reload did not complete in a new document at the host URL');
  await cdp.callFunction('async function() { const {mountWorkspace, createLocalAdapter} = await import("/workbench.js"); const container=document.querySelector("#workspace"); container.replaceChildren(); window.view=mountWorkspace({container, adapter:createLocalAdapter(localStorage, "workflow-separation-test")}); [...document.querySelectorAll(".wb-toolbar button")].find(button=>button.textContent==="Load").click(); }');
  await waitFor(() => cdp.callFunction(function loadedStatus() { return document.querySelector(".wb-status")?.textContent === "Loaded workspace."; }), 'saved graph did not load');
  const beforeFit = await cdp.callFunction('function() { return [...document.querySelectorAll(".wb-canvas article")].map(card => card.getBoundingClientRect().toJSON()); }');
  await cdp.callFunction(function fitGraph() { return document.querySelector(".plaina-canvas-fit").click(); });
  const measureFinalGraph = function measureFinalGraph() {
    const hitWithin = (target, pointX, pointY) => target.contains(document.elementFromPoint(pointX, pointY));
    const centerHit = target => { const rect = target.getBoundingClientRect(); return hitWithin(target, rect.left + rect.width / 2, rect.top + rect.height / 2); };
    const path = document.querySelector("[data-edge=notes-link]"), matrix = path.getScreenCTM();
    const start = path.getPointAtLength(0).matrixTransform(matrix), end = path.getPointAtLength(path.getTotalLength()).matrixTransform(matrix);
    const cards = [...document.querySelectorAll(".wb-canvas article")], rects = cards.map(item => item.getBoundingClientRect());
    const titles = cards.map(item => item.querySelector("h3").textContent);
    const titleHits = cards.map(item => centerHit(item.querySelector("h3"))), topHits = cards.map(centerHit);
    const ports = [...document.querySelectorAll(".plaina-canvas-port")].map(item => {
      const rect = item.getBoundingClientRect(), edgeX = item.classList.contains("out") ? rect.right : rect.left;
      return {node: item.dataset.node, port: item.dataset.port, rect: {x: edgeX, y: rect.top + rect.height / 2}, hit: hitWithin(item, edgeX, rect.top + rect.height / 2)};
    });
    return {state: view.getState(), cards: rects.map(rect => rect.toJSON()), titles, titleHits, topHits, overlap: rects.flatMap((a, index) => rects.slice(index + 1).filter(b => a.left < b.right && b.left < a.right && a.top < b.bottom && b.top < a.bottom)).length, ports, start: {x: start.x, y: start.y}, end: {x: end.x, y: end.y}};
  };
  const final = await cdp.callFunction(measureFinalGraph);
  assert.deepEqual(final.state, adopted);
  assert.equal(final.cards.length, 4);
  assert.ok(final.cards.some((card, index) => ['x', 'y', 'width', 'height'].some(field => Math.abs(card[field] - beforeFit[index][field]) > 2)), 'Fit did not change rendered card geometry');
  assert.deepEqual(final.titles, ['Source', 'Review text', 'Text', 'Sink']);
  assert.deepEqual(final.titleHits, [true, true, true, true]);
  assert.deepEqual(final.topHits, [true, true, true, true]);
  assert.equal(final.overlap, 0);
  assert.equal(final.ports.length, 4);
  assert.equal(final.ports.every(port => port.hit), true, JSON.stringify(final.ports));
  const output = final.ports.find(port => port.node === 'node-1' && port.port === 'out');
  const input = final.ports.find(port => port.node === 'notes-display' && port.port === 'in');
  assert.ok(Math.abs(final.start.x - output.rect.x) <= 2 && Math.abs(final.start.y - output.rect.y) <= 2, JSON.stringify(final));
  assert.ok(Math.abs(final.end.x - input.rect.x) <= 2 && Math.abs(final.end.y - input.rect.y) <= 2, JSON.stringify(final));
  const screenshot = await cdp.call('Page.captureScreenshot', {format: 'png'});
  await writeFile(join(scratch, 'workflow-separation.png'), Buffer.from(screenshot.data, 'base64'));
  await cdp.callFunction(function obstructGraph() {
    const overlay = document.createElement('div');
    overlay.id = 'blocking-overlay';
    overlay.style.cssText = 'position:fixed;inset:0;z-index:2147483647;pointer-events:auto';
    document.body.append(overlay);
  });
  try {
    const blocked = await cdp.callFunction(measureFinalGraph);
    assert.deepEqual(blocked.titleHits, [false, false, false, false]);
    assert.deepEqual(blocked.topHits, [false, false, false, false]);
    assert.equal(blocked.ports.length, 4);
    assert.equal(blocked.ports.every(port => !port.hit), true, JSON.stringify(blocked.ports));
  } finally {
    await cdp.callFunction(function uncoverGraph() { document.querySelector('#blocking-overlay').remove(); });
  }
  const uncovered = await cdp.callFunction(measureFinalGraph);
  assert.deepEqual(uncovered.titleHits, [true, true, true, true]);
  assert.deepEqual(uncovered.topHits, [true, true, true, true]);
  assert.equal(uncovered.ports.every(port => port.hit), true, JSON.stringify(uncovered.ports));
});
