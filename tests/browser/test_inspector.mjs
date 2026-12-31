import assert from 'node:assert/strict';
import { after, before, beforeEach, test } from 'node:test';
import { createServer } from 'node:http';
import { spawn } from 'node:child_process';
import { createHash } from 'node:crypto';
import { access, mkdtemp, readFile, rm, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { once } from 'node:events';
import { fileURLToPath } from 'node:url';

// No driver package or installed application state: each run owns a temporary profile,
// loopback fixture server and headless browser. CDP drives real input and hit testing.
const root = new URL('../../', import.meta.url);
// An explicit installed directory is authoritative: never fall back to checkout assets.
const installedAssets = process.env.PLAINA_INSPECTOR_ASSETS;
const assets = installedAssets || fileURLToPath(new URL('src/plaina/web/', root));
const moduleURL = installedAssets ? '/inspector.js' : '/src/plaina/web/inspector.js';
const styleURL = installedAssets ? '/inspector.css' : '/src/plaina/web/inspector.css';
const delay = ms => new Promise(resolve => setTimeout(resolve, ms));
let server, browser, profile, cdp, origin;
let browserExited;
const browserErrors = [];
const networkRequests = [];

class CDP {
  constructor(socket) {
    this.socket = socket;
    this.sequence = 0;
    this.pending = new Map();
    socket.addEventListener('message', event => {
      const value = JSON.parse(event.data);
      if (value.method === 'Runtime.executionContextCreated' && value.params.context.auxData.isDefault) {
        this.pageContext = value.params.context.uniqueId;
      }
      if (value.method === 'Runtime.exceptionThrown') browserErrors.push(value.params.exceptionDetails.text);
      if (value.method === 'Network.requestWillBeSent') {
        const {method, url} = value.params.request;
        networkRequests.push({method, url: new URL(url), postData: value.params.request.postData});
      }
      if (!value.id) return;
      const request = this.pending.get(value.id);
      if (!request) return;
      this.pending.delete(value.id);
      clearTimeout(request.timer);
      if (value.error) request.reject(new Error(JSON.stringify(value.error)));
      else request.resolve(value.result);
    });
    socket.addEventListener('close', () => {
      for (const request of this.pending.values()) {
        clearTimeout(request.timer);
        request.reject(new Error('Browser connection closed.'));
      }
      this.pending.clear();
    });
  }

  call(method, params = {}) {
    const id = ++this.sequence;
    return new Promise((resolve, reject) => {
      const timer = setTimeout(() => {
        this.pending.delete(id);
        reject(new Error(`Browser command timed out: ${method}`));
      }, 8_000);
      this.pending.set(id, { resolve, reject, timer });
      this.socket.send(JSON.stringify({ id, method, params }));
    });
  }

  async inPage(browserFunction, ...args) {
    const response = await this.call('Runtime.callFunctionOn', {
      uniqueContextId: this.pageContext, functionDeclaration: browserFunction.toString(),
      arguments: args.map(value => ({value})), awaitPromise: true, returnByValue: true,
    });
    if (response.exceptionDetails) {
      throw new Error(response.exceptionDetails.exception?.description || response.exceptionDetails.text);
    }
    return response.result.value;
  }

  async evaluate(expression) {
    const response = await this.call('Runtime.evaluate', {
      expression, awaitPromise: true, returnByValue: true,
    });
    if (response.exceptionDetails) {
      throw new Error(response.exceptionDetails.exception?.description || response.exceptionDetails.text);
    }
    return response.result.value;
  }
}

async function until(check, message) {
  const deadline = Date.now() + 8_000;
  while (Date.now() < deadline) {
    const value = await check();
    if (value) return value;
    await delay(20);
  }
  throw new Error(message);
}

function hasExited(child) {
  // Node reports signal termination separately and leaves exitCode null.
  return child.exitCode !== null || child.signalCode !== null;
}

async function executable() {
  if (process.env.PLAINA_BROWSER) {
    await access(process.env.PLAINA_BROWSER);
    return process.env.PLAINA_BROWSER;
  }
  const candidates = process.platform === 'win32' ? [
    'C:/Program Files/Google/Chrome/Application/chrome.exe',
    'C:/Program Files (x86)/Microsoft/Edge/Application/msedge.exe',
  ] : process.platform === 'darwin' ? [
    '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome',
  ] : ['/usr/bin/chromium', '/usr/bin/chromium-browser', '/usr/bin/google-chrome'];
  for (const candidate of candidates) {
    try { await access(candidate); return candidate; } catch { /* Probe known executable locations. */ }
  }
  throw new Error('Headless browser prerequisite missing. Set PLAINA_BROWSER to a Chromium executable.');
}

before(async t => {
  const source = await readFile(join(assets, 'inspector.js'));
  const css = await readFile(join(assets, 'inspector.css'));
  server = createServer((request, response) => {
    if (request.url === moduleURL) {
      response.writeHead(200, { 'Content-Type': 'text/javascript' });
      response.end(source);
    } else if (request.url === styleURL) {
      response.writeHead(200, { 'Content-Type': 'text/css' });
      response.end(css);
    } else if (request.url === '/') {
      response.writeHead(200, { 'Content-Type': 'text/html' });
      response.end(`<!doctype html><meta charset="utf-8"><link rel="stylesheet" href="${installedAssets ? './inspector.css' : styleURL}"><title>Node inspector fixture</title><main></main>`);
    } else {
      response.writeHead(404).end();
    }
  });
  server.listen(0, '127.0.0.1');
  await once(server, 'listening');
  origin = `http://127.0.0.1:${server.address().port}`;
  profile = await mkdtemp(join(tmpdir(), 'plaina-inspector-browser-'));
  const browserPath = await executable();
  browser = spawn(browserPath, [
    '--headless=new', '--no-first-run', '--no-default-browser-check',
    '--disable-background-networking', '--remote-debugging-address=127.0.0.1',
    '--remote-debugging-port=0', `--user-data-dir=${profile}`, 'about:blank',
  ], { windowsHide: true, stdio: 'ignore' });
  browserExited = new Promise((resolve, reject) => {
    browser.once('exit', resolve);
    browser.once('error', reject);
  });
  // Observe spawn failures immediately rather than leaving an unhandled rejection.
  browserExited.catch(() => {});
  const port = await until(async () => {
    try {
      const value = (await readFile(join(profile, 'DevToolsActivePort'), 'utf8')).split('\n')[0];
      return /^\d+$/.test(value) ? value : false;
    } catch (error) {
      // Windows can deny reads while Chromium is publishing this file.
      if (!['ENOENT', 'EBUSY'].includes(error.code)) throw error;
      return false;
    }
  }, 'Browser did not publish its debugging port.');
  const pages = await (await fetch(`http://127.0.0.1:${port}/json/list`)).json();
  const socket = new WebSocket(pages.find(page => page.type === 'page').webSocketDebuggerUrl);
  await once(socket, 'open');
  cdp = new CDP(socket);
  await cdp.call('Page.enable');
  await cdp.call('Runtime.enable');
  await cdp.call('Network.enable');
  await cdp.call('Emulation.setDeviceMetricsOverride', { width: 1000, height: 1000, deviceScaleFactor: 1, mobile: false });
  const version = await cdp.call('Browser.getVersion');
  t.diagnostic(`Node ${process.version}; Chromium ${version.product}; executable ${browserPath}`);
  t.diagnostic(`Assets ${assets}; inspector.js SHA-256 ${createHash('sha256').update(source).digest('hex')}; inspector.css SHA-256 ${createHash('sha256').update(css).digest('hex')}`);
});

after(async () => {
  let shutdownError;
  try {
    if (cdp) {
      // Closing the browser may close the socket before its acknowledgement.
      await cdp.call('Browser.close').catch(error => {
        if (!/connection closed/i.test(error.message)) throw error;
      });
    } else if (browser && !hasExited(browser)) {
      browser.kill();
    }
    if (browser?.pid) {
      await until(() => hasExited(browser), 'Headless browser did not exit.');
      await browserExited;
    }
  } catch (error) {
    shutdownError = error;
  }
  try {
    try {
      // Even failed graceful shutdown must release this owned child before its
      // private profile is removed. Never target a process name or another PID.
      if (browser?.pid) {
        if (!hasExited(browser)) {
          browser.kill('SIGKILL');
          await until(() => hasExited(browser), 'Owned headless browser did not stop.');
        }
        await browserExited;
      }
    } finally {
      if (server) await new Promise(resolve => server.close(resolve));
    }
    if (profile) await rm(profile, { recursive: true, force: true, maxRetries: 10, retryDelay: 100 });
  } catch (error) {
    if (shutdownError) {
      throw new AggregateError([shutdownError, error], 'Browser shutdown and owned cleanup failed.');
    }
    throw error;
  }
  if (shutdownError) throw shutdownError;
  assert.deepEqual(browserErrors, [], 'No uncaught browser exceptions');
});

for (const termination of ['normal', 'signal']) {
  test(`shutdown recognizes a real child exiting by ${termination}`, async t => {
    const child = spawn(process.execPath, ['-e',
      "process.stdin.resume(); process.stdin.on('end', () => process.exit(0));"], {
      windowsHide: true, stdio: ['pipe', 'ignore', 'ignore'],
    });
    const exited = once(child, 'exit');
    try {
      await once(child, 'spawn');
      assert.equal(hasExited(child), false, 'A live child must not satisfy shutdown');
      if (termination === 'signal') {
        assert.equal(child.kill('SIGTERM'), true);
      } else {
        child.stdin.end();
      }
      await until(() => hasExited(child), 'Owned Node child did not exit.');
      await exited;
      assert.equal(child.exitCode, termination === 'normal' ? 0 : null);
      assert.equal(child.signalCode, termination === 'signal' ? 'SIGTERM' : null);
      assert.equal(child.exitCode !== null, termination === 'normal',
        'The old exitCode-only condition rejects a real signal exit');
      assert.equal(hasExited(child), true, 'Both observed exit forms satisfy shutdown');
      t.diagnostic(`Observed exit: exitCode=${child.exitCode}, signalCode=${child.signalCode}`);
    } finally {
      if (!hasExited(child)) {
        child.kill('SIGKILL');
        await until(() => hasExited(child), 'Owned Node child did not stop.');
      }
      await exited;
    }
  });
}

beforeEach(async () => {
  await cdp.call('Page.navigate', { url: `${origin}/` });
  await until(() => cdp.evaluate(`location.origin === ${JSON.stringify(origin)} && document.readyState === 'complete'`), 'Fixture failed to load.');
  await cdp.evaluate(`(async () => {
    const { mountInspector } = await import(${JSON.stringify(moduleURL)});
    window.mountInspector = mountInspector;
    window.host = {node: {id: 'text-1', label: 'Summarize notes',
      inputs: {text: 'Release notes', count: 2, enabled: true, optional: null,
        nested: {tags: ['release', false, 3]}}, x: 25, ports: [{id: 'text', direction: 'in'}]}};
    (function freeze(value) {
      if (value && typeof value === 'object') {
        Object.values(value).forEach(freeze);
        Object.freeze(value);
      }
    })(host);
    window.original = JSON.stringify(host);
    window.changes = [];
    window.runs = 0;
    window.view = mountInspector({container: document.querySelector('main'), state: host,
      onChange: node => { changes.push(node); if (window.echo) view.setState({node}); },
      onRun: () => runs++});
    window.label = document.querySelector('[name="label"]');
    window.inputs = document.querySelector('[name="inputs"]');
  })()`);
});

async function click(selector, caption = '') {
  const point = await cdp.inPage((selector, caption) => {
    const element = [...document.querySelectorAll(selector)]
      .find(item => !caption || item.textContent === caption);
    element.scrollIntoView({block: 'center'});
    const box = element.getBoundingClientRect();
    const point = {x: box.x + box.width / 2, y: box.y + box.height / 2};
    if (!box.width || !box.height || !element.contains(document.elementFromPoint(point.x, point.y))) {
      throw new Error('Control center is not reachable: ' + (caption || element.name));
    }
    return point;
  }, selector, caption);
  await cdp.call('Input.dispatchMouseEvent', {type: 'mousePressed', ...point, button: 'left', clickCount: 1});
  await cdp.call('Input.dispatchMouseEvent', {type: 'mouseReleased', ...point, button: 'left', clickCount: 1});
  return point;
}

async function key(key, modifiers = 0) {
  const codes = {Tab: 9, Enter: 13, a: 65};
  await cdp.call('Input.dispatchKeyEvent', {type: 'keyDown', key,
    code: key.length === 1 ? `Key${key.toUpperCase()}` : key,
    windowsVirtualKeyCode: codes[key], modifiers, ...(key === 'Enter' ? {text: '\r'} : {})});
  await cdp.call('Input.dispatchKeyEvent', {type: 'keyUp', key, modifiers});
}

async function edit(selector, text) {
  await click(selector);
  await key('a', process.platform === 'darwin' ? 4 : 2);
  await cdp.call('Input.insertText', {text});
}

const labelSelector = '[name="label"]';
const inputsSelector = '[name="inputs"]';
const resetSelector = 'button[type="button"]';
const acceptedInputsText = JSON.stringify({text: 'Release notes', count: 2, enabled: true,
  optional: null, nested: {tags: ['release', false, 3]}}, null, 2);

async function draftState() {
  return cdp.evaluate(`({label: label.value, inputs: inputs.value,
    invalid: inputs.getAttribute('aria-invalid'),
    error: document.querySelector('[role="alert"]').textContent,
    status: document.querySelector('[role="status"]').textContent, calls: changes.length, runs})`);
}

const duplicateError = 'Duplicate property names are not allowed in the same JSON object. Rename or remove repeated names, or use Reset draft.';

test('plain integers must survive both Number conversion and JSON serialization', async () => {
  await edit(labelSelector, 'Pending job');
  for (const raw of [
    '{"job":9007199254740993}',
    '{"batch":[' + '0,'.repeat(4096) + '{"ids":[1,-9007199254740993]}]}',
    '{"job":1000000000000000100}',
    '{"job":1000000000000000128}',
    '{"job":' + '9'.repeat(16000) + '}',
  ]) {
    await edit(inputsSelector, raw);
    await click('button[type="submit"]');
    assert.deepEqual(await draftState(), {label: 'Pending job', inputs: raw, invalid: 'true',
      error: 'Integer would change. Correct the number or use Reset draft.', status: '', calls: 0, runs: 0});
    assert.equal(await cdp.inPage(() => document.activeElement === window.inputs), true);
  }
  const corrected = String.raw`{
    "9007199254740993":"\"-9007199254740993\u0022", "job":"9007199254740993",
    "ids":[9007199254740992,-9007199254740994,100000000000000000000],
    "decimal":9007199254740993.5,"exp":9007199254740993e-16
  }`;
  await edit(inputsSelector, corrected);
  await key('Tab');
  await key('Enter');
  assert.deepEqual(await cdp.inPage(() => window.changes.map(node => node.inputs)), [{
    '9007199254740993': '"-9007199254740993"', job: '9007199254740993', ids: [9007199254740992, -9007199254740994, 1e20],
    decimal: 9007199254740994, exp: 0.9007199254740993,
  }]);
});

test('caller Numbers have no draft spelling until Inputs is edited', async () => {
  await cdp.inPage(() => window.view.setState({node: {...window.host.node, inputs: {job: 1000000000000000128}}}));
  const displayed = await cdp.inPage(() => window.inputs.value);
  assert.equal(displayed, '{\n  "job": 1000000000000000100\n}');
  await edit(labelSelector, 'Label only');
  await click('button[type="submit"]');
  assert.deepEqual(await cdp.inPage(() => window.changes.map(node => BigInt(node.inputs.job).toString())),
    ['1000000000000000128']);
  await edit(inputsSelector, displayed);
  await click('button[type="submit"]');
  assert.match((await draftState()).error, /Integer would change/);
  await click(resetSelector);
  assert.deepEqual(await draftState(), {label: 'Summarize notes', inputs: displayed,
    invalid: 'false', error: '', status: '', calls: 1, runs: 0});
});

const workspaceURL = process.env.PLAINA_INTEGER_WORKSPACE_URL;
if (workspaceURL) test('job integer roundtrip in Properties', async t => {
  const nodeRef = process.env.PLAINA_INTEGER_NODE;
  const targetId = nodeRef ? JSON.parse(nodeRef).object : 'notes-text';
  const storageKey = 'plaina.workspace.v1';
  const label = '.wb-inspector textarea[name="label"]';
  const inputs = '.wb-inspector textarea[name="inputs"]';
  function readWorkspace(labelSelector, inputsSelector) {
    const feedback = document.querySelectorAll('.wb-workspace .wb-status[role="status"]');
    if (feedback.length !== 1) {
      throw new Error('Expected one workspace status, found ' + feedback.length);
    }
    const workspace = {status: feedback[0].textContent,
      selected: document.querySelector('select[aria-label="Inspect node"]').value};
    if (!inputsSelector) return workspace;
    const inputs = document.querySelector(inputsSelector);
    const error = document.querySelector('.wb-inspector .plaina-inspector-error');
    const box = error.getBoundingClientRect();
    return {...workspace, label: document.querySelector(labelSelector).value, inputs: inputs.value,
      invalid: inputs.getAttribute('aria-invalid'), focused: document.activeElement === inputs,
      error: error.textContent, errorHeight: box.height,
      errorVisible: error.checkVisibility({opacityProperty: true, visibilityProperty: true}) &&
        error.contains(document.elementFromPoint(box.x + box.width / 2, box.y + box.height / 2))};
  }
  const state = () => cdp.inPage(readWorkspace, label, inputs);
  const hits = {};
  async function press(caption, selector = '.wb-toolbar button, .wb-inspector button') {
    hits[caption] = await click(selector, caption);
  }
  async function openWorkspace() {
    const previous = cdp.pageContext;
    await cdp.call('Page.navigate', {url: workspaceURL});
    await until(() => cdp.pageContext !== previous && cdp.inPage(url =>
      location.href === url && document.readyState === 'complete' && !!document.querySelector('.wb-workspace'),
    workspaceURL), 'Workspace did not open');
    const shell = await cdp.inPage(() => {
      if (document.querySelector('.wb-canvas-first .wb-chrome .wb-new-tab')) return 'canvas';
      if (document.querySelector('.wb-workspace:not(.wb-canvas-first) > .wb-toolbar:not([hidden])') &&
          document.querySelector('.wb-editor select[aria-label="Inspect node"]')) return 'local';
      return 'unknown';
    });
    assert.equal(shell, nodeRef ? 'canvas' : 'local', 'Unexpected installed workspace shell');
  }
  async function workspaceAction(caption) {
    if (nodeRef) await press('Workspace', '.wb-chrome button');
    const start = networkRequests.length;
    await press(caption);
    await until(() => cdp.inPage(caption => [...document.querySelectorAll('.wb-toolbar button')]
      .some(button => button.textContent === caption && !button.disabled), caption),
      caption + ' did not settle');
    if (nodeRef) {
      const path = caption === 'Save' ? '/api/view' : '/api/snapshot';
      assert.ok(networkRequests.slice(start).some(({url}) => url.pathname === path), caption + ' did not reach the host');
      await press('Workspace', '.wb-chrome button');
    }
  }
  async function loadWorkspace() {
    await workspaceAction('Load');
    return cdp.inPage(readWorkspace);
  }
  async function loadProperties(prior) {
    if (nodeRef) {
      await press('Properties', '.wb-node-properties');
      await press('Advanced inputs', '.wb-inspector summary');
    }
    assert.ok(await cdp.inPage(selector => document.querySelector(selector).checkVisibility(), inputs));
    const opened = await state();
    assert.equal(opened.selected, targetId);
    assert.equal(opened.status, prior.selected === targetId
      ? 'Loaded workspace.' : 'Local changes. Use Save to persist or Run to submit.');
    return opened;
  }
  async function saved() {
    if (!nodeRef) return cdp.inPage(key => localStorage.getItem(key), storageKey);
    const response = await fetch(new URL('/api/inspect', workspaceURL), {
      method: 'POST', headers: {'Content-Type': 'application/json'}, body: nodeRef,
    });
    assert.equal(response.status, 200);
    return response.text();
  }
  async function saveAndReload(name) {
    const start = networkRequests.length;
    await workspaceAction('Save');
    assert.equal((await state()).status, 'Saved workspace.');
    const commands = networkRequests.slice(start).filter(({url}) => url.pathname === '/api/command');
    const edits = commands.map(request => JSON.parse(request.postData));
    assert.deepEqual(edits.map(command => command.op), nodeRef && name === 'accepted' ? ['graph.edit'] : []);
    if (edits.length) {
      const [change] = edits[0].args.edits;
      assert.equal(edits[0].args.edits.length, 1);
      assert.equal(change.kind, 'settings');
      assert.equal(change.child, 'release');
      assert.deepEqual(change.settings.job, {kind: 'json', value: 9007199254740991});
    }
    const raw = await saved();
    await writeFile(name + '.json', raw);
    await openWorkspace();
    let loaded = await loadWorkspace();
    assert.equal(loaded.status, 'Loaded workspace.');
    assert.equal(loaded.selected, targetId);
    loaded = await loadProperties(loaded);
    assert.equal(loaded.invalid, 'false');
    assert.equal(await saved(), raw);
    return loaded;
  }
  async function reject(job) {
    const persisted = await saved();
    const requestCount = networkRequests.length;
    const draft = '{"job":' + job + '}';
    const before = await state();
    const pending = before.label === 'Pending job' ? 'Discard me' : 'Pending job';
    await edit(label, pending);
    await edit(inputs, draft);
    await press('Apply changes');
    const rejected = await state();
    assert.match(rejected.error, /Integer would change/);
    assert.ok(rejected.errorHeight > 0);
    assert.ok(rejected.errorVisible);
    assert.equal(rejected.status, before.status);
    assert.equal(rejected.invalid, 'true');
    assert.equal(rejected.focused, true);
    assert.equal(rejected.label, pending);
    assert.equal(rejected.inputs, draft);
    assert.equal(networkRequests.length, requestCount);
    assert.equal(await saved(), persisted);
    t.diagnostic(JSON.stringify(rejected));
  }

  await cdp.call('Emulation.setDeviceMetricsOverride', {width: 1440, height: 1080, deviceScaleFactor: 1, mobile: false});
  const start = networkRequests.length;
  await openWorkspace();
  if (!nodeRef) await cdp.inPage(key => {
    const node = {id: 'notes-text', label: 'Release notes', x: 60, y: 70, ports: [],
      inputs: {text: 'Describe the next release.'}};
    localStorage.setItem(key, JSON.stringify({version: 1, definitions: [], executions: [],
      tabs: {tabs: [{id: 'notes', title: 'Jobs'}], activeId: 'notes'},
      pages: [{id: 'notes', selectedId: node.id, graph: {nodes: [node], edges: []}}]}));
  }, storageKey);
  let original = await loadWorkspace();
  assert.equal(original.status, 'Loaded workspace.');
  assert.equal(original.selected, nodeRef ? '' : targetId);
  original = await loadProperties(original);
  assert.equal(original.invalid, 'false');
  assert.equal(original.label, 'Release notes');
  assert.equal(original.inputs, '{\n  "text": "Describe the next release."\n}');
  const initial = await saved();
  await reject('9007199254740993');
  await writeFile('refused.png', Buffer.from((await cdp.call('Page.captureScreenshot')).data, 'base64'));
  const unchanged = await saveAndReload('unchanged');
  assert.equal(await saved(), initial);
  assert.equal(unchanged.label, original.label);
  assert.equal(unchanged.inputs, original.inputs);

  await reject('9007199254740993');
  const beforeCorrection = networkRequests.length;
  await edit(inputs, '{"job":9007199254740991}');
  await press('Apply changes');
  assert.match((await state()).status, /^Local changes/);
  assert.equal(await cdp.inPage(() => document.querySelector('.plaina-canvas-node-title').textContent), 'Pending job');
  assert.equal(await saved(), initial);
  const applied = await state();
  assert.match(applied.status, /^Local changes\b/);
  assert.equal(applied.invalid, 'false');
  assert.equal(applied.error, '');
  assert.equal(networkRequests.length, beforeCorrection, 'Apply must remain local until Save');
  const accepted = await saveAndReload('accepted');
  assert.equal(accepted.label, 'Pending job');
  assert.equal(accepted.inputs, '{\n  "job": 9007199254740991\n}');
  await writeFile('loaded.png', Buffer.from((await cdp.call('Page.captureScreenshot')).data, 'base64'));
  const final = await saved();
  await reject('-9007199254740993');
  const beforeReset = networkRequests.length;
  await press('Reset draft');
  assert.deepEqual(await state(), accepted);
  assert.equal(networkRequests.length, beforeReset, 'Reset must not submit work');
  assert.equal(await saved(), final);
  const traffic = networkRequests.slice(start);
  assert.ok(traffic.every(({url}) => url.origin === new URL(workspaceURL).origin));
  const requests = [];
  const commands = [];
  for (const request of traffic) {
    const {method, url} = request;
    if (nodeRef && url.pathname.startsWith('/api/')) {
      assert.ok(['GET /api/describe', 'GET /api/workspace', 'GET /api/snapshot',
        'POST /api/inspect', 'POST /api/view', 'POST /api/command'].includes(method + ' ' + url.pathname));
      if (url.pathname === '/api/command') commands.push(JSON.parse(request.postData).op);
    } else {
      requests.push(request);
    }
  }
  assert.deepEqual(commands, nodeRef ? ['graph.edit'] : []);
  assert.equal(requests.filter(({url}) => url.pathname === '/api/command').length, 0);
  assert.ok(requests.some(({url}) => url.pathname === '/inspector.js'));
  assert.ok(requests.every(({method, url}) => method === 'GET' && url.origin === new URL(workspaceURL).origin
    && !url.pathname.startsWith('/api/')));
  t.diagnostic(JSON.stringify({hits, applied: applied.status, accepted, requests: traffic.length, commands}));
});

// Authored independently of the formatter and of the host object below. In
// particular, JSON.stringify is not an oracle for either zero sign.
const zeroInputsText = String.raw`{
  "2": -0,
  "10": 0,
  "value": -0,
  "nested": [
    0,
    -0
  ],
  "literal": "-0",
  "other": null,
  "enabled": false,
  "__proto__": {
    "value": -0
  },
  "quote\"\\-0": "say \"-0\" \\ 零",
  "finite": [
    5e-324,
    -5e-324,
    1.7976931348623157e+308
  ]
}`;
const negativeZero = {type: 'number', negative: true, positive: false, reciprocal: 'negative'};
const positiveZero = {type: 'number', negative: false, positive: true, reciprocal: 'positive'};
const zeroNodeObservation = {
  id: 'zero-1', label: 'Accepted zero',
  inputs: {keys: ['2', '10', 'value', 'nested', 'literal', 'other', 'enabled', '__proto__', 'quote"\\-0', 'finite'],
    value: negativeZero, nested: [positiveZero, negativeZero], numericKeys: [negativeZero, positiveZero],
    literal: '-0', other: null, enabled: false, ownProto: true, plainPrototype: true,
    protoValue: negativeZero, quoted: 'say "-0" \\ 零', finite: [true, true, true]},
  x: negativeZero, ports: [{id: 'zero', direction: 'in', offset: negativeZero}],
  revision: 3, custom: {note: 'untouched', enabled: false, optional: null},
};

async function mountZeroInspector(callback = 'changes.push(node);') {
  await cdp.evaluate(String.raw`view.destroy();
    window.effects = {timers: 0, fetches: 0, saves: 0, runs: 0};
    for (const name of ['setTimeout', 'setInterval', 'requestAnimationFrame']) {
      const original = window[name];
      window[name] = function(...args) { effects.timers++; return original.apply(this, args); };
    }
    const originalFetch = window.fetch;
    window.fetch = function(...args) { effects.fetches++; return originalFetch.apply(this, args); };
    const originalSave = Storage.prototype.setItem;
    Storage.prototype.setItem = function(...args) { effects.saves++; return originalSave.apply(this, args); };
    window.zeroHost = {node: {id: 'zero-1', label: 'Accepted zero',
      inputs: {'10': 0, '2': -0, value: -0, nested: [0, -0], literal: '-0', other: null, enabled: false,
        ['__proto__']: {value: -0}, ['quote"\\-0']: 'say "-0" \\ 零',
        finite: [Number.MIN_VALUE, -Number.MIN_VALUE, Number.MAX_VALUE]},
      x: -0, ports: [{id: 'zero', direction: 'in', offset: -0}], revision: 3,
      custom: {note: 'untouched', enabled: false, optional: null}}};
    window.observeNumber = n => ({type: typeof n, negative: Object.is(n, -0), positive: Object.is(n, 0),
      reciprocal: 1 / n === -Infinity ? 'negative' : 1 / n === Infinity ? 'positive' : 'finite'});
    // CDP returns flags, types and reciprocal signs, never a serialized raw -0.
    window.observeZeroNode = node => ({...node, inputs: {
      keys: Object.keys(node.inputs), value: observeNumber(node.inputs.value),
      nested: node.inputs.nested.map(observeNumber),
      numericKeys: [observeNumber(node.inputs['2']), observeNumber(node.inputs['10'])],
      literal: node.inputs.literal, other: node.inputs.other, enabled: node.inputs.enabled,
      ownProto: Object.hasOwn(node.inputs, '__proto__'),
      plainPrototype: Object.getPrototypeOf(node.inputs) === Object.prototype,
      protoValue: observeNumber(node.inputs.__proto__.value), quoted: node.inputs['quote"\\-0'],
      finite: [node.inputs.finite[0] === Number.MIN_VALUE, node.inputs.finite[1] === -Number.MIN_VALUE,
        node.inputs.finite[2] === Number.MAX_VALUE]},
      x: observeNumber(node.x), ports: node.ports.map(p => ({...p, offset: observeNumber(p.offset)})),
      custom: {...node.custom}});
    window.changes = [];
    window.view = mountInspector({container: document.querySelector('main'), state: zeroHost,
      onChange: node => { ${callback} }, onRun: () => effects.runs++, onSave: () => effects.saves++});
    window.label = document.querySelector('main [name="label"]');
    window.inputs = document.querySelector('main [name="inputs"]');`);
}

async function assertZeroNode(expression, overrides = {}) {
  assert.deepEqual(await cdp.evaluate(`observeZeroNode(${expression})`), {...zeroNodeObservation, ...overrides});
}

async function assertNoZeroEffects() {
  assert.deepEqual(await cdp.evaluate('effects'), {timers: 0, fetches: 0, saves: 0, runs: 0});
}

// Literal drafts and expected values are independent of the inspector formatter.
const consumedLabel = 'Unsent café 雪\n<nested> & literal';
const consumedInputs = '{ "message" : "Olá 雪 <tag>", "nested" : [{"n":-0.0},0,null,false], "literal":"-0" }\n';
const consumedProposal = {
  id: 'zero-1', label: consumedLabel,
  inputs: {message: 'Olá 雪 <tag>', nested: [{n: negativeZero}, positiveZero, null, false], literal: '-0'},
  x: 91, ports: [{id: 'latest', direction: 'out', offset: negativeZero}], revision: 19,
  custom: {note: 'latest metadata', enabled: true, optional: null},
};

async function consumeInspectorSubmits() {
  await cdp.evaluate(`window.inspectorRoot = document.querySelector('main .plaina-inspector');
    window.inspectorForm = inspectorRoot.querySelector('form');
    window.capturedSubmits = []; window.observedSubmits = [];
    window.consumeSubmit = event => {
      if (event.target !== inspectorForm) return;
      const before = event.defaultPrevented;
      event.preventDefault();
      capturedSubmits.push({before, after: event.defaultPrevented});
    };
    document.querySelector('main').addEventListener('submit', consumeSubmit, true);
    document.querySelector('main').addEventListener('submit', event => {
      if (event.target === inspectorForm) observedSubmits.push({trusted: event.isTrusted,
        cancelable: event.cancelable, cancelled: event.defaultPrevented,
        apply: event.submitter === inspectorForm.querySelector('button[type="submit"]')});
    });
    window.submitMutations = [];
    window.submitMutationObserver = new MutationObserver(records => submitMutations.push(...records));
    submitMutationObserver.observe(inspectorRoot,
      {subtree: true, childList: true, characterData: true, attributes: true});`);
}

async function activateApply(activation) {
  if (activation === 'pointer') {
    await click('main button[type="submit"]');
  } else {
    await key('Tab');
    assert.equal(await cdp.evaluate('document.activeElement === inspectorForm.querySelector("button[type=submit]")'), true);
    await key('Enter');
  }
}

async function assertConsumedApply(before, count = 1) {
  assert.deepEqual(await draftState(), before, 'Consumed Apply preserves both exact drafts and all reporting state.');
  assert.deepEqual(await cdp.evaluate(`({mutations: submitMutations.length,
    sameEditors: label === inspectorRoot.querySelector('[name="label"]')
      && inputs === inspectorRoot.querySelector('[name="inputs"]'),
    focus: document.activeElement === inspectorForm.querySelector('button[type="submit"]'),
    captured: capturedSubmits, observed: observedSubmits})`), {
    mutations: 0, sameEditors: true, focus: true,
    captured: Array.from({length: count}, () => ({before: false, after: true})),
    observed: Array.from({length: count}, () => ({trusted: true, cancelable: true, cancelled: true, apply: true})),
  }, 'One native cancelled submit is observed per activation, independently of callbacks.');
}

for (const [activation, outcome] of [
  ['pointer', 'echo'], ['keyboard', 'override'], ['pointer', 'destroy'], ['keyboard', 'destroy'],
]) {
  test(`host-consumed ${activation} Apply stays inert before an eligible ${outcome} callback`, async () => {
    const requests = [...networkRequests];
    await mountZeroInspector(`changes.push(structuredClone(node));
      window.proposalDetached = node !== latest.node && node.inputs !== latest.node.inputs
        && node.ports !== latest.node.ports && node.ports[0] !== latest.node.ports[0]
        && node.custom !== latest.node.custom;
      if (${JSON.stringify(outcome)} === 'echo') view.setState({node});
      if (${JSON.stringify(outcome)} === 'override') {
        view.setState({node: {...latest.node, label: 'Host override', inputs: {accepted: [-0, true]}}});
        throw Error('private failure after authoritative override');
      }
      node.inputs.nested[0].n = 42; node.ports[0].id = 'mutated'; node.custom.note = 'mutated';
      if (${JSON.stringify(outcome)} === 'destroy') {
        view.destroy(); window.destroyedHTML = inspectorRoot.outerHTML;
        if (${JSON.stringify(activation)} === 'keyboard') throw Error('private teardown failure');
      }`);
    await cdp.evaluate(`window.freeze = value => {
      if (value && typeof value === 'object') { Object.values(value).forEach(freeze); Object.freeze(value); }
      return value;
    }; freeze(zeroHost);`);
    await edit(labelSelector, consumedLabel);
    await edit(inputsSelector, consumedInputs);
    await cdp.evaluate(`window.latest = freeze({node: {...zeroHost.node, x: 91, revision: 19,
      ports: [{id: 'latest', direction: 'out', offset: -0}],
      custom: {note: 'latest metadata', enabled: true, optional: null}}});
      view.setState(latest);
      inputs.setSelectionRange(8, 17);
      window.observeProposal = node => ({...node, inputs: {...node.inputs,
        nested: node.inputs.nested.map((value, index) => index === 0 ? {...value, n: observeNumber(value.n)}
          : index === 1 ? observeNumber(value) : value)},
        ports: node.ports.map(port => ({...port, offset: observeNumber(port.offset)}))});`);
    const before = await draftState();
    assert.deepEqual(before, {label: consumedLabel, inputs: consumedInputs,
      invalid: 'false', error: '', status: '', calls: 0, runs: 0});
    await consumeInspectorSubmits();
    await activateApply(activation);
    await assertConsumedApply(before);
    assert.deepEqual(await cdp.evaluate('[inputs.selectionStart, inputs.selectionEnd]'), [8, 17]);
    await assertZeroNode('zeroHost.node');
    assert.deepEqual(await cdp.evaluate('({...observeZeroNode(latest.node), x: latest.node.x})'),
    {...zeroNodeObservation, x: 91, revision: 19,
      ports: [{id: 'latest', direction: 'out', offset: negativeZero}],
      custom: {note: 'latest metadata', enabled: true, optional: null}});

    await cdp.evaluate(`document.querySelector('main').removeEventListener('submit', consumeSubmit, true);
      submitMutationObserver.disconnect();`);
    // Cancellation removal never retries: a separate deliberate activation is required.
    assert.equal(await cdp.evaluate('changes.length'), 0);
    await click(inputsSelector);
    await activateApply(activation);
    assert.equal(await cdp.evaluate('changes.length'), 1);
    assert.deepEqual(await cdp.evaluate('observeProposal(changes[0])'), consumedProposal);
    assert.equal(await cdp.evaluate(`proposalDetached && Object.isFrozen(latest.node.inputs)
      && latest.node.ports[0].id === 'latest' && latest.node.custom.note === 'latest metadata'`), true);
    assert.deepEqual(await cdp.evaluate('observedSubmits'),
      Array.from({length: 2}, () => ({trusted: true, cancelable: true, cancelled: true, apply: true})));

    if (outcome === 'echo') {
      assert.deepEqual(await draftState(), {...before, calls: 1, status: 'Changes proposed.'});
      await click(resetSelector);
      await click('main button[type="submit"]');
      assert.deepEqual(await cdp.evaluate('observeProposal(changes[1])'), consumedProposal,
        'Argument mutation cannot change the synchronously accepted snapshot.');
    } else if (outcome === 'override') {
      assert.deepEqual(await draftState(), {label: 'Host override', inputs: '{\n  "accepted": [\n    -0,\n    true\n  ]\n}',
        invalid: 'false', error: '', status: '', calls: 1, runs: 0});
    } else {
      assert.equal(await cdp.evaluate('!inspectorRoot.isConnected && inspectorRoot.outerHTML === destroyedHTML'), true);
      await cdp.evaluate(`view.setState(zeroHost); view.destroy();
        document.querySelector('main').append(inspectorRoot);
        inspectorForm.addEventListener('submit', event => event.preventDefault());
        submitMutations.length = 0;
        submitMutationObserver.observe(inspectorRoot,
          {subtree: true, childList: true, characterData: true, attributes: true});`);
      await edit(labelSelector, 'Reinserted unsent draft');
      await edit(inputsSelector, '{"ambiguous":1,"ambiguous":2}');
      await activateApply(activation);
      await click(resetSelector);
      assert.deepEqual(await draftState(), {label: 'Reinserted unsent draft', inputs: '{"ambiguous":1,"ambiguous":2}',
        invalid: 'false', error: '', status: '', calls: 1, runs: 0});
      assert.equal(await cdp.evaluate('submitMutations.length'), 0);
      assert.equal(await cdp.evaluate('observedSubmits.length'), 3);
    }
    await assertZeroNode('zeroHost.node');
    assert.deepEqual(await cdp.evaluate('({...observeZeroNode(latest.node), x: latest.node.x})'),
    {...zeroNodeObservation, x: 91, revision: 19,
      ports: [{id: 'latest', direction: 'out', offset: negativeZero}],
      custom: {note: 'latest metadata', enabled: true, optional: null}});
    await assertNoZeroEffects();
    assert.deepEqual(networkRequests, requests, 'Consumed and deliberate Apply perform no network work.');
  });
}

for (const activation of ['pointer', 'keyboard']) {
  test(`host-consumed ${activation} Apply preserves callback failure and invalid state until host recovery`, async () => {
    await mountZeroInspector(`changes.push(structuredClone(node));
      if (window.refuse) throw Error('private ordinary callback failure');`);
    await cdp.evaluate('window.refuse = true');
    await edit(labelSelector, consumedLabel);
    await edit(inputsSelector, consumedInputs);
    await click('button[type="submit"]');
    const failed = await draftState();
    assert.deepEqual(failed, {label: consumedLabel, inputs: consumedInputs, invalid: 'false', error: '',
      status: 'Could not apply changes. Your draft is retained; try again.', calls: 1, runs: 0});
    await consumeInspectorSubmits();
    await click(inputsSelector);
    await activateApply(activation);
    await assertConsumedApply(failed);

    await edit(inputsSelector, '{ "nested": [');
    const invalid = await draftState();
    assert.deepEqual(invalid, {label: consumedLabel, inputs: '{ "nested": [', invalid: 'true',
      error: 'Invalid JSON. Use double-quoted keys and values, without trailing commas.', status: '', calls: 1, runs: 0});
    await cdp.evaluate('submitMutations.length = 0');
    await activateApply(activation);
    await assertConsumedApply(invalid, 2);
    await cdp.evaluate(`document.querySelector('main').removeEventListener('submit', consumeSubmit, true);
      window.refuse = false;`);
    await click(inputsSelector);
    await activateApply(activation);
    assert.equal(await cdp.evaluate('changes.length === 1 && document.activeElement === inputs'), true,
      'An unconsumed invalid Apply validates without publishing.');
    if (activation === 'pointer') {
      await edit(inputsSelector, consumedInputs);
    } else {
      await click(resetSelector);
      assert.deepEqual(await draftState(), {label: 'Accepted zero', inputs: zeroInputsText,
        invalid: 'false', error: '', status: '', calls: 1, runs: 0});
      await click(inputsSelector);
    }
    assert.equal(await cdp.evaluate('changes.length'), 1, 'Correction and Reset never retry.');
    await activateApply(activation);
    assert.equal(await cdp.evaluate('changes.length'), 2);
    if (activation === 'keyboard') await assertZeroNode('changes[1]');
    else assert.equal(await cdp.evaluate(`changes[1].label === ${JSON.stringify(consumedLabel)}
      && Object.is(changes[1].inputs.nested[0].n, -0)`), true);
    await assertZeroNode('zeroHost.node');
    await assertNoZeroEffects();
  });
}

test('an ancestor consumes only its own inspector while another mount applies normally', async () => {
  await mountZeroInspector();
  await cdp.evaluate(`window.otherContainer = document.createElement('aside'); document.body.append(otherContainer);
    window.otherCalls = [];
    window.other = mountInspector({container: otherContainer, state: zeroHost, onChange: node => otherCalls.push(node)});`);
  await edit('aside [name="label"]', 'Other café 雪');
  await edit(labelSelector, consumedLabel);
  await edit(inputsSelector, consumedInputs);
  const before = await draftState();
  await consumeInspectorSubmits();
  await click('main button[type="submit"]');
  await assertConsumedApply(before);
  await click('aside button[type="submit"]');
  assert.equal(await cdp.evaluate('otherCalls.length === 1 && changes.length === 0'), true);
  await assertZeroNode('otherCalls[0]', {label: 'Other café 雪'});
  assert.deepEqual(await draftState(), before);
  assert.equal(await cdp.evaluate('capturedSubmits.length === 1 && observedSubmits.length === 1'), true);
  await assertNoZeroEffects();
});

test('zero signs survive mount and a pointer label-only Apply with literal JSON escaping', async () => {
  await mountZeroInspector();
  assert.equal(await cdp.evaluate('inputs.value'), zeroInputsText);
  assert.deepEqual(await cdp.evaluate(`({value: observeNumber(JSON.parse(inputs.value).value),
    nested: JSON.parse(inputs.value).nested.map(observeNumber), calls: changes.length})`),
  {value: negativeZero, nested: [positiveZero, negativeZero], calls: 0});
  await edit(labelSelector, 'Label only 零');
  await click('button[type="submit"]');
  assert.equal(await cdp.evaluate('changes.length'), 1);
  await assertZeroNode('changes[0]', {label: 'Label only 零'});
  await assertZeroNode('zeroHost.node');
  await assertNoZeroEffects();
});

test('Reset restores latest negative-zero inputs after invalid drafts before one keyboard Apply', async () => {
  await mountZeroInspector();
  for (const [index, raw] of ['{"value":0,"value":-0}', '{"value":'].entries()) {
    await edit(labelSelector, 'Abandoned label');
    await edit(inputsSelector, raw);
    await click('button[type="submit"]');
    await key('Tab');
    await key('Enter');
    assert.equal(await cdp.evaluate('changes.length'), index);
    await cdp.evaluate(`window.latestZero = {node: {...zeroHost.node, label: 'Latest accepted',
      inputs: {...zeroHost.node.inputs}, revision: 4, custom: {note: 'latest', enabled: false, optional: null}}};
      view.setState(latestZero);`);
    assert.equal(await cdp.evaluate('inputs.value'), raw, 'Same-sign metadata updates retain invalid text.');
    if (index === 0) {
      await click(resetSelector);
    } else {
      // Failed Apply focuses Inputs; Tab reaches Apply, then Reset.
      await key('Tab');
      await key('Tab');
      assert.equal(await cdp.evaluate('document.activeElement.textContent'), 'Reset draft');
      await key('Enter');
    }
    assert.deepEqual(await draftState(), {label: 'Latest accepted', inputs: zeroInputsText,
      invalid: 'false', error: '', status: '', calls: index, runs: 0});
    assert.equal(await cdp.evaluate('Object.is(JSON.parse(inputs.value).value, -0)'), true);
    await click(inputsSelector);
    await key('Tab');
    assert.equal(await cdp.evaluate('document.activeElement.textContent'), 'Apply changes');
    await key('Enter');
    assert.equal(await cdp.evaluate('changes.length'), index + 1);
    const latestMetadata = {label: 'Latest accepted', revision: 4,
      custom: {note: 'latest', enabled: false, optional: null}};
    await assertZeroNode(`changes[${index}]`, latestMetadata);
    await assertZeroNode('latestZero.node', latestMetadata);
  }
  await assertZeroNode('zeroHost.node');
  await assertNoZeroEffects();
});

test('same-ID sign-only updates replace drafts in both directions and clear proposal status', async () => {
  await mountZeroInspector();
  await cdp.evaluate(`view.setState({node: {...zeroHost.node, inputs: {value: 0}}})`);
  for (const [index, token] of ['-0', '0'].entries()) {
    await edit(labelSelector, 'Unsent label');
    await edit(inputsSelector, '{ "draft" : false }');
    await click('button[type="submit"]');
    assert.equal(await cdp.evaluate(`document.querySelector('[role="status"]').textContent`), 'Changes proposed.');
    await cdp.evaluate(`view.setState({node: {...zeroHost.node, inputs: {value: ${token}}}})`);
    assert.equal(await cdp.evaluate('inputs.value'), `{\n  "value": ${token}\n}`);
    assert.deepEqual(await cdp.evaluate(`({label: label.value, calls: changes.length,
      sign: observeNumber(JSON.parse(inputs.value).value), status: document.querySelector('[role="status"]').textContent})`),
    {label: 'Unsent label', calls: index + 1, sign: token === '-0' ? negativeZero : positiveZero, status: ''});
    // A changed accepted sign must also replace a valid opposite-sign draft.
    await edit(inputsSelector, `{ "value" : ${token} }`);
  }
  await cdp.evaluate(`view.setState({node: {...zeroHost.node, inputs: {value: -0}}})`);
  assert.equal(await cdp.evaluate('inputs.value'), '{\n  "value": -0\n}');
  await cdp.evaluate(`view.setState({node: {...zeroHost.node, inputs: {value: 0}}})`);
  assert.equal(await cdp.evaluate('inputs.value'), '{\n  "value": 0\n}');
  assert.equal(await cdp.evaluate('changes.length'), 2);
  await assertNoZeroEffects();
});

test('same-sign updates and key reordering retain native draft focus, selection and exact spelling', async () => {
  await mountZeroInspector();
  await edit(labelSelector, 'Unsent label');
  const raw = '{ "value" : -0.0, "nested" : [0, -0], "flag" : false, "nil" : null }\n';
  await edit(inputsSelector, raw);
  await cdp.evaluate(`inputs.setSelectionRange(13, 17);
    window.originalInputsControl = inputs;
    view.setState({node: {...zeroHost.node, inputs: Object.fromEntries(Object.entries(zeroHost.node.inputs).reverse())}});
    view.setState({node: {...zeroHost.node, revision: 8}});`);
  assert.deepEqual(await cdp.evaluate(`({raw: inputs.value, focus: document.activeElement === inputs,
    same: inputs === originalInputsControl, start: inputs.selectionStart, end: inputs.selectionEnd,
    label: label.value, calls: changes.length})`),
  {raw, focus: true, same: true, start: 13, end: 17, label: 'Unsent label', calls: 0});
  // A matching host echo is an accepted change, but must preserve the raw -0.0.
  await cdp.evaluate(`view.setState({node: {...zeroHost.node, inputs: JSON.parse(inputs.value)}})`);
  assert.deepEqual(await cdp.evaluate(`({raw: inputs.value, focus: document.activeElement === inputs,
    start: inputs.selectionStart, end: inputs.selectionEnd, sign: observeNumber(JSON.parse(inputs.value).value)})`),
  {raw, focus: true, start: 13, end: 17, sign: negativeZero});
  for (const [inputsSource, expected] of [
    ['{value: -0, nested: [-0, 0], flag: false, nil: null}', '{\n  "value": -0,\n  "nested": [\n    -0,\n    0\n  ],\n  "flag": false,\n  "nil": null\n}'],
    ['{value: -0, nested: [-0, 0], flag: null, nil: false}', '{\n  "value": -0,\n  "nested": [\n    -0,\n    0\n  ],\n  "flag": null,\n  "nil": false\n}'],
  ]) {
    await cdp.evaluate(`view.setState({node: {...zeroHost.node, inputs: ${inputsSource}}})`);
    assert.equal(await cdp.evaluate('inputs.value'), expected, 'Arrays stay ordered and null differs from false.');
  }
  await assertNoZeroEffects();
});

for (const token of ['-0', '-0.0']) {
  test(`synchronous echo retains the raw ${token} spelling and selection`, async () => {
    await mountZeroInspector('changes.push(node); view.setState({node});');
    // Ensure the echo actually changes accepted inputs rather than taking an unchanged shortcut.
    await cdp.evaluate(`view.setState({node: {...zeroHost.node, inputs: {...zeroHost.node.inputs, value: 0}}})`);
    const raw = zeroInputsText.replace('"value": -0,', `"value": ${token},`) + '\n';
    await edit(inputsSelector, raw);
    await cdp.evaluate('inputs.setSelectionRange(36, 43)');
    await key('Tab');
    await key('Enter');
    assert.deepEqual(await cdp.evaluate(`({raw: inputs.value, start: inputs.selectionStart,
      end: inputs.selectionEnd, calls: changes.length})`), {raw, start: 36, end: 43, calls: 1});
    await assertZeroNode('changes[0]');
    await click(inputsSelector);
    await cdp.evaluate('inputs.setSelectionRange(36, 43); view.setState({node: changes[0]})');
    assert.equal(await cdp.evaluate('document.activeElement === inputs && inputs.selectionStart === 36 && inputs.selectionEnd === 43'), true);
    await click(resetSelector);
    assert.equal(await cdp.evaluate('inputs.value'), zeroInputsText);
    assert.equal(await cdp.evaluate('changes.length'), 1);
    await assertZeroNode('zeroHost.node');
    await assertNoZeroEffects();
  });
}

for (const throws of [false, true]) {
  test(`authoritative negative-zero override survives ${throws ? 'a subsequent throw' : 'callback return'} and Reset`, async () => {
    await mountZeroInspector(`changes.push(node);
      view.setState({node: {...zeroHost.node, label: 'Host override', revision: 9}});
      ${throws ? "throw Error('private override failure');" : ''}`);
    await cdp.evaluate(`view.setState({node: {...zeroHost.node, inputs: {...zeroHost.node.inputs, value: 0}}})`);
    await edit(labelSelector, 'Unaccepted label');
    await edit(inputsSelector, zeroInputsText.replace('"value": -0,', '"value": 0,'));
    await click('button[type="submit"]');
    assert.deepEqual(await cdp.evaluate(`({calls: changes.length, value: observeNumber(changes[0].inputs.value),
      label: label.value, status: document.querySelector('[role="status"]').textContent})`),
    {calls: 1, value: positiveZero, label: 'Host override', status: throws ? '' : 'Changes proposed.'});
    await assertZeroNode('changes[0]', {label: 'Unaccepted label',
      inputs: {...zeroNodeObservation.inputs, value: positiveZero}});
    assert.equal(await cdp.evaluate('inputs.value'), zeroInputsText, 'The accepted sign-only override governs rendering.');
    await edit(inputsSelector, '{"value":');
    await click(resetSelector);
    assert.equal(await cdp.evaluate('inputs.value'), zeroInputsText);
    assert.equal(await cdp.evaluate('label.value'), 'Host override');
    assert.equal(await cdp.evaluate('changes.length'), 1);
    await click('button[type="submit"]');
    assert.equal(await cdp.evaluate('changes.length'), 2);
    await assertZeroNode('changes[1]', {label: 'Host override', revision: 9});
    await assertZeroNode('zeroHost.node');
    await assertNoZeroEffects();
  });
}

test('invalid authority and mutated callback arguments cannot alter accepted zero signs or metadata', async () => {
  await mountZeroInspector(`window.beforeMutation = observeZeroNode(node);
    changes.push(node);
    node.inputs.value = 0; node.inputs.nested[1] = 0; node.inputs.__proto__.value = 0;
    node.x = 0; node.ports[0].offset = 0; node.custom.note = 'mutated'; node.label = 'Mutated';
    try { view.setState({node: {...node, inputs: {value: Infinity}}}); }
    catch (error) { window.invalidRejected = error instanceof TypeError; }
    throw Error('private refusal');`);
  await edit(labelSelector, 'Retained zero');
  await click('button[type="submit"]');
  assert.deepEqual(await cdp.evaluate('beforeMutation'), {...zeroNodeObservation, label: 'Retained zero'});
  assert.equal(await cdp.evaluate('invalidRejected'), true);
  assert.deepEqual(await cdp.evaluate(`({calls: changes.length, label: label.value, raw: inputs.value,
    status: document.querySelector('[role="status"]').textContent,
    callbackSigns: [Object.is(changes[0].inputs.value, 0), Object.is(changes[0].inputs.nested[1], 0),
      Object.is(changes[0].x, 0), Object.is(changes[0].ports[0].offset, 0)]})`),
  {calls: 1, label: 'Retained zero', raw: zeroInputsText,
    status: 'Could not apply changes. Your draft is retained; try again.', callbackSigns: [true, true, true, true]});
  await assertZeroNode('zeroHost.node');
  await cdp.evaluate(`window.invalidUpdates = [[], {value: undefined}, {value: NaN}].map(inputs => {
    try { view.setState({node: {...zeroHost.node, inputs}}); return false; } catch { return true; }
  });`);
  assert.deepEqual(await cdp.evaluate('invalidUpdates'), [true, true, true]);
  await click(resetSelector);
  assert.deepEqual(await draftState(), {label: 'Accepted zero', inputs: zeroInputsText,
    invalid: 'false', error: '', status: '', calls: 1, runs: 0});
  // Mutating caller-owned objects after mount must not mutate the accepted snapshot either.
  await cdp.evaluate(`zeroHost.node.inputs.value = 0; zeroHost.node.inputs.nested[1] = 0;
    zeroHost.node.x = 0; zeroHost.node.ports[0].offset = 0; zeroHost.node.custom.note = 'caller mutation';`);
  await assertZeroNode('zeroHost.node', {inputs: {...zeroNodeObservation.inputs,
    value: positiveZero, nested: [positiveZero, positiveZero]}, x: positiveZero,
    ports: [{id: 'zero', direction: 'in', offset: positiveZero}],
    custom: {note: 'caller mutation', enabled: false, optional: null}});
  await click(resetSelector);
  await click('button[type="submit"]');
  assert.deepEqual(await cdp.evaluate('beforeMutation'), zeroNodeObservation);
  assert.equal(await cdp.evaluate('changes.length'), 2);
  assert.equal(await cdp.evaluate('inputs.value'), zeroInputsText);
  await assertNoZeroEffects();
});

test('selection changes, two zero-valued mounts and retained destroyed controls stay independent', async () => {
  await mountZeroInspector();
  await cdp.evaluate(`window.otherContainer = document.createElement('aside'); document.body.append(otherContainer);
    window.otherCalls = [];
    window.other = mountInspector({container: otherContainer, state: zeroHost, onChange: n => otherCalls.push(n)});
    view.setState({node: {...zeroHost.node, id: 'zero-2', label: 'Changed selection'}});`);
  assert.equal(await cdp.evaluate('inputs.value'), zeroInputsText);
  await edit('aside [name="label"]', 'Other label only');
  await edit(labelSelector, 'Discarded label');
  await edit(inputsSelector, '{"bad":');
  await click(resetSelector);
  assert.equal(await cdp.evaluate('label.value'), 'Changed selection');
  assert.equal(await cdp.evaluate('changes.length + otherCalls.length'), 0);
  await cdp.evaluate(`window.retainedForm = document.querySelector('main form');
    view.destroy(); view.destroy(); view.setState(zeroHost);
    document.querySelector('main').append(retainedForm);
    retainedForm.addEventListener('submit', event => event.preventDefault());`);
  await edit(labelSelector, 'Detached zero');
  await edit(inputsSelector, '{ "value" : -0.0 }');
  await key('Tab');
  await key('Enter');
  await click(resetSelector);
  assert.equal(await cdp.evaluate('changes.length'), 0);
  assert.equal(await cdp.evaluate('inputs.value'), '{ "value" : -0.0 }');
  await click('aside button[type="submit"]');
  assert.equal(await cdp.evaluate('otherCalls.length'), 1);
  await assertZeroNode('otherCalls[0]', {label: 'Other label only'});
  await assertZeroNode('zeroHost.node');
  await assertNoZeroEffects();
});

test('escape-heavy unfinished strings retain native editing without blocking validation', async t => {
  const requests = [...networkRequests];
  // Capture and bubble observers bracket the real component input listener, excluding
  // CDP transport, text insertion and layout time from the synchronous validation cost.
  await cdp.evaluate(`window.validationTimes = []; window.inputStarted = 0;
    document.addEventListener('input', event => {
      if (event.target === inputs) inputStarted = performance.now();
    }, true);
    document.addEventListener('input', event => {
      if (event.target === inputs) validationTimes.push(performance.now() - inputStarted);
    });`);
  await edit(labelSelector, 'Unfinished draft');
  const invalidError = 'Invalid JSON. Use double-quoted keys and values, without trailing commas.';
  for (const pairs of [16_000, 32_000, 32_000]) {
    const raw = '{"text":"' + String.raw`\"`.repeat(pairs);
    await edit(inputsSelector, raw);
    assert.deepEqual(await draftState(), {label: 'Unfinished draft', inputs: raw,
      invalid: 'true', error: invalidError, status: '', calls: 0, runs: 0});
    await cdp.evaluate('view.setState(JSON.parse(original))');
    assert.equal(await cdp.evaluate('inputs.value'), raw);
  }
  const durations = await cdp.evaluate('validationTimes');
  t.diagnostic(`Chromium synchronous input validation (ms): ${durations.join(', ')}`);
  assert.equal(durations.length, 3, 'Each CDP insertion must drive the native input listener.');
  // A broad stall guard, not a latency SLA: the rejected regex candidate takes
  // approximately two seconds per 64,009-character unfinished draft.
  assert.ok(durations.every(ms => ms < 1_000), `Input validation blocked: ${durations.join(', ')} ms`);
  await key('Tab');
  await key('Enter');
  assert.equal(await cdp.evaluate('document.activeElement === inputs && changes.length === 0'), true);
  // Complete the same escape-heavy string using native input at the retained cursor.
  await cdp.call('Input.insertText', {text: '"}'});
  assert.equal(await cdp.evaluate(`inputs.getAttribute('aria-invalid')`), 'false');
  await click('button[type="submit"]');
  assert.deepEqual(await cdp.evaluate('changes'), [{id: 'text-1', label: 'Unfinished draft',
    inputs: {text: '"'.repeat(32_000)}, x: 25, ports: [{id: 'text', direction: 'in'}]}]);
  await click(resetSelector);
  assert.deepEqual(await draftState(), {label: 'Summarize notes', inputs: acceptedInputsText,
    invalid: 'false', error: '', status: '', calls: 1, runs: 0});
  assert.equal(await cdp.evaluate('JSON.stringify(host) === original && Object.isFrozen(host.node.inputs)'), true);
  assert.deepEqual(networkRequests, requests, 'Unfinished-string recovery performs no network operation.');
});

const unicodeError = 'Text must contain valid Unicode characters. Correct unpaired surrogates or use Reset draft.';

test('lone surrogate JSON values and nested keys retain exact drafts on pointer and keyboard Apply', async () => {
  const documents = [
    String.raw`{ "text": "PRIVATE_VALUE\ud800" }`,
    String.raw`{"rows":[0,[{"text":"\udfffPRIVATE_VALUE"}]]}`,
    String.raw`{"outer":{"PRIVATE_KEY\ud800":false}}`,
    String.raw`{"rows":[{"ok":true},[{"\udfffPRIVATE_KEY":null}]]}`,
    String.raw`{"text":"\ud800x\udc00"}`,
    String.raw`{"text":"\udc00\ud800"}`,
  ];
  const requests = [...networkRequests];
  for (const raw of documents) {
    await edit(labelSelector, ' Unsent label ');
    await edit(inputsSelector, raw);
    const expected = {label: ' Unsent label ', inputs: raw, invalid: 'true',
      error: unicodeError, status: '', calls: 0, runs: 0};
    assert.deepEqual(await draftState(), expected);
    await click('button[type="submit"]');
    assert.deepEqual(await draftState(), expected);
    assert.equal(await cdp.evaluate('document.activeElement === inputs'), true);
    await key('Tab');
    assert.equal(await cdp.evaluate('document.activeElement.textContent'), 'Apply changes');
    await key('Enter');
    assert.deepEqual(await draftState(), expected);
    assert.equal(await cdp.evaluate('document.activeElement === inputs'), true);
    await cdp.evaluate(`inputs.setSelectionRange(3, 8);
      view.setState({node: {...host.node, revision: 8}});`);
    assert.deepEqual(await draftState(), expected);
    assert.deepEqual(await cdp.evaluate(`({same: inputs === document.querySelector('[name="inputs"]'),
      focus: document.activeElement === inputs, start: inputs.selectionStart, end: inputs.selectionEnd,
      alert: document.getElementById(inputs.getAttribute('aria-describedby')).getAttribute('role'),
      visible: !!document.querySelector('[role="alert"]').getBoundingClientRect().height})`),
    {same: true, focus: true, start: 3, end: 8, alert: 'alert', visible: true});
    await click(resetSelector);
    assert.deepEqual(await draftState(), {label: 'Summarize notes', inputs: acceptedInputsText,
      invalid: 'false', error: '', status: '', calls: 0, runs: 0});
  }
  assert.deepEqual(networkRequests, requests, 'Refusal and Reset issue no network operation.');
});

test('actual lone surrogate label drafts are recoverable without uncaught event errors', async () => {
  for (const units of [[0xd800], [0xdfff], [0xd800, 0x61], [0xdc00, 0xd800]]) {
    await edit(inputsSelector, '{ "pending": -0 }');
    // CDP text insertion may sanitize malformed text. Inject the actual JS string
    // and input event, then use real browser pointer and Tab/Enter activation.
    await cdp.evaluate(`label.value = 'PRIVATE_LABEL' + String.fromCharCode(...${JSON.stringify(units)});
      label.dispatchEvent(new Event('input', {bubbles: true}));`);
    const pending = await draftState();
    assert.equal(pending.error, unicodeError);
    assert.equal(pending.invalid, 'false', 'The valid JSON editor is not marked invalid.');
    assert.deepEqual(await cdp.evaluate(`Array.from({length: label.value.length - 13},
      (_, i) => label.value.charCodeAt(i + 13))`), units);
    assert.equal(await cdp.evaluate(`label.getAttribute('aria-invalid') === 'true'
      && document.getElementById(label.getAttribute('aria-describedby')).getAttribute('role') === 'alert'`), true);
    await click('button[type="submit"]');
    assert.deepEqual(await draftState(), pending);
    assert.equal(await cdp.evaluate('document.activeElement === label'), true);
    await key('Tab'); // Inputs, then Apply.
    await key('Tab');
    assert.equal(await cdp.evaluate('document.activeElement.textContent'), 'Apply changes');
    await key('Enter');
    assert.deepEqual(await draftState(), pending);
    assert.equal(await cdp.evaluate('document.activeElement === label'), true);
    await cdp.evaluate('view.setState({...host, node: {...host.node, revision: 12}})');
    assert.deepEqual(await draftState(), pending);
    await click(resetSelector);
    assert.deepEqual(await draftState(), {label: 'Summarize notes', inputs: acceptedInputsText,
      invalid: 'false', error: '', status: '', calls: 0, runs: 0});
    assert.equal(await cdp.evaluate(`label.getAttribute('aria-invalid')`), 'false');
  }
});

for (const activation of ['pointer', 'keyboard']) {
  test(`Unicode correction emits one detached proposal through ${activation} Apply`, async () => {
    const requests = [...networkRequests];
    await cdp.evaluate(`view.setState({node: {...host.node, x: -0, revision: 9,
      custom: {text: 'Metadata \\ud83d\\ude80', nested: [0, -0]}}});
      label.value = 'PRIVATE_LABEL' + String.fromCharCode(0xd800);
      label.dispatchEvent(new Event('input', {bubbles: true}));`);
    await edit(inputsSelector, String.raw`{"rows":[{"PRIVATE_KEY\udfff":"PRIVATE_VALUE\ud800"}]}`);
    await click('button[type="submit"]');
    assert.equal(await cdp.evaluate('changes.length'), 0);
    // Correct only the key first: the remaining malformed value must still refuse.
    await edit(inputsSelector, String.raw`{"rows":[{"\ud83d\ude80":"PRIVATE_VALUE\ud800"}]}`);
    await click('button[type="submit"]');
    assert.equal(await cdp.evaluate('changes.length'), 0);
    const corrected = String.raw`{ "rows": [{"\ud83d\ude80":"\ud83d\ude80"}], "zeros": [-0,0], "literal": " e\u0301 " }`;
    await edit(inputsSelector, corrected);
    await click('button[type="submit"]');
    assert.equal(await cdp.evaluate('changes.length'), 0, 'The malformed label still prevents publication.');
    assert.equal(await cdp.evaluate('document.activeElement === label'), true);
    await edit(labelSelector, '  Corrected \ud83d\ude80 e\u0301  ');
    assert.deepEqual(await draftState(), {label: '  Corrected \ud83d\ude80 e\u0301  ', inputs: corrected,
      invalid: 'false', error: '', status: '', calls: 0, runs: 0});
    assert.equal(await cdp.evaluate(`label.getAttribute('aria-invalid')`), 'false');
    if (activation === 'pointer') await click('button[type="submit"]');
    else {
      await key('Tab');
      await key('Tab');
      assert.equal(await cdp.evaluate('document.activeElement.textContent'), 'Apply changes');
      await key('Enter');
    }
    assert.equal(await cdp.evaluate('changes.length'), 1);
    assert.deepEqual(await cdp.evaluate('changes[0]'), {id: 'text-1',
      label: '  Corrected \ud83d\ude80 e\u0301  ', inputs: {rows: [{'\ud83d\ude80': '\ud83d\ude80'}],
        zeros: [0, 0], literal: ' e\u0301 '}, x: 0, revision: 9,
      ports: [{id: 'text', direction: 'in'}], custom: {text: 'Metadata \ud83d\ude80', nested: [0, 0]}});
    assert.deepEqual(await cdp.evaluate(`({negative: Object.is(changes[0].inputs.zeros[0], -0),
      positive: Object.is(changes[0].inputs.zeros[1], 0), x: Object.is(changes[0].x, -0),
      metadata: Object.is(changes[0].custom.nested[1], -0),
      keyUnits: [0,1].map(i => Object.keys(changes[0].inputs.rows[0])[0].charCodeAt(i)),
      valueUnits: [0,1].map(i => changes[0].inputs.rows[0]['\\ud83d\\ude80'].charCodeAt(i)),
      untouched: JSON.stringify(host) === original, runs})`),
    {negative: true, positive: true, x: true, metadata: true,
      keyUnits: [0xd83d, 0xde80], valueUnits: [0xd83d, 0xde80], untouched: true, runs: 0});
    await cdp.evaluate(`changes[0].ports[0].id = 'mutated';
      changes[0].custom.nested[1] = 4;
      label.value = String.fromCharCode(0xdfff);
      label.dispatchEvent(new Event('input', {bubbles: true}));`);
    await click(resetSelector);
    assert.deepEqual(await draftState(), {label: 'Summarize notes', inputs: acceptedInputsText,
      invalid: 'false', error: '', status: '', calls: 1, runs: 0});
    // Reset uses accepted state, not the mutated proposal; metadata remains detached.
    await cdp.evaluate('window.echo = true');
    await click('button[type="submit"]');
    assert.equal(await cdp.evaluate(`changes.length === 2 && changes[1].ports[0].id === 'text'
      && changes[1].revision === 9 && Object.is(changes[1].custom.nested[1], -0)`), true);
    await cdp.evaluate(`view.setState({node: {...host.node, label: 'Latest \\ud83d\\ude80',
      inputs: {astral: '\\ud83d\\ude80', zero: -0}}});
      label.value = String.fromCharCode(0xd800);
      label.dispatchEvent(new Event('input', {bubbles: true}));`);
    await edit(inputsSelector, String.raw`{"bad":"\udc00"}`);
    await click(resetSelector);
    assert.deepEqual(await draftState(), {label: 'Latest \ud83d\ude80',
      inputs: '{\n  "astral": "\ud83d\ude80",\n  "zero": -0\n}',
      invalid: 'false', error: '', status: '', calls: 2, runs: 0});
    assert.deepEqual(networkRequests, requests);
  });
}

test('malformed Unicode host state rejects mount and setState atomically at every data boundary', async () => {
  await edit(labelSelector, 'Pending label');
  await edit(inputsSelector, String.raw`{ "pending": "\ud800" }`);
  await cdp.evaluate(`inputs.setSelectionRange(3, 8); window.pendingRoot = document.querySelector('main').innerHTML;
    window.pendingMutations = [];
    window.pendingObserver = new MutationObserver(records => pendingMutations.push(...records));
    pendingObserver.observe(document.querySelector('main'), {subtree: true, childList: true,
      characterData: true, attributes: true});`);
  const pending = await draftState();
  assert.deepEqual(await cdp.evaluate(`(() => {
    const high = String.fromCharCode(0xd800), low = String.fromCharCode(0xdc00);
    const invalid = [
      {node: {...host.node, id: high}}, {node: {...host.node, label: low}},
      {node: {...host.node, inputs: {nested: [[high]]}}},
      {node: {...host.node, inputs: {nested: [{[low]: true}]}}},
      {node: {...host.node, ports: [{id: high}]}},
      {node: {...host.node, custom: {[high]: 'value'}}},
      {node: host.node, extra: {nested: [low]}},
      {node: host.node, [low]: false},
    ];
    return invalid.map(state => {
      const rejected = [];
      try { mountInspector({container: document.querySelector('main'), state,
        onChange: node => changes.push(node)}); rejected.push(false); }
      catch (error) { rejected.push(error instanceof TypeError); }
      try { view.setState(state); rejected.push(false); }
      catch (error) { rejected.push(error instanceof TypeError); }
      return rejected;
    });
  })()`), Array.from({length: 8}, () => [true, true]));
  assert.deepEqual(await draftState(), pending);
  assert.deepEqual(await cdp.evaluate(`({dom: document.querySelector('main').innerHTML === pendingRoot,
    mutations: pendingMutations.length, focus: document.activeElement === inputs,
    same: inputs === document.querySelector('[name="inputs"]'),
    start: inputs.selectionStart, end: inputs.selectionEnd})`),
  {dom: true, mutations: 0, focus: true, same: true, start: 3, end: 8});
  await edit(inputsSelector, String.raw`{"fixed":"\ud83d\ude80"}`);
  await key('Tab');
  await key('Enter');
  assert.deepEqual(await cdp.evaluate('changes'), [{
    id: 'text-1', label: 'Pending label', inputs: {fixed: '\ud83d\ude80'}, x: 25,
    ports: [{id: 'text', direction: 'in'}]}]);
  await click(resetSelector);
  assert.deepEqual(await draftState(), {label: 'Summarize notes', inputs: acceptedInputsText,
    invalid: 'false', error: '', status: '', calls: 1, runs: 0});
});

for (const activation of ['pointer', 'keyboard']) {
  test(`consumed ${activation} Apply preserves Unicode errors and permits independent mount recovery`, async () => {
    await cdp.evaluate(`window.otherContainer = document.createElement('aside'); document.body.append(otherContainer);
      window.otherCalls = [];
      window.other = mountInspector({container: otherContainer, state: host, onChange: node => otherCalls.push(node)});
      label.value = String.fromCharCode(0xd800);
      label.dispatchEvent(new Event('input', {bubbles: true}));`);
    await edit(inputsSelector, String.raw`{ "pending": "\udfff" }`);
    await consumeInspectorSubmits();
    const pending = await draftState();
    await activateApply(activation);
    await assertConsumedApply(pending);
    await edit('aside [name="label"]', 'Independent \ud83d\ude80');
    await click('aside button[type="submit"]');
    assert.equal(await cdp.evaluate('otherCalls.length'), 1);
    assert.deepEqual(await draftState(), pending);
    await cdp.evaluate(`document.querySelector('main').removeEventListener('submit', consumeSubmit, true)`);
    await click('main button[type="submit"]');
    assert.deepEqual(await draftState(), pending);
    assert.equal(await cdp.evaluate('document.activeElement === inputs'), true);
    await edit(inputsSelector, String.raw`{"fixed":"\ud83d\ude80"}`);
    await edit(labelSelector, 'Recovered \ud83d\ude80');
    await click('main button[type="submit"]');
    assert.equal(await cdp.evaluate('changes.length === 1 && otherCalls.length === 1 && runs === 0'), true);
    await click('main button[type="button"]');
    assert.deepEqual(await draftState(), {label: 'Summarize notes', inputs: acceptedInputsText,
      invalid: 'false', error: '', status: '', calls: 1, runs: 0});
    assert.equal(await cdp.evaluate('otherContainer.querySelector("[name=label]").value'), 'Independent \ud83d\ude80');
  });
}

test('reentrant Unicode rejection preserves callback retry while valid authoritative Unicode wins', async () => {
  await cdp.evaluate(`view.destroy(); window.refuse = true; window.rejected = false;
    view = mountInspector({container: document.querySelector('main'), state: host, onChange: node => {
      changes.push(node);
      if (refuse) {
        try { view.setState({node: {...node, custom: {[String.fromCharCode(0xdc00)]: true}}}); }
        catch (error) { rejected = error instanceof TypeError; }
      } else {
        view.setState({node: {...node, label: 'Accepted \\ud83d\\ude80', inputs: {zero: -0}, revision: 14}});
      }
      throw Error('PRIVATE_CALLBACK_PAYLOAD');
    }});
    window.label = document.querySelector('[name="label"]');
    window.inputs = document.querySelector('[name="inputs"]');`);
  await edit(labelSelector, 'Corrected \ud83d\ude80');
  const raw = String.raw`{ "pair": "\ud83d\ude80" }`;
  await edit(inputsSelector, raw);
  await click('button[type="submit"]');
  assert.equal(await cdp.evaluate('rejected'), true);
  assert.deepEqual(await draftState(), {label: 'Corrected \ud83d\ude80', inputs: raw,
    invalid: 'false', error: '', status: 'Could not apply changes. Your draft is retained; try again.',
    calls: 1, runs: 0});
  await cdp.evaluate(`label.value = String.fromCharCode(0xd800);
    label.dispatchEvent(new Event('input', {bubbles: true}));`);
  await click('button[type="submit"]');
  assert.equal(await cdp.evaluate('changes.length'), 1);
  assert.equal((await draftState()).error, unicodeError);
  await edit(labelSelector, 'Retried \ud83d\ude80');
  await cdp.evaluate('window.refuse = false');
  await click('button[type="submit"]');
  assert.deepEqual(await draftState(), {label: 'Accepted \ud83d\ude80', inputs: '{\n  "zero": -0\n}',
    invalid: 'false', error: '', status: '', calls: 2, runs: 0});
  await click(resetSelector);
  assert.deepEqual(await draftState(), {label: 'Accepted \ud83d\ude80', inputs: '{\n  "zero": -0\n}',
    invalid: 'false', error: '', status: '', calls: 2, runs: 0});
});

test('duplicate decoded names retain exact drafts and refuse pointer and keyboard Apply without effects', async () => {
  // Literal source documents are essential: constructing objects first would erase duplicates.
  const documents = [
    '{\n  "x": 1,\n  "x": 2\n}',
    '{"outer":{"x":1,"x":2}}',
    '{"rows":[{"ok":0},[{"x":1,"x":2}]]}',
    String.raw`{"x":1,"\u0078":2}`,
    '{"equal":false,"equal":false}',
    String.raw`{"__proto__":{"safe":true},"\u005f_proto__":{"safe":true}}`,
    String.raw`{"a\"\\},[":1,"a\u0022\\},[":2}`,
    '{"<private-member>":"private-payload","<private-member>":null}',
  ];
  const requests = [...networkRequests];
  for (const [index, raw] of documents.entries()) {
    await edit(labelSelector, 'Unsent label');
    await edit(inputsSelector, raw);
    const expected = {label: 'Unsent label', inputs: raw, invalid: 'true',
      error: duplicateError, status: '', calls: 0, runs: 0};
    assert.deepEqual(await draftState(), expected);
    await click('button[type="submit"]');
    assert.deepEqual(await draftState(), expected);
    assert.equal(await cdp.evaluate('document.activeElement === inputs'), true);
    await key('Tab');
    assert.equal(await cdp.evaluate('document.activeElement.textContent'), 'Apply changes');
    await key('Enter');
    assert.deepEqual(await draftState(), expected);
    assert.equal(await cdp.evaluate('document.activeElement === inputs'), true);
    await cdp.evaluate(`inputs.setSelectionRange(2, 5);
      view.setState(JSON.parse(original));
      view.setState({node: {...host.node, x: 91}});`);
    assert.deepEqual(await draftState(), expected);
    assert.deepEqual(await cdp.evaluate(`({focus: document.activeElement === inputs,
      start: inputs.selectionStart, end: inputs.selectionEnd,
      untouched: JSON.stringify(host) === original,
      frozen: Object.isFrozen(host.node.inputs.nested.tags),
      visible: !!document.getElementById(inputs.getAttribute('aria-describedby')).getBoundingClientRect().height})`),
    {focus: true, start: 2, end: 5, untouched: true, frozen: true, visible: true});
    if (index % 2 === 0) {
      await click(resetSelector);
    } else {
      await key('Tab');
      await key('Tab');
      assert.equal(await cdp.evaluate('document.activeElement.textContent'), 'Reset draft');
      await key('Enter');
    }
    assert.deepEqual(await draftState(), {label: 'Summarize notes', inputs: acceptedInputsText,
      invalid: 'false', error: '', status: '', calls: 0, runs: 0});
    assert.deepEqual(networkRequests, requests, 'Refusal and Reset cannot fetch, save or execute work.');
  }
});

test('real input correction proposes sibling objects and escaped syntax exactly once with latest metadata', async () => {
  const requests = [...networkRequests];
  await edit(labelSelector, 'Corrected label');
  await edit(inputsSelector, '{"x":1,"x":2}');
  await click('button[type="submit"]');
  await cdp.evaluate(`window.latest = {node: {...host.node, x: 92,
    ports: [{id: 'latest', direction: 'in'}], revision: 7}};
    window.latestOriginal = JSON.stringify(latest);
    view.setState(latest);`);
  const corrected = String.raw`{
  "left": {"x": 1}, "right": {"\u0078": 2},
  "rows": [{"x": 3}, {"x": 4}],
  "syntax": "{\"x\":1,\"x\":2},[",
  "quote": "\" , \"x\": 1, \"x\": 2",
  "slash": "\\",
  "__proto__": {"safe": true},
  "constructor": "literal", "toString": 8,
  "empty": {}, "array": [null, true, -1.5e2]
}`;
  await edit(inputsSelector, corrected);
  assert.deepEqual(await draftState(), {label: 'Corrected label', inputs: corrected,
    invalid: 'false', error: '', status: '', calls: 0, runs: 0});
  assert.deepEqual(networkRequests, requests);
  await key('Tab');
  assert.equal(await cdp.evaluate('document.activeElement.textContent'), 'Apply changes');
  await key('Enter');
  assert.deepEqual(await cdp.evaluate('changes'), [{id: 'text-1', label: 'Corrected label',
    inputs: {left: {x: 1}, right: {x: 2}, rows: [{x: 3}, {x: 4}],
      syntax: '{"x":1,"x":2},[', quote: '" , "x": 1, "x": 2', slash: '\\',
      ['__proto__']: {safe: true}, constructor: 'literal', toString: 8,
      empty: {}, array: [null, true, -150]},
    x: 92, ports: [{id: 'latest', direction: 'in'}], revision: 7}]);
  assert.deepEqual(await cdp.evaluate(`({untouched: JSON.stringify(host) === original,
    latestUntouched: JSON.stringify(latest) === latestOriginal,
    own: Object.hasOwn(changes[0].inputs, '__proto__'),
    prototype: Object.getPrototypeOf(changes[0].inputs) === Object.prototype,
    polluted: Object.hasOwn(Object.prototype, 'safe'), runs})`),
  {untouched: true, latestUntouched: true, own: true, prototype: true, polluted: false, runs: 0});
  await edit(inputsSelector, '{"abandoned":1,"abandoned":2}');
  await cdp.evaluate('view.setState(latest)');
  await click(resetSelector);
  assert.deepEqual(await draftState(), {label: 'Summarize notes', inputs: acceptedInputsText,
    invalid: 'false', error: '', status: '', calls: 1, runs: 0});
  assert.deepEqual(networkRequests, requests, 'Correction and Reset perform no network operation.');
});

test('ambiguous drafts remain unsent after a throwing callback and can be corrected again', async () => {
  const requests = [...networkRequests];
  await cdp.evaluate(`view.destroy(); window.attempts = 0; window.refuse = true;
    view = mountInspector({container: document.querySelector('main'), state: host,
      onChange: node => { attempts++; if (refuse) throw Error('private host detail'); changes.push(node); }});
    window.label = document.querySelector('[name="label"]');
    window.inputs = document.querySelector('[name="inputs"]');`);
  await edit(labelSelector, 'Retry label');
  await edit(inputsSelector, '{"attempt":1}');
  await click('button[type="submit"]');
  assert.deepEqual(await draftState(), {label: 'Retry label', inputs: '{"attempt":1}',
    invalid: 'false', error: '',
    status: 'Could not apply changes. Your draft is retained; try again.', calls: 0, runs: 0});
  const raw = '{ "attempt": 1, "attempt": 2 }';
  await edit(inputsSelector, raw);
  await cdp.evaluate('window.refuse = false; view.setState({...host, node: {...host.node, x: 93}})');
  await click('button[type="submit"]');
  await key('Tab');
  await key('Enter');
  assert.deepEqual(await draftState(), {label: 'Retry label', inputs: raw,
    invalid: 'true', error: duplicateError, status: '', calls: 0, runs: 0});
  assert.equal(await cdp.evaluate('attempts'), 1, 'Ambiguity never reaches even a previously failing callback.');
  await edit(inputsSelector, '{ "attempt": 1, "corrected": 2 }');
  await click('button[type="submit"]');
  assert.deepEqual(await cdp.evaluate('({attempts, changes})'), {attempts: 2, changes: [{
    id: 'text-1', label: 'Retry label', inputs: {attempt: 1, corrected: 2},
    x: 93, ports: [{id: 'text', direction: 'in'}],
  }]});
  assert.equal(await cdp.evaluate('JSON.stringify(host) === original && runs === 0'), true);
  assert.deepEqual(networkRequests, requests);
});

test('authoritative changed fields replace ambiguous drafts even when last-member parsing would match', async () => {
  await edit(labelSelector, 'Unsent label');
  const raw = '{"x":1,"x":2}';
  await edit(inputsSelector, raw);
  await cdp.evaluate(`view.setState({node: {...host.node, label: 'Accepted label', x: 94}})`);
  assert.deepEqual(await draftState(), {label: 'Accepted label', inputs: raw,
    invalid: 'true', error: duplicateError, status: '', calls: 0, runs: 0});
  await cdp.evaluate(`view.setState({node: {...host.node, label: 'Accepted label', inputs: {x: 2}, x: 94}})`);
  assert.deepEqual(await draftState(), {label: 'Accepted label', inputs: '{\n  "x": 2\n}',
    invalid: 'false', error: '', status: '', calls: 0, runs: 0});
  await edit(inputsSelector, raw);
  await click(resetSelector);
  assert.deepEqual(await draftState(), {label: 'Accepted label', inputs: '{\n  "x": 2\n}',
    invalid: 'false', error: '', status: '', calls: 0, runs: 0});
});

test('selection, visible labelled controls, scoped CSS and explicit keyboard apply', async () => {
  assert.deepEqual(await cdp.evaluate(`({label: label.value, inputs: JSON.parse(inputs.value),
    labels: [label.labels[0].textContent, inputs.labels[0].textContent],
    rootDisplay: getComputedStyle(document.querySelector('.plaina-inspector')).display,
    hostDisplay: getComputedStyle(document.querySelector('main')).display})`), {
    label: 'Summarize notes',
    inputs: {text: 'Release notes', count: 2, enabled: true, optional: null, nested: {tags: ['release', false, 3]}},
    labels: ['Label', 'Inputs (JSON object)'], rootDisplay: 'grid', hostDisplay: 'block',
  });
  await edit(labelSelector, 'Draft summary');
  await edit(inputsSelector, '{"text":"New notes","items":[null,true,4,{"name":"café"}],"__proto__":{"safe":true}}');
  assert.equal(await cdp.evaluate('changes.length'), 0, 'Editing is only a draft.');
  await key('Tab');
  assert.equal(await cdp.evaluate('document.activeElement.textContent'), 'Apply changes');
  await key('Enter');
  assert.deepEqual(await cdp.evaluate('changes'), [{
    id: 'text-1', label: 'Draft summary',
    inputs: JSON.parse('{"text":"New notes","items":[null,true,4,{"name":"café"}],"__proto__":{"safe":true}}'),
    x: 25, ports: [{id: 'text', direction: 'in'}],
  }]);
  assert.equal(await cdp.evaluate('JSON.stringify(host) === original && runs === 0'), true);
  await key('Tab');
  assert.equal(await cdp.evaluate('document.activeElement.textContent'), 'Reset draft');
  await key('Enter');
  assert.deepEqual(await draftState(), {label: 'Summarize notes', inputs: acceptedInputsText,
    invalid: 'false', error: '', status: '', calls: 1, runs: 0});
  await key('Tab', 8);
  assert.equal(await cdp.evaluate('document.activeElement.textContent'), 'Apply changes');
  await cdp.evaluate(`changes[0].ports[0].id = 'changed'; changes[0].inputs.items[3].name = 'changed'`);
  assert.equal(await cdp.evaluate('JSON.stringify(host) === original'), true, 'Callback payload is detached.');
});

test('pointer reset discards both drafts after unchanged notifications without submitting or requesting work', async () => {
  await cdp.evaluate(`window.outer = document.createElement('form');
    document.body.append(outer); outer.append(document.querySelector('main'));
    window.submits = 0;
    outer.addEventListener('submit', event => { submits++; event.preventDefault(); });`);
  await edit(labelSelector, 'Abandoned label');
  await edit(inputsSelector, '{ "local" : [4, false] }');
  await cdp.evaluate('view.setState({...host, node: {...host.node, x: 91}})');
  assert.deepEqual(await draftState(), {label: 'Abandoned label', inputs: '{ "local" : [4, false] }',
    invalid: 'false', error: '', status: '', calls: 0, runs: 0});
  networkRequests.length = 0;
  await click(resetSelector);
  assert.deepEqual(await draftState(), {label: 'Summarize notes', inputs: acceptedInputsText,
    invalid: 'false', error: '', status: '', calls: 0, runs: 0});
  assert.equal(await cdp.evaluate('submits'), 0, 'Reset cannot submit the inspector or enclosing form.');
  assert.deepEqual(networkRequests, [], 'Reset makes no network requests.');
  assert.equal(await cdp.evaluate(`JSON.stringify(host) === original && Object.isFrozen(host.node.inputs.nested.tags)`), true);
  await click('button[type="submit"]');
  assert.deepEqual(await cdp.evaluate('changes'), [{id: 'text-1', label: 'Summarize notes',
    inputs: {text: 'Release notes', count: 2, enabled: true, optional: null,
      nested: {tags: ['release', false, 3]}}, x: 91, ports: [{id: 'text', direction: 'in'}]}]);
});

test('reset recovers incomplete and overflowing JSON through pointer and keyboard input', async () => {
  for (const [index, invalid] of ['{"text":', '{"n":1e400}', '{"nested":[1e400]}'].entries()) {
    await edit(labelSelector, 'Invalid edit');
    await edit(inputsSelector, invalid);
    await click('button[type="submit"]');
    assert.equal(await cdp.evaluate(`inputs.getAttribute('aria-invalid')`), 'true');
    if (index === 0) {
      await click(resetSelector);
    } else {
      // Invalid Apply returns focus to Inputs; both actions remain reachable by Tab.
      await key('Tab');
      assert.equal(await cdp.evaluate('document.activeElement.textContent'), 'Apply changes');
      await key('Tab');
      assert.equal(await cdp.evaluate('document.activeElement.textContent'), 'Reset draft');
      await key('Enter');
    }
    assert.deepEqual(await draftState(), {label: 'Summarize notes', inputs: acceptedInputsText,
      invalid: 'false', error: '', status: '', calls: 0, runs: 0});
  }
  await edit(labelSelector, 'Recovered label');
  await edit(inputsSelector, '{"recovered":true}');
  await click('button[type="submit"]');
  assert.deepEqual(await cdp.evaluate('changes'), [{id: 'text-1', label: 'Recovered label',
    inputs: {recovered: true}, x: 25, ports: [{id: 'text', direction: 'in'}]}]);
});

test('reset uses latest accepted values after host edits and synchronous Apply echoes or overrides', async () => {
  for (const mode of ['unaccepted', 'echo', 'override']) {
    await cdp.evaluate(`view.destroy(); window.changes = [];
      window.latest = {node: {id: 'text-1', label: 'Host label', inputs: {host: 8}, x: 70}};
      view = mountInspector({container: document.querySelector('main'), state: host,
        onChange: node => {
          changes.push(node);
          ${mode === 'unaccepted' ? '' : mode === 'echo' ? 'view.setState({node});'
            : `view.setState({node: {...node, label: 'Host override', inputs: {override: true}, x: 99}});`}
        }});
      window.label = document.querySelector('[name="label"]');
      window.inputs = document.querySelector('[name="inputs"]');
      view.setState(latest);`);
    await edit(labelSelector, 'Proposed label');
    await edit(inputsSelector, '{ "proposed" : [2] }');
    await click('button[type="submit"]');
    assert.deepEqual(await cdp.evaluate('changes'), [{id: 'text-1', label: 'Proposed label',
      inputs: {proposed: [2]}, x: 70}]);
    assert.equal(await cdp.evaluate(`document.querySelector('[role="status"]').textContent`), 'Changes proposed.');
    await edit(labelSelector, 'Later unsent label');
    await edit(inputsSelector, '{"later":');
    await click(resetSelector);
    const accepted = mode === 'unaccepted' ? {label: 'Host label', inputs: {host: 8}, x: 70}
      : mode === 'echo' ? {label: 'Proposed label', inputs: {proposed: [2]}, x: 70}
        : {label: 'Host override', inputs: {override: true}, x: 99};
    assert.deepEqual(await draftState(), {label: accepted.label, inputs: JSON.stringify(accepted.inputs, null, 2),
      invalid: 'false', error: '', status: '', calls: 1, runs: 0});
    await click('button[type="submit"]');
    assert.deepEqual(await cdp.evaluate('changes[1]'), {id: 'text-1', ...accepted});
  }
});

test('invalid JSON, non-object inputs and overflowing numbers show errors without callbacks', async () => {
  for (const invalid of ['{"text":', '{"x":1,}', 'null', '[]', 'false', '12', '"text"', '{"n":1e400}', '{"nested":[1e400]}']) {
    await edit(inputsSelector, invalid);
    await click('button');
    assert.deepEqual(await cdp.evaluate(`({calls: changes.length, invalid: inputs.getAttribute('aria-invalid'),
      errorVisible: !!document.querySelector('[role="alert"]').getBoundingClientRect().height,
      hasError: document.querySelector('[role="alert"]').textContent.length > 0,
      draft: inputs.value, untouched: JSON.stringify(host) === original, runs})`), {
      calls: 0, invalid: 'true', errorVisible: true, hasError: true, draft: invalid, untouched: true, runs: 0,
    });
  }
  await edit(inputsSelector, '{}');
  assert.equal(await cdp.evaluate(`inputs.getAttribute('aria-invalid')`), 'false');
  await click('button');
  assert.deepEqual(await cdp.evaluate('changes[0].inputs'), {});
});

test('unchanged state preserves draft fields, DOM identity, focus, cursor and parse error', async () => {
  await edit(labelSelector, 'Unapplied label');
  await cdp.evaluate('label.setSelectionRange(2, 7)');
  await cdp.evaluate('view.setState(JSON.parse(original))');
  assert.deepEqual(await cdp.evaluate(`({same: label === document.querySelector('[name="label"]'),
    focus: document.activeElement === label, text: label.value, start: label.selectionStart, end: label.selectionEnd})`),
  {same: true, focus: true, text: 'Unapplied label', start: 2, end: 7});
  await edit(inputsSelector, '{"draft":');
  await cdp.evaluate(`inputs.setSelectionRange(3, 6); view.setState(JSON.parse(original))`);
  assert.deepEqual(await cdp.evaluate(`({same: inputs === document.querySelector('[name="inputs"]'),
    focus: document.activeElement === inputs, text: inputs.value, start: inputs.selectionStart,
    end: inputs.selectionEnd, invalid: inputs.getAttribute('aria-invalid'), calls: changes.length})`),
  {same: true, focus: true, text: '{"draft":', start: 3, end: 6, invalid: 'true', calls: 0});
  await cdp.call('Input.insertText', {text: 'xy'});
  assert.equal(await cdp.evaluate('inputs.value'), '{"dxyt":');
});

test('echoed valid changes preserve JSON formatting and focus through unrelated updates', async () => {
  await cdp.evaluate('window.echo = true');
  await edit(inputsSelector, '{ "first" : [1, 2], "last" : null }');
  await cdp.evaluate('inputs.setSelectionRange(5, 9)');
  // Real submit input, followed by focus restoration to test a later state notification.
  await click('button');
  await click(inputsSelector);
  await cdp.evaluate(`inputs.setSelectionRange(5, 9);
    view.setState({node: {...changes[0], x: 90, inputs: {last: null, first: [1, 2]}}})`);
  assert.deepEqual(await cdp.evaluate(`({text: inputs.value, start: inputs.selectionStart,
    end: inputs.selectionEnd, focus: document.activeElement === inputs, calls: changes.length})`),
  {text: '{ "first" : [1, 2], "last" : null }', start: 5, end: 9, focus: true, calls: 1});
  await edit(labelSelector, 'Renamed again');
  await click('button');
  assert.equal(await cdp.evaluate('changes[1].x'), 90, 'Proposals preserve current host metadata.');
});

test('external updates replace only changed fields and switching selection discards old drafts', async () => {
  await edit(inputsSelector, '{"draft":');
  await cdp.evaluate(`inputs.setSelectionRange(2, 5);
    view.setState({node: {...host.node, label: 'External label'}})`);
  assert.deepEqual(await cdp.evaluate(`({label: label.value, draft: inputs.value,
    focus: document.activeElement === inputs, start: inputs.selectionStart, end: inputs.selectionEnd})`),
  {label: 'External label', draft: '{"draft":', focus: true, start: 2, end: 5});
  await cdp.evaluate(`view.setState({node: {...host.node, inputs: {external: 9}}})`);
  assert.deepEqual(await cdp.evaluate('JSON.parse(inputs.value)'), {external: 9});
  assert.equal(await cdp.evaluate(`inputs.getAttribute('aria-invalid')`), 'false');
  await edit(labelSelector, 'Old node draft');
  await cdp.evaluate(`view.setState({node: {id: 'file-2', label: 'Read notes', inputs: {path: 'notes.txt'}}})`);
  assert.equal(await cdp.evaluate('label.value'), 'Read notes');
  await click('button');
  assert.deepEqual(await cdp.evaluate('changes'), [{id: 'file-2', label: 'Read notes', inputs: {path: 'notes.txt'}}]);
  await cdp.evaluate('view.setState({node: null})');
  assert.deepEqual(await cdp.evaluate(`({visible: document.querySelector('form').hidden,
    resetDisabled: document.querySelector('button[type="button"]').disabled,
    empty: document.querySelector('.plaina-inspector > p').textContent, fields: [label.value, inputs.value], runs})`),
  {visible: true, resetDisabled: true, empty: 'Select a node to edit its properties.', fields: ['', ''], runs: 0});
  await cdp.evaluate(`document.querySelector('button[type="button"]').click()`);
  assert.equal(await cdp.evaluate('changes.length'), 1);
  await cdp.evaluate('view.setState(host)');
  assert.equal(await cdp.evaluate('label.value'), 'Summarize notes');
});

test('malicious labels, input keys and values remain literal and never execute', async () => {
  const malicious = '<img src=x onerror="window.attacked=1"><script>window.attacked=2</script>';
  const data = {node: {id: malicious, label: malicious, inputs: {[malicious]: malicious}}};
  await cdp.evaluate(`view.setState(${JSON.stringify(data)})`);
  assert.equal(await cdp.evaluate('label.value'), malicious);
  assert.deepEqual(await cdp.evaluate('JSON.parse(inputs.value)'), data.node.inputs);
  await click('button');
  assert.deepEqual(await cdp.evaluate('changes[0]'), data.node);
  await edit(labelSelector, malicious + ' edited');
  await click('button');
  assert.equal(await cdp.evaluate('changes[1].label'), malicious + ' edited');
  await edit(inputsSelector, '{"abandoned":true}');
  await click(resetSelector);
  assert.deepEqual(await draftState(), {label: malicious, inputs: JSON.stringify(data.node.inputs, null, 2),
    invalid: 'false', error: '', status: '', calls: 2, runs: 0});
  assert.deepEqual(await cdp.evaluate(`({elements: document.querySelectorAll('main img, main script').length,
    attacked: !!window.attacked, runs})`), {elements: 0, attacked: false, runs: 0});
});

test('reset stays local to its inspector and preserves another inspector draft and focus', async () => {
  await cdp.evaluate(`window.otherContainer = document.createElement('aside');
    document.body.append(otherContainer); window.otherCalls = [];
    window.other = mountInspector({container: otherContainer,
      state: {node: {id: 'other', label: 'Other node', inputs: {other: true}}},
      onChange: node => otherCalls.push(node)});`);
  await edit(labelSelector, 'First draft');
  await edit(inputsSelector, '{"first":1,"first":2}');
  await edit('aside [name="label"]', 'Second draft');
  await edit('aside [name="inputs"]', '{"second":1,"second":2}');
  await cdp.evaluate(`window.otherInputs = otherContainer.querySelector('[name="inputs"]');
    otherInputs.setSelectionRange(3, 6);
    // DOM activation does not move focus from the other mount.
    document.querySelector('main button[type="button"]').click();`);
  assert.deepEqual(await draftState(), {label: 'Summarize notes', inputs: acceptedInputsText,
    invalid: 'false', error: '', status: '', calls: 0, runs: 0});
  assert.deepEqual(await cdp.evaluate(`({label: otherContainer.querySelector('[name="label"]').value,
    inputs: otherInputs.value, invalid: otherInputs.getAttribute('aria-invalid'),
    focus: document.activeElement === otherInputs, start: otherInputs.selectionStart,
    end: otherInputs.selectionEnd, calls: otherCalls.length})`),
  {label: 'Second draft', inputs: '{"second":1,"second":2}', invalid: 'true', focus: true, start: 3, end: 6, calls: 0});
  await key('Tab');
  await key('Enter');
  assert.deepEqual(await cdp.evaluate(`({calls: changes.length, otherCalls: otherCalls.length,
    error: otherContainer.querySelector('[role="alert"]').textContent,
    focus: document.activeElement === otherInputs})`),
  {calls: 0, otherCalls: 0, error: duplicateError, focus: true});
  await edit('aside [name="inputs"]', '{"second":2}');
  await click('aside button[type="submit"]');
  assert.deepEqual(await cdp.evaluate('otherCalls'), [{id: 'other', label: 'Second draft', inputs: {second: 2}}]);
  assert.deepEqual(await draftState(), {label: 'Summarize notes', inputs: acceptedInputsText,
    invalid: 'false', error: '', status: '', calls: 0, runs: 0});
});

test('instances own DOM and listeners; destroy is isolated and stops detached controls', async () => {
  await cdp.evaluate(`window.otherContainer = document.createElement('aside');
    document.body.append(otherContainer);
    window.otherCalls = [];
    window.other = mountInspector({container: otherContainer, state: {node: null}, onChange: n => otherCalls.push(n)});
    window.errorIds = Array.from(document.querySelectorAll('[role="alert"]'), element => element.id);
    window.oldForm = document.querySelector('form');
    window.oldReset = oldForm.querySelector('button[type="button"]');
    window.sibling = document.createElement('p'); sibling.textContent = 'Caller content';
    document.querySelector('main').append(sibling);
    view.destroy(); view.destroy(); view.setState(host);
    label.value = 'Detached label'; inputs.value = '{"detached":1,"detached":2}';
    oldForm.querySelector('[role="status"]').textContent = 'Detached status';
    oldForm.querySelector('[role="alert"]').textContent = 'Detached error';
    inputs.setAttribute('aria-invalid', 'detached');
    inputs.dispatchEvent(new Event('input', {bubbles: true}));
    label.dispatchEvent(new Event('input', {bubbles: true}));
    oldReset.click();
    oldForm.dispatchEvent(new Event('submit', {bubbles: true, cancelable: true}));
    other.setState({node: {id: 'other', label: 'Other node', inputs: {}}});`);
  assert.deepEqual(await cdp.evaluate(`({main: document.querySelector('main').textContent,
    calls: changes.length, roots: document.querySelectorAll('.plaina-inspector').length})`),
  {main: 'Caller content', calls: 0, roots: 1});
  assert.equal(await cdp.evaluate('new Set(errorIds).size'), 2, 'Error descriptions belong to each instance.');
  assert.deepEqual(await cdp.evaluate(`({label: label.value, inputs: inputs.value,
    status: oldForm.querySelector('[role="status"]').textContent,
    error: oldForm.querySelector('[role="alert"]').textContent,
    invalid: inputs.getAttribute('aria-invalid')})`),
  {label: 'Detached label', inputs: '{"detached":1,"detached":2}', status: 'Detached status',
    error: 'Detached error', invalid: 'detached'});
  await cdp.evaluate(`inputs.value = '{"corrected":true}';
    inputs.dispatchEvent(new Event('input', {bubbles: true}));
    oldForm.dispatchEvent(new Event('submit', {bubbles: true, cancelable: true}));
    oldReset.click();`);
  assert.deepEqual(await cdp.evaluate(`({calls: changes.length, inputs: inputs.value,
    status: oldForm.querySelector('[role="status"]').textContent,
    error: oldForm.querySelector('[role="alert"]').textContent,
    invalid: inputs.getAttribute('aria-invalid')})`),
  {calls: 0, inputs: '{"corrected":true}', status: 'Detached status',
    error: 'Detached error', invalid: 'detached'});
  await edit('aside [name="label"]', 'Independent edit');
  await click('aside button');
  assert.deepEqual(await cdp.evaluate('otherCalls'), [{id: 'other', label: 'Independent edit', inputs: {}}]);
});

test('invalid host state is rejected atomically and callback failure keeps a visible draft', async () => {
  await edit(labelSelector, 'Unsent label');
  await edit(inputsSelector, '{"unsent":');
  const errors = await cdp.evaluate(`(() => {
    const invalid = [{}, {node: {id:'x', label:'x', inputs:[]}},
      {node: {...host.node, inputs: {n: Infinity}}}, {node: {...host.node, inputs: {bad: undefined}}}];
    return invalid.map(value => { try { view.setState(value); return false; } catch { return true; } });
  })()`);
  assert.deepEqual(errors, [true, true, true, true]);
  assert.equal(await cdp.evaluate('label.value'), 'Unsent label');
  assert.equal(await cdp.evaluate('inputs.value'), '{"unsent":');
  await click(resetSelector);
  assert.deepEqual(await draftState(), {label: 'Summarize notes', inputs: acceptedInputsText,
    invalid: 'false', error: '', status: '', calls: 0, runs: 0});
  await cdp.evaluate(`view.destroy(); window.attempts = 0; window.refuse = true;
    view = mountInspector({container: document.querySelector('main'), state: host,
      onChange: node => { attempts++; if (refuse) throw Error('Host edit refused'); changes.push(node); }});
    window.label = document.querySelector('[name="label"]');
    window.inputs = document.querySelector('[name="inputs"]');`);
  await edit(labelSelector, 'Retained draft');
  await edit(inputsSelector, '{"retained":true}');
  await click('button');
  assert.deepEqual(await cdp.evaluate(`({attempts, label: document.querySelector('[name="label"]').value,
    status: document.querySelector('[role="status"]').textContent, untouched: JSON.stringify(host) === original})`),
  {attempts: 1, label: 'Retained draft', status: 'Could not apply changes. Your draft is retained; try again.', untouched: true});
  await key('Tab');
  assert.equal(await cdp.evaluate('document.activeElement.textContent'), 'Reset draft');
  await key('Enter');
  assert.deepEqual(await draftState(), {label: 'Summarize notes', inputs: acceptedInputsText,
    invalid: 'false', error: '', status: '', calls: 0, runs: 0});
  assert.equal(await cdp.evaluate('attempts'), 1, 'Reset does not retry the callback.');
  await cdp.evaluate(`view.setState({node: {...host.node, label: 'Later accepted', inputs: {later: 2}, x: 42}})`);
  await edit(labelSelector, 'Abandoned retry');
  await edit(inputsSelector, '{"later":');
  await click(resetSelector);
  assert.deepEqual(await draftState(), {label: 'Later accepted', inputs: '{\n  "later": 2\n}',
    invalid: 'false', error: '', status: '', calls: 0, runs: 0});
  await cdp.evaluate('window.refuse = false');
  await click('button[type="submit"]');
  assert.deepEqual(await cdp.evaluate('({attempts, changes})'), {attempts: 2, changes: [{
    id: 'text-1', label: 'Later accepted', inputs: {later: 2}, x: 42, ports: [{id: 'text', direction: 'in'}],
  }]});
});

for (const [selection, replacement] of [
  ['same ID', {node: {id: 'text-1', label: 'Accepted replacement', inputs: {accepted: ['latest', null]},
    x: 81, ports: [{id: 'latest', direction: 'in'}], revision: 7}}],
  ['different ID', {node: {id: 'file-2', label: 'Read accepted file', inputs: {path: 'latest.txt'},
    x: 82, ports: [{id: 'file', direction: 'out'}], revision: 8}}],
  ['cleared selection', {node: null}],
]) {
  test(`accepted ${selection} wins when Apply supplies state then throws`, async () => {
    const requests = [...networkRequests];
    await cdp.evaluate(`view.destroy(); window.replacement = ${JSON.stringify(replacement)};
      view = mountInspector({container: document.querySelector('main'), state: host,
        onChange: node => {
          changes.push(node);
          if (changes.length === 1) {
            view.setState(replacement);
            throw Error('private host failure after accepted work');
          }
        }, onRun: () => runs++});
      window.label = document.querySelector('[name="label"]');
      window.inputs = document.querySelector('[name="inputs"]');`);
    await edit(labelSelector, 'Superseded proposal');
    await edit(inputsSelector, '{ "superseded" : [false, 3] }');
    assert.equal(await cdp.evaluate('changes.length'), 0);
    if (selection === 'different ID') {
      await key('Tab');
      assert.equal(await cdp.evaluate('document.activeElement.textContent'), 'Apply changes');
      await key('Enter');
    } else {
      await click('button[type="submit"]');
    }
    assert.deepEqual(await cdp.evaluate('changes'), [{id: 'text-1', label: 'Superseded proposal',
      inputs: {superseded: [false, 3]}, x: 25, ports: [{id: 'text', direction: 'in'}]}]);
    assert.deepEqual(await draftState(), {label: replacement.node?.label ?? '',
      inputs: replacement.node ? JSON.stringify(replacement.node.inputs, null, 2) : '',
      invalid: 'false', error: '', status: '', calls: 1, runs: 0});
    assert.deepEqual(await cdp.evaluate(`({hidden: document.querySelector('form').hidden,
      resetDisabled: document.querySelector('button[type="button"]').disabled,
      emptyVisible: !document.querySelector('.plaina-inspector > p').hidden})`),
    {hidden: !replacement.node, resetDisabled: !replacement.node, emptyVisible: !replacement.node});
    assert.deepEqual(networkRequests, requests, 'Accepted replacement and callback failure do no network work.');

    const latest = replacement.node ?? {id: 'text-3', label: 'New host selection',
      inputs: {current: true}, x: 83, ports: [{id: 'new', direction: 'in'}], revision: 9};
    if (!replacement.node) {
      // A submit on the hidden form cannot restore the superseded selection.
      await cdp.evaluate(`document.querySelector('form').dispatchEvent(
        new Event('submit', {bubbles: true, cancelable: true}))`);
      assert.equal(await cdp.evaluate('changes.length'), 1);
      await cdp.evaluate(`view.setState({node: ${JSON.stringify(latest)}})`);
    }
    await edit(labelSelector, 'Explicit later edit');
    await edit(inputsSelector, '{ "later" : [1, true] }');
    assert.equal(await cdp.evaluate('changes.length'), 1);
    await key('Tab');
    assert.equal(await cdp.evaluate('document.activeElement.textContent'), 'Apply changes');
    await key('Enter');
    assert.deepEqual(await cdp.evaluate('changes[1]'), {...latest,
      label: 'Explicit later edit', inputs: {later: [1, true]}});
    assert.deepEqual(await draftState(), {label: 'Explicit later edit', inputs: '{ "later" : [1, true] }',
      invalid: 'false', error: '', status: 'Changes proposed.', calls: 2, runs: 0});
    await edit(labelSelector, 'Abandoned later edit');
    await edit(inputsSelector, '{"abandoned":');
    await click(resetSelector);
    assert.deepEqual(await draftState(), {label: latest.label, inputs: JSON.stringify(latest.inputs, null, 2),
      invalid: 'false', error: '', status: '', calls: 2, runs: 0});
    await click('button[type="submit"]');
    assert.deepEqual(await cdp.evaluate('changes[2]'), latest, 'Reset uses literal latest accepted metadata and fields.');
    assert.equal(await cdp.evaluate('changes.length === 3 && runs === 0 && JSON.stringify(host) === original'), true);
    assert.deepEqual(networkRequests, requests, 'Later editing, Apply and Reset do no network work.');
  });
}

test('unchanged accepted notification before a throw preserves exact drafts and independent mounts', async () => {
  const requests = [...networkRequests];
  await cdp.evaluate(`view.destroy();
    window.otherContainer = document.createElement('aside'); document.body.append(otherContainer);
    window.otherCalls = [];
    window.other = mountInspector({container: otherContainer, state: host,
      onChange: node => otherCalls.push(node)});
    view = mountInspector({container: document.querySelector('main'), state: host,
      onChange: node => {
        changes.push(node);
        view.setState(JSON.parse(original));
        throw Error('private failure after unchanged notification');
      }, onRun: () => runs++});
    window.label = document.querySelector('main [name="label"]');
    window.inputs = document.querySelector('main [name="inputs"]');`);
  await edit('aside [name="label"]', 'Other unsent label');
  await edit('aside [name="inputs"]', '{ "other" : [false] }');
  await edit('main [name="label"]', 'Unsent\nlabel');
  await edit('main [name="inputs"]', '{ "unsent" : [true, null] }\n');
  await key('Tab');
  await key('Enter');
  assert.deepEqual(await draftState(), {label: 'Unsent\nlabel', inputs: '{ "unsent" : [true, null] }\n',
    invalid: 'false', error: '', status: '', calls: 1, runs: 0});
  assert.deepEqual(await cdp.evaluate('changes'), [{id: 'text-1', label: 'Unsent\nlabel',
    inputs: {unsent: [true, null]}, x: 25, ports: [{id: 'text', direction: 'in'}]}]);
  await click('main button[type="button"]');
  assert.deepEqual(await draftState(), {label: 'Summarize notes', inputs: acceptedInputsText,
    invalid: 'false', error: '', status: '', calls: 1, runs: 0});
  assert.deepEqual(await cdp.evaluate(`({label: otherContainer.querySelector('[name="label"]').value,
    inputs: otherContainer.querySelector('[name="inputs"]').value,
    status: otherContainer.querySelector('[role="status"]').textContent, calls: otherCalls.length})`),
  {label: 'Other unsent label', inputs: '{ "other" : [false] }', status: '', calls: 0});
  assert.deepEqual(networkRequests, requests);
});

test('invalid reentrant state and callback argument mutation leave a usable exact retry draft', async () => {
  const requests = [...networkRequests];
  await cdp.evaluate(`view.destroy(); window.refuse = true; window.invalidRejected = false;
    view = mountInspector({container: document.querySelector('main'), state: host,
      onChange: node => {
        changes.push(JSON.parse(JSON.stringify(node)));
        if (refuse) {
          node.id = 'unauthorized'; node.label = 'Unauthorized label';
          node.inputs.retry[0] = 'unauthorized'; node.ports[0].id = 'unauthorized'; node.x = -1;
          try { view.setState({node: {...node, inputs: []}}); }
          catch (error) { invalidRejected = error instanceof TypeError; }
          throw Error('private callback detail that must never be displayed');
        }
        view.setState({node});
      }, onRun: () => runs++});
    window.label = document.querySelector('[name="label"]');
    window.inputs = document.querySelector('[name="inputs"]');`);
  await edit(labelSelector, 'Retained\nlabel');
  await edit(inputsSelector, '{ "retry" : [false, 2] }\n');
  await key('Tab');
  await key('Enter');
  assert.deepEqual(await draftState(), {label: 'Retained\nlabel', inputs: '{ "retry" : [false, 2] }\n',
    invalid: 'false', error: '', status: 'Could not apply changes. Your draft is retained; try again.',
    calls: 1, runs: 0});
  assert.equal(await cdp.evaluate('invalidRejected && JSON.stringify(host) === original'), true);
  assert.deepEqual(await cdp.evaluate('changes'), [{id: 'text-1', label: 'Retained\nlabel',
    inputs: {retry: [false, 2]}, x: 25, ports: [{id: 'text', direction: 'in'}]}]);
  assert.deepEqual(networkRequests, requests);
  await click(resetSelector);
  assert.deepEqual(await draftState(), {label: 'Summarize notes', inputs: acceptedInputsText,
    invalid: 'false', error: '', status: '', calls: 1, runs: 0});
  await cdp.evaluate('window.refuse = false');
  await edit(labelSelector, 'Corrected retry');
  await edit(inputsSelector, '{ "corrected" : [true] }');
  await click('button[type="submit"]');
  assert.deepEqual(await cdp.evaluate('changes[1]'), {id: 'text-1', label: 'Corrected retry',
    inputs: {corrected: [true]}, x: 25, ports: [{id: 'text', direction: 'in'}]});
  assert.deepEqual(await draftState(), {label: 'Corrected retry', inputs: '{ "corrected" : [true] }',
    invalid: 'false', error: '', status: 'Changes proposed.', calls: 2, runs: 0});
  await edit(inputsSelector, '{"abandoned":');
  await click(resetSelector);
  assert.deepEqual(await draftState(), {label: 'Corrected retry', inputs: '{\n  "corrected": [\n    true\n  ]\n}',
    invalid: 'false', error: '', status: '', calls: 2, runs: 0});
  assert.deepEqual(networkRequests, requests, 'Invalid state, refusal, correction and Reset do no network work.');
});

for (const throws of [false, true]) {
  test(`destroy inside Apply prevents all later mutations on ${throws ? 'throwing' : 'normal'} return`, async () => {
    const requests = [...networkRequests];
    await cdp.evaluate(`view.destroy();
      view = mountInspector({container: document.querySelector('main'), state: host,
        onChange: node => {
          changes.push(node);
          view.destroy();
          window.destroyedDOM = retainedRoot.outerHTML;
          window.mutations = [];
          window.observer = new MutationObserver(records => mutations.push(...records));
          observer.observe(retainedRoot, {subtree: true, childList: true, characterData: true, attributes: true});
          ${throws ? "throw Error('private teardown failure');" : ''}
        }, onRun: () => runs++});
      window.label = document.querySelector('[name="label"]');
      window.inputs = document.querySelector('[name="inputs"]');
      window.retainedRoot = document.querySelector('.plaina-inspector');
      window.retainedStatus = retainedRoot.querySelector('[role="status"]');
      window.retainedForm = retainedRoot.querySelector('form');`);
    await edit(labelSelector, 'Final draft');
    await edit(inputsSelector, '{ "final" : [null, 4] }');
    if (throws) {
      await click('button[type="submit"]');
    } else {
      await key('Tab');
      await key('Enter');
    }
    assert.deepEqual(await cdp.evaluate(`({mutations: mutations.length,
      sameDOM: retainedRoot.outerHTML === destroyedDOM, attached: retainedRoot.isConnected,
      label: label.value, inputs: inputs.value, status: retainedStatus.textContent, calls: changes.length, runs})`),
    {mutations: 0, sameDOM: true, attached: false, label: 'Final draft',
      inputs: '{ "final" : [null, 4] }', status: '', calls: 1, runs: 0});
    assert.deepEqual(await cdp.evaluate('changes'), [{id: 'text-1', label: 'Final draft',
      inputs: {final: [null, 4]}, x: 25, ports: [{id: 'text', direction: 'in'}]}]);
    await cdp.evaluate(`view.setState({node: {id: 'later', label: 'Later', inputs: {later: true}}});
      view.destroy(); document.querySelector('main').append(retainedRoot);
      // Contain native form submission after teardown; the inspector listener is gone.
      window.nativeSubmits = 0;
      retainedForm.addEventListener('submit', event => { nativeSubmits++; event.preventDefault(); });`);
    assert.equal(await cdp.evaluate('mutations.length'), 0);
    await edit(labelSelector, 'Detached edit');
    await edit(inputsSelector, '{"detached":1,"detached":2}');
    assert.deepEqual(await draftState(), {label: 'Detached edit', inputs: '{"detached":1,"detached":2}',
      invalid: 'false', error: '', status: '', calls: 1, runs: 0});
    await key('Tab');
    await key('Enter');
    await click(resetSelector);
    assert.deepEqual(await draftState(), {label: 'Detached edit', inputs: '{"detached":1,"detached":2}',
      invalid: 'false', error: '', status: '', calls: 1, runs: 0});
    assert.equal(await cdp.evaluate('nativeSubmits'), 1, 'Reattached Apply is activated but its callback stays inactive.');
    assert.equal(await cdp.evaluate('mutations.length'), 0, 'Reattached editors and Reset have no active inspector listeners.');
    assert.deepEqual(networkRequests, requests, 'Teardown and retained controls do no network work.');
  });
}
