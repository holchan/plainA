import assert from 'node:assert/strict';
import {spawn} from 'node:child_process';
import {once} from 'node:events';
import {access, mkdtemp, readFile, writeFile} from 'node:fs/promises';
import {dirname, join} from 'node:path';
import {test} from 'node:test';
import {setTimeout as delay} from 'node:timers/promises';

async function until(check, label) {
  const end = Date.now() + 12000;
  while (Date.now() < end) {
    const result = await check();
    if (result) return result;
    await delay(25);
  }
  throw new Error('Timed out: ' + label);
}

class CDP {
  constructor(socket, errors, requests) {
    this.socket = socket; this.id = 0; this.pending = new Map();
    socket.addEventListener('message', event => {
      const message = JSON.parse(event.data);
      if (message.method === 'Runtime.exceptionThrown') errors.push(message.params.exceptionDetails.text);
      if (message.method === 'Runtime.consoleAPICalled' && message.params.type === 'error') errors.push(message.params.args);
      if (message.method === 'Network.loadingFailed') errors.push(message.params.errorText);
      if (message.method === 'Network.responseReceived' && message.params.response.status >= 400) errors.push(message.params.response.url);
      if (message.method === 'Network.requestWillBeSent') requests.push(message.params.request);
      if (message.method === 'Runtime.executionContextCreated' && message.params.context.auxData?.isDefault)
        this.contextId = message.params.context.id;
      if (message.method === 'Runtime.executionContextsCleared') this.contextId = null;
      const pending = this.pending.get(message.id);
      if (!pending) return;
      this.pending.delete(message.id); clearTimeout(pending.timer);
      message.error ? pending.reject(new Error(JSON.stringify(message.error))) : pending.resolve(message.result);
    });
  }
  call(method, params = {}) {
    const id = ++this.id;
    return new Promise((resolve, reject) => {
      const timer = setTimeout(() => { this.pending.delete(id); reject(new Error('Timeout ' + method)); }, 8000);
      this.pending.set(id, {resolve, reject, timer});
      this.socket.send(JSON.stringify({id, method, params}));
    });
  }
  async invoke(operation, ...values) {
    const result = await this.call('Runtime.callFunctionOn', {functionDeclaration: operation.toString(),
      executionContextId: this.contextId, arguments: values.map(value => ({value})),
      awaitPromise: true, returnByValue: true});
    if (result.exceptionDetails) throw new Error(result.exceptionDetails.exception?.description || result.exceptionDetails.text);
    return result.result.value;
  }
  async click(selector, label) {
    const point = await this.invoke(controlPoint, selector);
    assert.equal(point.label,label);
    for (const type of ['mousePressed','mouseReleased']) await this.call('Input.dispatchMouseEvent',
      {type,x:point.x,y:point.y,button:'left',clickCount:1});
    return point;
  }
}

function controlPoint(selector) {
  const button = document.querySelector(selector);
  if (!button) throw new Error('Missing hit target');
  const rect = button.getBoundingClientRect();
  const point = {x:rect.left+rect.width/2,y:rect.top+rect.height/2,label:button.textContent.trim()};
  if (rect.width <= 0 || rect.height <= 0 || button.disabled || document.elementFromPoint(point.x,point.y)!==button)
    throw new Error('Control is not hit-testable');
  return point;
}

async function loadReportLibrary() {
  const script = document.createElement('script');
  script.type = 'module';
  script.textContent = 'import * as library from "/workbench.js"; window.reportLibrary = library; window.reportLibraryReady();';
  await new Promise((resolve, reject) => {
    window.reportLibraryReady = resolve;
    script.onerror = () => reject(new Error('Report module failed to load'));
    document.head.appendChild(script);
  });
  delete window.reportLibraryReady;
}

