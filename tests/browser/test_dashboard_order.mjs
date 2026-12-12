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
      response.end(`<!doctype html><meta charset="utf-8"><link rel="stylesheet" href="${installedAssets ? './dashboard.css' : styleURL}"><link rel="icon" href="data:,"><title>Execution order fixture</title><main></main>`);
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


// Deliberately unrelated labels, finishes, receipts and dispatch observations.
const supplied = { executions: [
  { id:'late', label:'A', startedAt:3000, finishedAt:4000, status:'failed', dispatch:'observed', command_id:'shared [x].*' },
  { id:'unknown', label:'B', status:'running', dispatch:'unknown', command_id:'shared [x].*' },
  { id:'early', label:'Z', startedAt:1000, finishedAt:9000, status:'failed', dispatch:'observed', command_id:'shared [x].*' },
  { id:'tie', label:'C', startedAt:1000, status:'succeeded', dispatch:'observed', command_id:'shared [x].*' },
  { id:'invalid', label:'D', startedAt:'1000', status:'queued', dispatch:'not_dispatched' },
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
    window.clockCalls = 0; window.clock = 10000;
    window.fixture = ${JSON.stringify(supplied)};
    window.makeDashboard = (container = document.querySelector('main'), state = fixture) => mountDashboard({
      container, state, now: () => { clockCalls++; return clock; },
      onChange: () => effects.push('change'), onRun: () => effects.push('run'),
      onSubmit: () => effects.push('submit'), onSave: () => effects.push('save'),
    });
    window.dashboard = makeDashboard();
  })()`);
  networkRequests.length = 0;
});

afterEach(async () => {
  assert.deepEqual(await cdp.evaluate('effects'), [], 'Inspection never calls host submission hooks.');
  assert.deepEqual(networkRequests, [], 'Order interactions and refresh never issue network requests.');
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

const orderText = (scope = 'document') => cdp.evaluate(`(${control('Execution order', scope)}).selectedOptions[0].textContent`);
const orderBy = (text, scope) => selectOption('Execution order', text, scope);

test('selects stable chronological orders with pointer and Tab/arrow/Enter and restores supplied order', async () => {
  assert.equal(await orderText(), 'Supplied order');
  assert.deepEqual(await visibleIds(), ['late','unknown','early','tie','invalid']);
  await orderBy('Started oldest first');
  assert.deepEqual(await visibleIds(), ['early','tie','late','unknown','invalid']);
  await orderBy('Started newest first');
  assert.deepEqual(await visibleIds(), ['late','early','tie','unknown','invalid']);
  await orderBy('Supplied order');
  assert.deepEqual(await visibleIds(), ['late','unknown','early','tie','invalid']);

  // Clear focuses Search; reach the visibly labeled native order select using Tab.
  await clearFilters();
  for (let index = 0; index < 5; index++) await key('Tab', 9);
  assert.equal(await cdp.evaluate(`document.activeElement === (${control('Execution order')})`), true);
  await key(' ', 32);
  await key('Home', 36);
  await key('ArrowDown', 40);
  await key('Enter', 13);
  assert.equal(await orderText(), 'Started oldest first');
  assert.deepEqual(await visibleIds(), ['early','tie','late','unknown','invalid']);
  assert.equal(await cdp.evaluate(`document.activeElement === (${control('Execution order')})`), true);
});

test('compares valid starts by instant, preserves zero and leaves invalid starts last in supplied order', async () => {
  await cdp.evaluate(`dashboard.setState({executions:[
    {id:'zulu',startedAt:'2026-12-09T10:00:00Z',finishedAt:0,label:'Z'},
    {id:'local',startedAt:'2026-12-09T09:00:00'},
    {id:'offset',startedAt:'2026-12-09T05:00:00-05:00',label:'A'},
    {id:'epoch',startedAt:1000,finishedAt:999999},
    {id:'numeric-string',startedAt:'1000'},
    {id:'zero',startedAt:0,status:'running'},
    {id:'impossible',startedAt:'2026-02-30T00:00:00Z'},
    {id:'leap',startedAt:'2024-02-29T00:00:00+00:00'},
    {id:'nan',startedAt:NaN},{id:'infinite',startedAt:Infinity},
    {id:'negative-infinite',startedAt:-Infinity},{id:'null',startedAt:null},
    {id:'missing'},{id:'non-leap',startedAt:'1900-02-29T00:00:00Z'},
    {id:'date-only',startedAt:'2026-12-01'},{id:'out-of-range',startedAt:8.65e15},
  ]})`);
  await orderBy('Started oldest first');
  assert.deepEqual(await visibleIds(), ['zero','epoch','leap','zulu','offset','local','numeric-string',
    'impossible','nan','infinite','negative-infinite','null','missing','non-leap','date-only','out-of-range']);
  await orderBy('Started newest first');
  assert.deepEqual(await visibleIds(), ['zulu','offset','leap','epoch','zero','local','numeric-string',
    'impossible','nan','infinite','negative-infinite','null','missing','non-leap','date-only','out-of-range']);
  await cdp.evaluate('clock = -1000');
  await until(() => cdp.evaluate(`document.querySelector('[data-execution-id="zero"]').children[4].textContent === 'Unknown'`),
    'The real elapsed interval did not observe the changed clock.');
  assert.deepEqual(await visibleIds(), ['zulu','offset','leap','epoch','zero','local','numeric-string',
    'impossible','nan','infinite','negative-infinite','null','missing','non-leap','date-only','out-of-range']);
});

test('composes literal identity search and all predicates while Clear filters retains order', async () => {
  await orderBy('Started oldest first');
  await search('[x].*');
  assert.deepEqual(await visibleIds(), ['early','tie','late','unknown']);
  await selectOption('Execution status', 'Finished');
  assert.deepEqual(await visibleIds(), ['early','tie','late']);
  await selectOption('Exact execution status', 'failed');
  assert.deepEqual(await visibleIds(), ['early','late']);
  await selectOption('Exact dispatch observation', 'observed');
  assert.deepEqual(await visibleIds(), ['early','late']);
  await orderBy('Started newest first');
  assert.deepEqual(await visibleIds(), ['late','early']);
  assert.deepEqual(await cdp.evaluate(`[
    ...Array.from(document.querySelectorAll('dd'), node => node.textContent),
    document.querySelector('[role=status]').textContent,
  ]`), ['5','1','1','3','0','Showing 2 of 5 executions']);
  await selectOption('Exact dispatch observation', 'Unknown');
  assert.deepEqual(await visibleIds(), []);
  assert.equal(await cdp.evaluate(`document.querySelector('[role=status]').textContent`), 'Showing 0 of 5 executions');
  await orderBy('Started oldest first');
  await clearFilters();
  assert.equal(await orderText(), 'Started oldest first');
  assert.deepEqual(await visibleIds(), ['early','tie','late','unknown','invalid']);
  assert.equal(await cdp.evaluate(`document.activeElement === (${control('Search executions')})`), true);

  await cdp.evaluate('dashboard.setState({executions:[]})');
  assert.equal(await orderText(), 'Started oldest first');
  assert.deepEqual(await visibleIds(), []);
  await orderBy('Started newest first');
  await cdp.evaluate('dashboard.setState(fixture)');
  assert.deepEqual(await visibleIds(), ['late','early','tie','unknown','invalid']);
});

test('adopts frozen replacements without sorting caller arrays and preserves controls after rejected refresh', async () => {
  await orderBy('Started oldest first');
  await cdp.evaluate(`fixture.executions.reverse(); fixture.executions[4].startedAt = -100;
    fixture.executions.forEach(Object.freeze);
    Object.freeze(fixture.executions); Object.freeze(fixture);`);
  await orderBy('Started newest first');
  assert.deepEqual(await visibleIds(), ['late','early','tie','unknown','invalid'], 'Caller edits stay invisible before adoption.');
  await orderBy('Started oldest first');
  assert.deepEqual(await visibleIds(), ['early','tie','late','unknown','invalid']);
  await cdp.evaluate('dashboard.setState(fixture)');
  assert.equal(await orderText(), 'Started oldest first');
  assert.deepEqual(await visibleIds(), ['late','tie','early','invalid','unknown']);
  await orderBy('Started newest first');
  assert.deepEqual(await visibleIds(), ['tie','early','late','invalid','unknown']);
  await orderBy('Supplied order');
  assert.deepEqual(await visibleIds(), ['invalid','tie','early','unknown','late']);
  assert.deepEqual(await cdp.evaluate('fixture.executions.map(row => row.id)'), ['invalid','tie','early','unknown','late']);
  await orderBy('Started oldest first');
  await search('[x].*');
  await selectOption('Execution status', 'Finished');
  await selectOption('Exact execution status', 'failed');
  await selectOption('Exact dispatch observation', 'observed');
  for (const replacement of ['{executions:[{id:"duplicate"},{id:"duplicate"}]}',
    '{executions:[{id:""}]}', '{executions:null}']) {
    assert.equal(await cdp.evaluate(`(() => {
      try { dashboard.setState(${replacement}); return 'accepted'; }
      catch (error) { return error.name; }
    })()`), 'TypeError');
    assert.deepEqual(await visibleIds(), ['late','early']);
    assert.equal(await orderText(), 'Started oldest first');
    assert.deepEqual(await cdp.evaluate(`[
      (${control('Search executions')}).value, (${control('Execution status')}).value,
      (${control('Exact execution status')}).selectedOptions[0].textContent,
      (${control('Exact dispatch observation')}).selectedOptions[0].textContent,
    ]`), ['[x].*','finished','failed','observed']);
  }
  await orderBy('Started newest first');
  assert.deepEqual(await visibleIds(), ['early','late']);
  await clearFilters();
  assert.deepEqual(await visibleIds(), ['tie','early','late','invalid','unknown']);
});

test('retains row and disclosure DOM, native open state, focus and scroll through chronological refresh', async () => {
  await cdp.evaluate(`window.many = {executions:Array.from({length:30}, (_, index) => ({
    id:'run-' + index, startedAt:(30-index)*1000, command_id:'command-' + index,
  }))}; dashboard.setState(many);
    window.savedRow = document.querySelector('[data-execution-id="run-18"]');
    window.savedDetails = savedRow.querySelector('details');
    window.savedSummary = savedRow.querySelector('summary');`);
  await clickElement('savedSummary');
  assert.equal(await cdp.evaluate('savedDetails.open'), true);
  await orderBy('Started oldest first');
  assert.deepEqual(await cdp.evaluate(`[
    savedRow === document.querySelector('[data-execution-id="run-18"]'),
    savedDetails === savedRow.querySelector('details'), savedDetails.open,
  ]`), [true,true,true]);
  // Real keyboard interaction closes and reopens the retained disclosure.
  await clickElement('savedSummary');
  await key('Enter', 13);
  assert.equal(await cdp.evaluate('savedDetails.open'), true);
  await cdp.evaluate(`window.scroller = document.querySelector('.plaina-dashboard-table');
    scroller.scrollTop = 150; window.savedTop = scroller.scrollTop;
    window.reordered = {executions:many.executions.slice().reverse().map(row =>
      row.id === 'run-18' ? {...row, startedAt:500, command_id:'new evidence'} : row)};
    dashboard.setState(reordered);`);
  assert.deepEqual(await cdp.evaluate(`[
    savedRow === document.querySelector('tbody').firstChild,
    savedSummary === savedRow.querySelector('summary'),
    savedDetails === savedRow.querySelector('details'), savedDetails.open,
    document.activeElement === savedSummary, savedTop > 0, scroller.scrollTop === savedTop,
    savedDetails.textContent.includes('new evidence'),
  ]`), [true,true,true,true,true,true,true,true]);
  await search('no matching identity');
  assert.deepEqual(await visibleIds(), []);
  await clearFilters();
  assert.equal(await cdp.evaluate('savedDetails.open'), true);
  assert.equal((await visibleIds())[0], 'run-18');
});

test('keeps orders independent between mounts and disposes listeners and elapsed timers', async () => {
  await cdp.evaluate(`window.firstRoot = document.querySelector('.plaina-dashboard');
    window.otherContainer = document.createElement('div'); document.querySelector('main').append(otherContainer);
    window.other = makeDashboard(otherContainer);`);
  await orderBy('Started oldest first', 'firstRoot');
  await orderBy('Started newest first', 'otherContainer');
  assert.deepEqual(await visibleIds('firstRoot'), ['early','tie','late','unknown','invalid']);
  assert.deepEqual(await visibleIds('otherContainer'), ['late','early','tie','unknown','invalid']);
  await search('absent', 'firstRoot');
  await clearFilters('firstRoot');
  assert.equal(await orderText('firstRoot'), 'Started oldest first');
  assert.equal(await orderText('otherContainer'), 'Started newest first');
  assert.equal(await cdp.evaluate('timers.size'), 2);
  await cdp.evaluate(`window.oldResult = firstRoot.querySelector('[role=status]').textContent;
    dashboard.destroy(); dashboard.destroy(); document.querySelector('main').prepend(firstRoot);
    dashboard.setState(fixture);`);
  assert.equal(await cdp.evaluate('timers.size'), 1);
  await orderBy('Supplied order', 'firstRoot');
  await search('retained input', 'firstRoot');
  await clearFilters('firstRoot');
  assert.deepEqual(await visibleIds('firstRoot'), ['early','tie','late','unknown','invalid']);
  assert.deepEqual(await cdp.evaluate(`[
    (${control('Search executions', 'firstRoot')}).value,
    firstRoot.querySelector('[role=status]').textContent === oldResult,
  ]`), ['retained input',true]);
  await orderBy('Supplied order', 'otherContainer');
  assert.deepEqual(await visibleIds('otherContainer'), ['late','unknown','early','tie','invalid']);
  await cdp.evaluate('other.destroy(); window.callsAfterDestroy = clockCalls;');
  await delay(1100);
  assert.deepEqual(await cdp.evaluate('[timers.size, clockCalls === callsAfterDestroy]'), [0,true]);
});
