import assert from 'node:assert/strict';
import { after, afterEach, before, beforeEach, test } from 'node:test';
import { createServer } from 'node:http';
import { spawn } from 'node:child_process';
import { access, mkdtemp, readFile, rm } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { once } from 'node:events';
import { fileURLToPath } from 'node:url';
import { createHash } from 'node:crypto';

// No driver package or installed application state: each run owns a temporary profile,
// loopback fixture server and headless browser. CDP drives real input and hit testing.
const root = new URL('../../', import.meta.url);
// An explicit installed directory is authoritative: never fall back to checkout assets.
const installedAssets = process.env.PLAINA_COMPONENT_ASSETS;
const assets = installedAssets || fileURLToPath(new URL('src/plaina/web/', root));
const moduleURL = installedAssets ? '/dashboard.js' : '/src/plaina/web/dashboard.js';
const styleURL = installedAssets ? '/dashboard.css' : '/src/plaina/web/dashboard.css';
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
      if (value.method === 'Network.requestWillBeSent') networkRequests.push(value.params.request.url);
      if (value.method === 'Runtime.exceptionThrown') browserErrors.push(value.params.exceptionDetails.text);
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
  // Node records signal termination separately, leaving exitCode null.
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

before(async context => {
  const source = await readFile(join(assets, 'dashboard.js'));
  const css = await readFile(join(assets, 'dashboard.css'));
  server = createServer((request, response) => {
    if (request.url === moduleURL) {
      response.writeHead(200, { 'Content-Type': 'text/javascript' });
      response.end(source);
    } else if (request.url === styleURL) {
      response.writeHead(200, { 'Content-Type': 'text/css' });
      response.end(css);
    } else if (request.url === '/') {
      response.writeHead(200, { 'Content-Type': 'text/html' });
      response.end(`<!doctype html><meta charset="utf-8"><link rel="stylesheet" href="${installedAssets ? './dashboard.css' : styleURL}"><link rel="icon" href="data:,"><title>Execution identity search fixture</title><main></main>`);
    } else {
      response.writeHead(404).end();
    }
  });
  server.listen(0, '127.0.0.1');
  await once(server, 'listening');
  origin = `http://127.0.0.1:${server.address().port}`;
  profile = await mkdtemp(join(process.platform === 'win32' ? 'C:/tmp' : tmpdir(), 'plaina-dashboard-browser-'));
  browser = spawn(await executable(), [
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
  context.diagnostic(JSON.stringify({ node: process.version, browser: await cdp.call('Browser.getVersion'),
    assets, moduleURL, styleURL, sha256: {
      'dashboard.js': createHash('sha256').update(source).digest('hex'),
      'dashboard.css': createHash('sha256').update(css).digest('hex'),
    } }));
});

after(async () => {
  try {
    if (cdp) {
      // Closing the browser may close the socket before its acknowledgement.
      await cdp.call('Browser.close').catch(error => {
        if (!/connection closed/i.test(error.message)) throw error;
      });
      await until(() => hasExited(browser), 'Headless browser did not exit.');
      await browserExited;
    } else if (browser && !hasExited(browser)) {
      browser.kill();
      await browserExited;
    }
  } finally {
    // Cleanup must finish before deleting the profile, even after failed shutdown.
    // An earlier close/timeout error still fails this hook.
    if (browser && !hasExited(browser)) {
      browser.kill();
      await until(() => hasExited(browser), 'Owned headless browser did not stop.');
      await browserExited;
    }
    if (server) await new Promise(resolve => server.close(resolve));
    if (profile) await rm(profile, { recursive: true, force: true, maxRetries: 10, retryDelay: 100 });
  }
  assert.deepEqual(browserErrors, [], 'No uncaught browser exceptions');
});


// Independently authored occurrences share a label and revision substring, not identity.
const captured = { executions: [
  {id:'root-row', label:'Compose report', status:'succeeded', command_id:'Root-command-A17 [x].*',
    target:{node:{workspace:'root-workspace-R1',object:'root-node-N1'},port:'root-action-P1'},
    definition:{ref:{workspace:'root-catalog-D1',object:'root-definition-D2'},revision:'shared-revision-v7/root'},
    parent:null, error_code:null, dispatch:'observed'},
  {id:'child-row', label:'Compose report', status:'failed', command_id:'Child-command-B29',
    target:{node:{workspace:'child-workspace-R2',object:'child-node-N2'},port:'child-action-P2'},
    definition:{ref:{workspace:'child-catalog-D3',object:'child-definition-D4'},revision:'shared-revision-v7/child'},
    parent:{execution:{workspace:'parent-workspace-H1',object:'parent-run-H2'},edge:'parent-edge-H3',iteration:73921},
    error_code:'child-error-E1', dispatch:'observed'},
  {id:'decoy-row', label:'Compose report', status:'failed', command_id:'Other-command-C38',
    target:{node:{workspace:'other-workspace',object:'other-node'},port:'other-action'},
    definition:{ref:{workspace:'other-catalog',object:'other-definition'},revision:'different-revision'},
    parent:null, dispatch:'unknown'},
] };

beforeEach(async () => {
  await cdp.call('Page.navigate', { url: `${origin}/` });
  await until(() => cdp.evaluate(`location.origin === ${JSON.stringify(origin)} && document.readyState === 'complete'`), 'Fixture failed to load.');
  await cdp.evaluate(`(async () => {
    const { mountDashboard } = await import(${JSON.stringify(moduleURL)});
    window.effects = [];
    window.fetch = (...args) => { effects.push(args); throw Error('Unexpected fetch'); };
    const interval = window.setInterval.bind(window);
    const clear = window.clearInterval.bind(window);
    window.timers = new Set();
    window.setInterval = (...args) => { const id = interval(...args); timers.add(id); return id; };
    window.clearInterval = id => { timers.delete(id); clear(id); };
    window.clockCalls = 0;
    window.fixture = ${JSON.stringify(captured)};
    window.makeDashboard = (container = document.querySelector('main'), state = fixture) => mountDashboard({
      container, state, now: () => { clockCalls++; return 10000; },
      onChange: () => effects.push('change'), onRun: () => effects.push('run'),
      onSubmit: () => effects.push('submit'), onSave: () => effects.push('save'),
    });
    window.dashboard = makeDashboard();
  })()`);
  networkRequests.length = 0;
});

afterEach(async () => {
  assert.deepEqual(await cdp.evaluate('effects'), [], 'Inspection never calls host submission hooks.');
  assert.deepEqual(networkRequests, [], 'Search and refresh never issue network requests.');
});

const control = (name, scope = 'document') => `Array.from(${scope}.querySelectorAll('label')).find(label => label.firstChild.textContent === ${JSON.stringify(name)}).control`;

async function clickElement(expression) {
  const point = await cdp.evaluate(`(() => {
    const element = ${expression};
    element.scrollIntoView({block:'center'});
    const box = element.getBoundingClientRect();
    return {x:box.x + box.width / 2, y:box.y + box.height / 2};
  })()`);
  await cdp.call('Input.dispatchMouseEvent', { type:'mousePressed', ...point, button:'left', clickCount:1 });
  await cdp.call('Input.dispatchMouseEvent', { type:'mouseReleased', ...point, button:'left', clickCount:1 });
}

async function key(key, code, modifiers = 0) {
  await cdp.call('Input.dispatchKeyEvent', { type:'keyDown', key, windowsVirtualKeyCode:code, modifiers,
    ...(key === 'Enter' ? {text:'\r'} : {}),
  });
  await cdp.call('Input.dispatchKeyEvent', { type:'keyUp', key, windowsVirtualKeyCode:code, modifiers });
}

async function search(text, scope = 'document') {
  await clickElement(control('Search executions', scope));
  await key('a', 65, process.platform === 'darwin' ? 4 : 2);
  if (text) await cdp.call('Input.insertText', { text });
  else await key('Backspace', 8);
}

async function selectOption(name, text, scope = 'document') {
  const index = await cdp.evaluate(`Array.from((${control(name, scope)}).options).findIndex(option => option.textContent === ${JSON.stringify(text)})`);
  assert.ok(index >= 0, `Missing ${name} option: ${text}`);
  await clickElement(control(name, scope));
  await key('Home', 36);
  for (let step = 0; step < index; step++) await key('ArrowDown', 40);
  await key('Enter', 13);
  assert.equal(await cdp.evaluate(`(${control(name, scope)}).selectedOptions[0].textContent`), text);
}

const visibleIds = (scope = 'document') => cdp.evaluate(`Array.from(${scope}.querySelectorAll('tbody tr:not([hidden])'), row => row.dataset.executionId)`);
const clearFilters = (scope = 'document') => clickElement(`${scope}.querySelector('button')`);

test('finds independently captured command, target, definition, parent and error strings with real typing', async () => {
  assert.deepEqual(await cdp.evaluate(`Array.from(document.querySelectorAll('thead th'), cell => cell.textContent)`),
    ['Execution','Status','Local receipt','Dispatch','Elapsed','Usage']);
  assert.equal(await cdp.evaluate('document.querySelectorAll("details[open]").length'), 0);
  for (const [query, ids] of [
    ['  cOmMaNd-A17  ', ['root-row']], ['command-B29', ['child-row']],
    ['root-workspace-R1', ['root-row']], ['child-node-N2', ['child-row']],
    ['child-action-P2', ['child-row']], ['root-catalog-D1', ['root-row']],
    ['child-definition-D4', ['child-row']],
    ['shared-revision-v7/root', ['root-row']], ['shared-revision-v7/child', ['child-row']],
    ['shared-revision-v7', ['root-row','child-row']],
    ['parent-workspace-H1', ['child-row']], ['parent-run-H2', ['child-row']],
    ['parent-edge-H3', ['child-row']], ['child-error-E1', ['child-row']],
    ['[x].*', ['root-row']], ['root-row', ['root-row']],
    ['COMPOSE REPORT', ['root-row','child-row','decoy-row']], ['succeeded', ['root-row']],
  ]) {
    await search(query);
    assert.deepEqual(await visibleIds(), ids, query);
  }
  // Rendering has no authority over the detached evidence used by search.
  await cdp.evaluate(`document.querySelector('[data-execution-id="root-row"] details span').textContent = 'dom-only-text'`);
  await search('dom-only-text');
  assert.deepEqual(await visibleIds(), []);
  await search('command-A17');
  assert.deepEqual(await visibleIds(), ['root-row']);
});

test('excludes placeholders, malformed fields, labels, arbitrary payloads and cross-field concatenations', async () => {
  await cdp.evaluate(`dashboard.setState({executions:[
    ...fixture.executions,
    {id:'missing'},
    {id:'empty',command_id:'',target:{node:{workspace:'',object:''},port:''},
      definition:{ref:{workspace:'',object:''},revision:''},
      parent:{execution:{workspace:'',object:''},edge:''},error_code:''},
    {id:'malformed',command_id:{text:'nested-command'},target:{node:{workspace:34,object:['nested-node']},port:{text:'nested-port'}},
      definition:{ref:{workspace:['nested-catalog'],object:{text:'nested-definition'}},revision:{text:'nested-revision'}},
      parent:{execution:{workspace:[],object:{text:'nested-parent'}},edge:78,iteration:73922},error_code:['nested-error'],
      receipt:{command_id:'receipt-command',error_code:'receipt-error',disposition:'receipt-only'},dispatch:'dispatch-only',
      inputs:{text:'input-only'},outputs:{text:'output-only'},closure:{text:'closure-only'},extra:{text:'extra-only'}},
    {id:'arrays',command_id:[],target:[{node:{object:'array-node'}}],definition:[{revision:'array-revision'}],
      parent:[{edge:'array-edge'}],error_code:99},
    {id:'scalars',command_id:false,target:'scalar-target',definition:'scalar-definition',parent:'scalar-parent',error_code:{}},
    {id:'nulls',command_id:null,target:null,definition:null,parent:null,error_code:null},
    {id:'left-part',command_id:'right-part',definition:{revision:'tail-part'}},
  ]})`);
  for (const query of [
    'Root execution', 'No error code recorded', 'Unknown', 'Command ID', 'Target workspace',
    'Definition revision', 'Parent execution', 'Execution error code', '73921', '73922',
    'nested-', 'array-node', 'array-revision', 'array-edge', 'scalar-target', 'scalar-definition', 'scalar-parent',
    'receipt-command', 'receipt-error', 'receipt-only', 'dispatch-only', 'input-only', 'output-only', 'closure-only', 'extra-only',
    'left-partright-part', 'left-part right-part', 'right-parttail-part', 'right-part tail-part',
  ]) {
    await search(query);
    assert.deepEqual(await visibleIds(), [], query);
  }
  // A placeholder-looking value is searchable when it is actually supplied.
  await cdp.evaluate(`dashboard.setState({executions:[{id:'literal',command_id:'Root execution',error_code:'No error code recorded'}]})`);
  await search('Root execution');
  assert.deepEqual(await visibleIds(), ['literal']);
  await search('No error code recorded');
  assert.deepEqual(await visibleIds(), ['literal']);
});

test('combines identity search with all three filters and clears them in supplied order', async () => {
  await search('shared-revision-v7');
  await selectOption('Execution status', 'Finished');
  assert.deepEqual(await visibleIds(), ['root-row','child-row']);
  await selectOption('Exact execution status', 'failed');
  assert.deepEqual(await visibleIds(), ['child-row']);
  await selectOption('Exact dispatch observation', 'Unknown');
  assert.deepEqual(await visibleIds(), []);
  await selectOption('Exact dispatch observation', 'observed');
  assert.deepEqual(await visibleIds(), ['child-row']);
  await selectOption('Execution status', 'Active');
  assert.deepEqual(await visibleIds(), []);
  await clearFilters();
  assert.deepEqual(await visibleIds(), ['root-row','child-row','decoy-row']);
  assert.deepEqual(await cdp.evaluate(`[
    (${control('Search executions')}).value, (${control('Execution status')}).value,
    (${control('Exact execution status')}).value, (${control('Exact dispatch observation')}).value,
    document.activeElement === (${control('Search executions')}),
  ]`), ['', 'all', '', '', true]);
});

test('adopts copied identity strings atomically and retains query, disclosure and focus on reorder', async () => {
  await clickElement(`document.querySelector('[data-execution-id="child-row"] summary')`);
  await search('shared-revision-v7');
  await clickElement(`document.querySelector('[data-execution-id="child-row"] summary')`);
  await key('Enter', 13); // Reopen while keeping focus on the summary.
  await cdp.evaluate(`window.savedSummary = document.activeElement;
    window.savedDetails = savedSummary.parentElement;
    window.beforeMutation = JSON.stringify(fixture);
    fixture.executions[0].command_id = 'replacement-command';
    fixture.executions[0].target.node.object = 'replacement-node';
    fixture.executions[0].definition.revision = 'replacement-revision';
    fixture.executions[1].parent.execution.object = 'replacement-parent';
    fixture.executions[1].error_code = 'replacement-error';`);
  for (const [query, ids] of [
    ['command-A17', ['root-row']], ['root-node-N1', ['root-row']],
    ['shared-revision-v7', ['root-row','child-row']], ['parent-run-H2', ['child-row']],
    ['child-error-E1', ['child-row']], ['replacement-', []],
  ]) {
    await search(query);
    assert.deepEqual(await visibleIds(), ids, query);
  }
  await search('shared-revision-v7');
  await cdp.evaluate(`savedSummary.focus(); window.savedQuery = document.querySelector('input').value;`);
  assert.equal(await cdp.evaluate(`(() => {
    try { dashboard.setState({executions:[{id:'child-row',definition:{revision:'poison'}},{id:'child-row'}]}); return false; }
    catch (error) { return error instanceof TypeError; }
  })()`), true);
  assert.deepEqual(await visibleIds(), ['root-row','child-row']);
  assert.deepEqual(await cdp.evaluate(`[document.querySelector('input').value, savedDetails.open, document.activeElement === savedSummary]`),
    ['shared-revision-v7',true,true]);
  await cdp.evaluate(`window.reordered = JSON.parse(beforeMutation); reordered.executions.reverse();
    for (const row of reordered.executions) Object.freeze(row);
    Object.freeze(reordered.executions); Object.freeze(reordered); dashboard.setState(reordered);`);
  assert.deepEqual(await visibleIds(), ['child-row','root-row']);
  assert.deepEqual(await cdp.evaluate(`[
    document.querySelector('input').value, savedDetails.open,
    savedSummary === document.querySelector('[data-execution-id="child-row"] summary'),
    document.activeElement === savedSummary,
  ]`), ['shared-revision-v7',true,true,true]);
  await cdp.evaluate('dashboard.setState(fixture)');
  assert.deepEqual(await visibleIds(), ['child-row'], 'Adopting the replaced revision removes the old match.');
  for (const query of ['command-A17','root-node-N1','parent-run-H2','child-error-E1']) {
    await search(query);
    assert.deepEqual(await visibleIds(), [], query);
  }
  await search('replacement-revision');
  assert.deepEqual(await visibleIds(), ['root-row']);
  await clearFilters();
  assert.deepEqual(await visibleIds(), ['root-row','child-row','decoy-row']);
});

test('keeps mounts independent and removes search listeners and timers on destroy', async () => {
  await cdp.evaluate(`window.firstRoot = document.querySelector('.plaina-dashboard');
    window.otherContainer = document.createElement('div'); document.querySelector('main').append(otherContainer);
    window.other = makeDashboard(otherContainer);`);
  await search('command-A17', 'firstRoot');
  await search('parent-run-H2', 'otherContainer');
  assert.deepEqual(await visibleIds('firstRoot'), ['root-row']);
  assert.deepEqual(await visibleIds('otherContainer'), ['child-row']);
  await cdp.evaluate(`dashboard.setState({executions:[fixture.executions[2]]});`);
  assert.deepEqual(await visibleIds('firstRoot'), []);
  assert.deepEqual(await visibleIds('otherContainer'), ['child-row']);
  assert.equal(await cdp.evaluate('timers.size'), 2);
  await cdp.evaluate(`window.oldResult = firstRoot.querySelector('[role=status]').textContent;
    dashboard.destroy(); dashboard.destroy(); document.querySelector('main').prepend(firstRoot);
    dashboard.setState(fixture);`);
  assert.equal(await cdp.evaluate('timers.size'), 1);
  await search('command-C38', 'firstRoot');
  await clearFilters('firstRoot');
  assert.deepEqual(await cdp.evaluate(`[
    firstRoot.querySelector('input').value, firstRoot.querySelector('[role=status]').textContent === oldResult,
  ]`), ['command-C38',true], 'Retained controls cannot reactivate disposed listeners.');
  assert.deepEqual(await visibleIds('otherContainer'), ['child-row']);
  await cdp.evaluate('other.destroy(); window.callsAfterDestroy = clockCalls;');
  await delay(1100);
  assert.deepEqual(await cdp.evaluate('[timers.size, clockCalls === callsAfterDestroy]'), [0,true]);
});