async function mountReport({payload, area, selection}) {
  const {mountWorkspace, createLocalAdapter} = window.reportLibrary;
  const container = document.querySelector('#workspace');
  window.reportView?.destroy();
  container.replaceChildren();
  const state = graph => ({version: 1, tabs: {tabs: [{id: 'report', title: 'Report'}], activeId: 'report'},
    pages: [{id: 'report', selectedId: null, graph}], definitions: [], executions: []});
  async function read(query) {
    const response = await fetch('/api/read', {method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify(query)});
    if (!response.ok) throw new Error('Read failed: ' + response.status);
    return response.json();
  }
  window.runCalls = 0;
  window.originalGraph = payload.graph;
  window.observed = null;
  const style = document.querySelector('#report-size') || document.head.appendChild(document.createElement('style'));
  style.id = 'report-size';
  style.textContent = '#workspace .plaina-canvas-node { height: 90px; }';
  window.reportView = mountWorkspace({container, state: state(payload.graph), adapter: {
    ...createLocalAdapter(localStorage),
    run() { window.runCalls++; throw new Error('Readback attempted Run'); },
    async load() {
      const request = await read(area.read);
      const extracted = await read(selection.read);
      window.observed = {request, extracted};
      style.remove();
      return state(extracted.value.value.graph);
    },
  }});
  await document.fonts.ready;
  const viewport = container.querySelector('.plaina-canvas-viewport').getBoundingClientRect();
  const cards = [...container.querySelectorAll('article[data-node]')].map(card => {
    const rect = card.getBoundingClientRect();
    return [card.dataset.node, rect.left - viewport.left, rect.top - viewport.top, rect.width, rect.height];
  });
  const [, left, top] = cards[0];
  const [, startX, startY, width, height] = cards[1];
  return {cards, rect: [left, top, startX + width - left, startY + height - top]};
}

function measureWire() {
  const paths = [...document.querySelectorAll('path[data-edge]')];
  const wire = paths[0];
  const endpoints = [0, wire.getTotalLength()].map(length => {
    const point = wire.getPointAtLength(length).matrixTransform(wire.getScreenCTM());
    return [point.x, point.y];
  });
  const ports = [['manifest', 'value', 'right'], ['operation', 'input', 'left']].map(([node, port, side]) => {
    const button = document.querySelector('button[data-node="' + node + '"][data-port="' + port + '"]');
    const rect = button.getBoundingClientRect();
    const middle = rect.top + rect.height / 2;
    if (document.elementFromPoint(rect.left + rect.width / 2, middle) !== button) throw new Error('Blocked port');
    return [rect[side], middle];
  });
  return {ids: paths.map(path => path.dataset.edge), endpoints, ports};
}

test('Measure or load both report branches without submitting work', async context => {
  const config = process.env.PLAINA_AREA_CASE;
  assert.ok(config, 'Launch via tests/test_workflow_area.py with an installed WorkspaceServer');
  const {url, phase, cases} = JSON.parse(await readFile(config, 'utf8'));
  assert.ok(['measure', 'readback'].includes(phase));
  const measurements = [];
  assert.equal(cases.length, 2);
  const executable = process.env.PLAINA_BROWSER || (process.platform === 'win32'
    ? 'C:/Program Files/Google/Chrome/Application/chrome.exe' : '/usr/bin/chromium');
  await access(executable);
  const profile = await mkdtemp(join(dirname(config), 'chrome-'));
  const browser = spawn(executable, ['--headless=new', '--no-first-run', '--no-default-browser-check',
    '--disable-background-networking', '--remote-debugging-address=127.0.0.1', '--remote-debugging-port=0',
    '--user-data-dir=' + profile, 'about:blank'], {windowsHide: true, stdio: 'ignore'});
  const exited = once(browser, 'exit');
  const requests = [], errors = [];
  let cdp;
  try {
    const port = await until(async () => {
      try {
        const value = (await readFile(join(profile, 'DevToolsActivePort'), 'utf8')).split('\n')[0];
        return /^\d+$/.test(value) && value;
      } catch (error) { if (error.code !== 'ENOENT') throw error; }
    }, 'Chrome DevTools port');
    const pages = await (await fetch('http://127.0.0.1:' + port + '/json/list')).json();
    const socket = new WebSocket(pages.find(page => page.type === 'page').webSocketDebuggerUrl);
    await once(socket, 'open', {signal: AbortSignal.timeout(8000)});
    cdp = new CDP(socket, errors, requests);
    for (const domain of ['Runtime', 'Page', 'Network']) await cdp.call(domain + '.enable');
    await cdp.call('Emulation.setDeviceMetricsOverride', {width: 1600, height: 1000, deviceScaleFactor: 1, mobile: false});
    cdp.contextId = null;
    await cdp.call('Page.navigate', {url});
    await until(() => cdp.contextId && cdp.invoke(() => document.readyState === 'complete' && !!document.querySelector('.wb-workspace')), 'workspace');
    await cdp.invoke(loadReportLibrary);
    context.diagnostic((await cdp.call('Browser.getVersion')).product);
    for (const [index, scenario] of cases.entries()) {
      const position = [430, 410][index];
      const measured = await cdp.invoke(mountReport, scenario);
      assert.deepEqual(measured.cards, [['manifest', 20, 30, 180, 90], ['operation', 240, 30, 180, 90],
        ['result', position, 30, 180, 90]]);
      assert.deepEqual(measured.rect, [20, 30, 400, 90]);
      assert.deepEqual(measured.rect, scenario.payload.rect);
      const sizes = Object.fromEntries(measured.cards.map(([id, , , width, height]) => [id, [width, height]]));
      assert.deepEqual(sizes, scenario.payload.node_dimensions);
      const graph = await cdp.invoke(() => reportView.getState().pages[0].graph);
      assert.deepEqual(graph, scenario.payload.graph);
      if (phase === 'measure') {
        measurements.push({graph, rect: measured.rect, node_dimensions: sizes});
        assert.equal(await cdp.invoke(() => runCalls), 0);
        continue;
      }
      const load = await cdp.click('.wb-toolbar button:first-child', 'Load');
      await until(() => cdp.invoke(() => document.querySelector('.wb-status').textContent === 'Loaded workspace.'), 'Load');
      const observed = await cdp.invoke(() => observed);
      assert.deepEqual(observed, {request: scenario.area.expected, extracted: scenario.selection.expected});
      assert.deepEqual(observed.request.value.value.selected_node_ids, ['manifest', 'operation']);
      assert.deepEqual(observed.extracted.value.value.excluded_edge_ids, ['reply']);
      assert.deepEqual(await cdp.invoke(() => reportView.getState().pages[0].graph), observed.extracted.value.value.graph);
      assert.deepEqual(await cdp.invoke(() => [...document.querySelectorAll('article[data-node]')].map(card => card.dataset.node)),
        ['manifest', 'operation']);
      const hits = [];
      for (const [id, label] of [['manifest', 'Manifest'], ['operation', 'Operation']]) {
        hits.push(await cdp.click('article[data-node="' + id + '"] h3', label));
        assert.equal(await cdp.invoke(() => document.querySelector('article[aria-pressed="true"]').dataset.node), id);
      }
      const wire = await cdp.invoke(measureWire);
      assert.deepEqual(wire.ids, ['input']);
      for (const [axis, coordinate] of wire.endpoints.flat().entries()) {
        assert.ok(Math.abs(coordinate - wire.ports.flat()[axis]) < 0.1, JSON.stringify(wire));
      }
      assert.deepEqual(await cdp.invoke(() => originalGraph), scenario.payload.graph);
      assert.equal(await cdp.invoke(() => runCalls), 0);
      context.diagnostic(JSON.stringify({measured, load, hits, wire}));
      const image = await cdp.call('Page.captureScreenshot', {format: 'png'});
      await writeFile(join(dirname(config), 'area-' + position + '.png'), Buffer.from(image.data, 'base64'));
    }
    const traffic = requests.filter(request => new URL(request.url).pathname.startsWith('/api/'));
    assert.deepEqual(traffic.map(request => [request.method, request.url, JSON.parse(request.postData)]),
      phase === 'measure' ? [] : cases.flatMap(item => [item.area, item.selection].map(({read}) => ['POST', url + 'api/read', read])));
    for (const path of ['workbench.js', 'canvas.js', 'canvas.css']) {
      assert.ok(requests.some(request => request.url === url + path), path);
    }
    assert.deepEqual(errors, []);
    if (phase === 'measure') await writeFile(join(dirname(config), 'measurements.json'), JSON.stringify(measurements));
    context.diagnostic(JSON.stringify({traffic: traffic.map(request => request.url), errors}));
  } finally {
    try {
      if (cdp) await cdp.call('Browser.close');
      if (cdp) await until(() => browser.exitCode !== null || browser.signalCode !== null, 'Chrome exit');
    } finally {
      if (browser.exitCode === null && browser.signalCode === null) browser.kill();
      await exited;
    }
  }
});
