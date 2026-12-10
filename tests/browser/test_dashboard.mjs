import assert from 'node:assert/strict';
import { after, before, beforeEach, test } from 'node:test';
import { createServer } from 'node:http';
import { spawn } from 'node:child_process';
import { access, mkdtemp, readFile, rm } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { once } from 'node:events';
import { fileURLToPath } from 'node:url';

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

class CDP {
  constructor(socket) {
    this.socket = socket;
    this.sequence = 0;
    this.pending = new Map();
    socket.addEventListener('message', event => {
      const value = JSON.parse(event.data);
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

before(async () => {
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
      response.end(`<!doctype html><meta charset="utf-8"><link rel="stylesheet" href="${installedAssets ? './dashboard.css' : styleURL}"><title>Execution dashboard fixture</title><main></main>`);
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
  await cdp.call('Emulation.setDeviceMetricsOverride', { width: 1000, height: 1000, deviceScaleFactor: 1, mobile: false });
});

after(async () => {
  try {
    if (cdp) {
      // Closing the browser may close the socket before its acknowledgement.
      await cdp.call('Browser.close').catch(error => {
        if (!/connection closed/i.test(error.message)) throw error;
      });
      await until(() => browser.exitCode !== null, 'Headless browser did not exit.');
      await browserExited;
    } else if (browser && browser.exitCode === null) {
      browser.kill();
      await browserExited;
    }
  } finally {
    if (server) await new Promise(resolve => server.close(resolve));
    if (profile) await rm(profile, { recursive: true, force: true, maxRetries: 10, retryDelay: 100 });
  }
  assert.deepEqual(browserErrors, [], 'No uncaught browser exceptions');
});

beforeEach(async () => {
  await cdp.call('Page.navigate', { url: `${origin}/` });
  await until(() => cdp.evaluate(`location.origin === ${JSON.stringify(origin)} && document.readyState === 'complete'`), 'Fixture failed to load.');
  await cdp.evaluate(`(async () => {
    const { mountDashboard } = await import(${JSON.stringify(moduleURL)});
    window.mountDashboard = mountDashboard;
    window.clock = 10000;
    window.clockCalls = 0;
    window.effects = [];
    window.fetch = (...args) => { effects.push(args); throw Error('Unexpected fetch'); };
    const interval = window.setInterval.bind(window);
    const clear = window.clearInterval.bind(window);
    window.timers = new Set();
    window.setInterval = (...args) => { const id = interval(...args); timers.add(id); return id; };
    window.clearInterval = id => { timers.delete(id); clear(id); };
    window.fixture = {executions: [
      {id:'queue', label:'Export archive', status:'queued', receipt:{disposition:'accepted'}, dispatch:'not_dispatched'},
      {id:'run', label:'Read release notes', status:'running', receipt:{disposition:'accepted'}, dispatch:'unknown', startedAt:1000, usage:{bytes:128}},
      {id:'done', label:'Compose summary', status:'succeeded', receipt:{disposition:'accepted'}, dispatch:'observed', startedAt:1000, finishedAt:3250, usage:{inputTokens:12, outputTokens:0}},
      {id:'fail', label:'Write report', status:'failed', startedAt:2000, finishedAt:2000},
      {id:'unknown', label:'Unobserved operation', status:'unknown'},
    ]};
    window.makeDashboard = (container = document.querySelector('main'), state = fixture) => mountDashboard({
      container, state, now: () => { clockCalls++; return clock; },
      onChange: () => effects.push('change'), onRun: () => effects.push('run'),
      onSubmit: () => effects.push('submit'),
    });
    window.dashboard = makeDashboard();
  })()`);
});

async function click(selector) {
  const point = await cdp.evaluate(`(() => {
    const element = document.querySelector(${JSON.stringify(selector)});
    element.scrollIntoView({block:'center'});
    const box = element.getBoundingClientRect();
    return {x:box.x + box.width / 2, y:box.y + box.height / 2};
  })()`);
  await cdp.call('Input.dispatchMouseEvent', { type:'mousePressed', ...point, button:'left', clickCount:1 });
  await cdp.call('Input.dispatchMouseEvent', { type:'mouseReleased', ...point, button:'left', clickCount:1 });
}

async function key(key, code, modifiers = 0) {
  await cdp.call('Input.dispatchKeyEvent', { type:'keyDown', key, windowsVirtualKeyCode:code, modifiers });
  await cdp.call('Input.dispatchKeyEvent', { type:'keyUp', key, windowsVirtualKeyCode:code, modifiers });
}

async function search(text) {
  await click('input[type=search]');
  await key('a', 65, process.platform === 'darwin' ? 4 : 2);
  await cdp.call('Input.insertText', { text });
}

const visibleIds = () => cdp.evaluate(`Array.from(document.querySelectorAll('tbody tr:not([hidden])'), row => row.dataset.executionId)`);
const cells = id => cdp.evaluate(`Array.from(document.querySelector('[data-execution-id="${id}"]').cells, cell => cell.textContent)`);

test('renders real execution status, counts and elapsed cells with the packaged stylesheet', async () => {
  assert.deepEqual(await cdp.evaluate(`Array.from(document.querySelectorAll('dd'), cell => cell.textContent)`), ['5','1','1','2','1']);
  assert.deepEqual(await cdp.evaluate(`Array.from(document.querySelectorAll('thead th'), cell => [cell.textContent, cell.scope])`), [
    ['Execution', 'col'], ['Status', 'col'], ['Local receipt', 'col'], ['Dispatch', 'col'], ['Elapsed', 'col'], ['Usage', 'col'],
  ]);
  assert.deepEqual(await cells('run'), ['Read release notesrun', 'running', 'accepted', 'unknown', '9 s', 'bytes: 128']);
  assert.deepEqual(await cells('done'), ['Compose summarydone', 'succeeded', 'accepted', 'observed', '2 s', 'inputTokens: 12; outputTokens: 0']);
  assert.equal((await cells('fail'))[4], '0 ms');
  assert.equal((await cells('queue'))[4], 'Unknown');
  assert.equal(await cdp.evaluate(`getComputedStyle(document.querySelector('.plaina-dashboard')).display`), 'grid');
  assert.equal(await cdp.evaluate(`document.querySelector('caption').textContent`), 'Execution telemetry from the supplied snapshot');
  assert.deepEqual(await cdp.evaluate('effects'), []);
});

test('keeps execution status, local receipt and dispatch observations separate', async () => {
  await cdp.evaluate(`dashboard.setState({executions:[
    {id:'interrupted',status:'interrupted',receipt:{disposition:'accepted'},dispatch:'unknown'},
    {id:'succeeded',status:'succeeded',receipt:{disposition:'accepted'},dispatch:'observed'},
    {id:'accepted',status:'accepted',receipt:{disposition:'accepted'},dispatch:'not_dispatched'},
    {id:'independent',status:'running',receipt:{disposition:'succeeded'},dispatch:'accepted'},
  ]})`);
  assert.deepEqual((await cells('interrupted')).slice(1, 4), ['interrupted', 'accepted', 'unknown']);
  assert.deepEqual((await cells('succeeded')).slice(1, 4), ['succeeded', 'accepted', 'observed']);
  assert.deepEqual((await cells('accepted')).slice(1, 4), ['accepted', 'accepted', 'not_dispatched']);
  assert.deepEqual((await cells('independent')).slice(1, 4), ['running', 'succeeded', 'accepted']);
  assert.deepEqual(await cdp.evaluate(`Array.from(document.querySelectorAll('dd'), cell => cell.textContent)`), ['4','1','1','2','0']);
  await click('select');
  await key('Home', 36);
  await key('ArrowDown', 40);
  await key('Enter', 13);
  assert.deepEqual(await visibleIds(), ['accepted']);
  await click('select');
  await key('ArrowDown', 40);
  await key('Enter', 13);
  assert.deepEqual(await visibleIds(), ['independent']);
  await click('select');
  await key('ArrowDown', 40);
  await key('Enter', 13);
  assert.deepEqual(await visibleIds(), ['interrupted', 'succeeded']);
  assert.deepEqual(await cdp.evaluate('effects'), []);
});

test('distinguishes absent and malformed receipts from an explicitly unrecorded receipt', async () => {
  const observations = [
    [{id:'absent'}, 'Unknown', 'Unknown'],
    [{id:'unrecorded',receipt:null,dispatch:'observed'}, 'No receipt recorded', 'observed'],
    [{id:'rejected',receipt:{disposition:'rejected'}}, 'rejected', 'Unknown'],
    [{id:'absentDispatch',receipt:{disposition:'accepted'}}, 'accepted', 'Unknown'],
    [{id:'literal',receipt:{disposition:' accepted '},dispatch:' not_dispatched '}, ' accepted ', ' not_dispatched '],
    ...['accepted', 7, true, []].map((receipt, index) => [{id:'receipt'+index,receipt}, 'Unknown', 'Unknown']),
    ...[undefined, null, '', 7, true, [], {}].map((disposition, index) => [
      {id:'disposition'+index,receipt:{disposition},dispatch:'unknown'}, 'Unknown', 'unknown',
    ]),
    ...[null, '', 7, true, [], {}].map((dispatch, index) => [
      {id:'dispatch'+index,receipt:{disposition:'accepted'},dispatch}, 'accepted', 'Unknown',
    ]),
  ];
  await cdp.evaluate(`dashboard.setState({executions:${JSON.stringify(observations.map(([row]) => ({status:'failed', ...row})))}})`);
  for (const [row, receipt, dispatch] of observations) {
    assert.deepEqual((await cells(row.id)).slice(1, 4), ['failed', receipt, dispatch], row.id);
  }
  assert.deepEqual(await cdp.evaluate('effects'), []);
});

test('distinguishes missing, invalid and explicit zero usage without inventing totals', async () => {
  await cdp.evaluate(`dashboard.setState({executions:[
    {id:'absent'}, {id:'null',usage:null}, {id:'empty',usage:{}},
    {id:'partial',usage:{tokens:null,costUsd:0,inputTokens:5}},
    {id:'invalid',usage:{tokens:'23',nested:{value:4},negative:-2,flag:false}},
  ]})`);
  for (const id of ['absent', 'null', 'empty']) assert.deepEqual((await cells(id)).slice(1), ['Unknown','Unknown','Unknown','Unknown','Unknown']);
  assert.equal((await cells('partial'))[5], 'tokens: Unknown; costUsd: 0; inputTokens: 5');
  assert.equal((await cells('invalid'))[5], 'tokens: Unknown; nested: Unknown; negative: Unknown; flag: Unknown');
  assert.deepEqual(await cdp.evaluate(`Array.from(document.querySelectorAll('dd'), cell => cell.textContent)`), ['5','0','0','0','5']);
});

test('uses timestamp units and explicit timezone offsets and keeps unobserved durations unknown', async () => {
  await cdp.evaluate(`dashboard.setState({executions:[
    {id:'iso',status:'succeeded',startedAt:'2026-01-01T01:00:00+01:00',finishedAt:'2026-01-01T01:01:02Z'},
    {id:'fraction',status:'succeeded',startedAt:1000,finishedAt:1250},
    {id:'missing',status:'failed',startedAt:1000},
    {id:'reverse',status:'succeeded',startedAt:2000,finishedAt:1000},
    {id:'invalid',status:'running',startedAt:'not a date'},
    {id:'local',status:'running',startedAt:'2026-01-01T00:00:00'},
    {id:'future',status:'running',startedAt:20000},
    {id:'badFinish',status:'running',startedAt:1000,finishedAt:'invalid'},
    {id:'numericString',status:'running',startedAt:'1000'},
    {id:'noStart',status:'succeeded',finishedAt:1000},
    {id:'calendar',status:'succeeded',startedAt:'2026-02-30T00:00:00Z',finishedAt:'2026-03-02T00:01:00Z'},
    {id:'midnight',status:'succeeded',startedAt:'2026-01-01T24:00:00Z',finishedAt:'2026-01-02T00:01:00Z'},
    {id:'leap',status:'succeeded',startedAt:'2024-02-29T00:00:00Z',finishedAt:'2024-02-29T00:01:00Z'},
  ]})`);
  assert.equal((await cells('iso'))[4], '1 h 1 m 2 s');
  assert.equal((await cells('fraction'))[4], '250 ms');
  assert.equal((await cells('leap'))[4], '1 m 0 s');
  for (const id of ['missing','reverse','invalid','local','future','badFinish','numericString','noStart','calendar','midnight']) {
    assert.equal((await cells(id))[4], 'Unknown', id);
  }
});

test('filters with real search and keyboard status input, combines filters and clears them', async () => {
  await search('REPORT');
  assert.deepEqual(await visibleIds(), ['fail']);
  await search('');
  await click('select');
  await key('Home', 36);
  await key('ArrowDown', 40);
  await key('ArrowDown', 40);
  await key('Enter', 13);
  assert.equal(await cdp.evaluate(`document.querySelector('select').value`), 'active');
  assert.deepEqual(await visibleIds(), ['run']);
  await search('summary');
  assert.deepEqual(await visibleIds(), []);
  assert.equal(await cdp.evaluate(`document.querySelector('[role=status]').textContent`), 'Showing 0 of 5 executions');
  assert.equal(await cdp.evaluate(`document.querySelector('.plaina-dashboard > p:last-child').textContent`), 'No executions match the filters.');
  assert.deepEqual(await cdp.evaluate(`Array.from(document.querySelectorAll('dd'), cell => cell.textContent)`), ['5','1','1','2','1']);
  await click('button');
  assert.equal(await cdp.evaluate(`document.activeElement === document.querySelector('input')`), true);
  assert.deepEqual(await visibleIds(), ['queue','run','done','fail','unknown']);
  await search('unknown');
  assert.deepEqual(await visibleIds(), ['unknown']);
  await click('button');
  await click('select');
  await key('Home', 36);
  await key('ArrowDown', 40);
  await key('Enter', 13);
  await cdp.evaluate(`fixture.executions[0].status = 'running'; dashboard.setState(fixture)`);
  assert.equal(await cdp.evaluate(`document.querySelector('select').value`), 'queued');
  assert.deepEqual(await visibleIds(), [], 'An execution leaving the selected group disappears without resetting the filter.');
  assert.deepEqual(await cdp.evaluate('effects'), []);
});

test('refresh retains filters, focus, caret and existing row identity while updating observations', async () => {
  await search('Read');
  await cdp.evaluate(`window.savedRow = document.querySelector('[data-execution-id=run]');
    window.savedInput = document.querySelector('input');
    window.caret = savedInput.selectionStart;
    fixture.executions[1].status = 'succeeded';
    fixture.executions[1].dispatch = 'observed';
    fixture.executions[1].finishedAt = 6000;
    fixture.executions.reverse();
    dashboard.setState(fixture);`);
  assert.deepEqual(await cdp.evaluate(`[
    savedRow === document.querySelector('[data-execution-id=run]'),
    savedInput === document.activeElement, savedInput.value, savedInput.selectionStart === caret,
    ...Array.from(savedRow.cells).slice(1, 5).map(cell => cell.textContent),
  ]`), [true,true,'Read',true,'succeeded','accepted','observed','5 s']);
  assert.deepEqual(await visibleIds(), ['run']);
  await cdp.evaluate(`fixture.executions = fixture.executions.filter(row => row.id !== 'run'); dashboard.setState(fixture)`);
  assert.equal(await cdp.evaluate('savedRow.isConnected'), false);
  assert.deepEqual(await visibleIds(), []);
});

test('refresh preserves filters, focus, row identity and scroll while receipt and dispatch evidence changes', async () => {
  await cdp.evaluate(`window.many = {executions:Array.from({length:80}, (_,index) => ({
    id:'row'+index,status:'interrupted',receipt:{disposition:'unknown'},dispatch:'unknown',
  }))}; dashboard.setState(many);`);
  await click('select');
  await key('Home', 36);
  for (let index = 0; index < 3; index++) await key('ArrowDown', 40);
  await key('Enter', 13);
  await search('ROW');
  await cdp.evaluate(`window.savedFocus = document.activeElement;
    window.scrollBox = document.querySelector('.plaina-dashboard-table');
    scrollBox.querySelector('table').style.minWidth = '1400px';
    scrollBox.scrollTop = 700;
    scrollBox.scrollLeft = 150;
    window.savedTop = scrollBox.scrollTop;
    window.savedLeft = scrollBox.scrollLeft;
    window.savedRow = document.querySelector('[data-execution-id=row30]');
    many.executions[30].receipt.disposition = 'accepted';
    many.executions[30].dispatch = 'observed';
    many.executions.push({id:'row-arrival',status:'interrupted',receipt:null,dispatch:'not_dispatched'});
    dashboard.setState(many);`);
  assert.deepEqual(await cdp.evaluate(`[
    scrollBox.scrollTop === savedTop, savedTop > 0, scrollBox.scrollLeft === savedLeft, savedLeft > 0,
    savedRow === document.querySelector('[data-execution-id=row30]'),
    savedFocus === document.activeElement, document.querySelector('input').value, document.querySelector('select').value,
    document.querySelector('tbody').lastChild.dataset.executionId,
  ]`), [true,true,true,true,true,true,'ROW','finished','row-arrival']);
  assert.deepEqual((await cells('row30')).slice(1, 4), ['interrupted', 'accepted', 'observed']);
  assert.equal((await visibleIds()).length, 81);
  assert.deepEqual(await cdp.evaluate('effects'), []);
});

test('ticks active elapsed time with a real browser interval and disposes owned resources', async () => {
  await cdp.evaluate('clock = 66000');
  await until(async () => (await cells('run'))[4] === '1 m 5 s', 'Active elapsed time did not advance.');
  assert.equal((await cells('done'))[4], '2 s', 'Finished duration remains fixed.');
  assert.equal(await cdp.evaluate('timers.size'), 1);
  await cdp.evaluate(`window.oldRoot = document.querySelector('.plaina-dashboard');
    window.oldSearch = oldRoot.querySelector('input');
    window.callsBeforeDestroy = clockCalls;
    dashboard.destroy(); dashboard.destroy();
    oldSearch.value = 'stale'; oldSearch.dispatchEvent(new Event('input'));
    dashboard.setState(fixture);`);
  assert.deepEqual(await cdp.evaluate('[timers.size, oldRoot.isConnected, clockCalls === callsBeforeDestroy]'), [0,false,true]);
});

test('renders hostile identity, status, receipt, dispatch and usage strings literally without effects', async () => {
  const hostile = '<img src="/unexpected" onerror="window.injected=true"><script>window.injected=true</script>';
  await cdp.evaluate(`dashboard.setState({executions:[{id:${JSON.stringify(hostile)},label:${JSON.stringify(hostile)},
    status:${JSON.stringify(hostile)},receipt:{disposition:${JSON.stringify(hostile)}},
    dispatch:${JSON.stringify(hostile)},usage:{[${JSON.stringify(hostile)}]:7}}]})`);
  assert.deepEqual(await cdp.evaluate(`[
    ...Array.from(document.querySelector('tbody tr').cells, cell => cell.textContent),
    document.querySelectorAll('main img, main script').length, window.injected === undefined,
  ]`), [hostile,hostile,hostile,hostile,'Unknown',`${hostile}: 7`,0,true]);
  await search('<img');
  assert.equal((await visibleIds()).length, 1);
  assert.deepEqual(await cdp.evaluate('effects'), []);
});

test('snapshots caller data, accepts frozen state, and rejects invalid refresh atomically', async () => {
  await cdp.evaluate(`Object.freeze(fixture.executions[1].usage);
    for (const row of fixture.executions) if (row.receipt) Object.freeze(row.receipt);
    for (const row of fixture.executions) Object.freeze(row);
    Object.freeze(fixture.executions); Object.freeze(fixture);
    dashboard.setState(fixture);`);
  assert.deepEqual(await cells('run'), ['Read release notesrun','running','accepted','unknown','9 s','bytes: 128']);
  await cdp.evaluate(`window.mutable = {executions:[{id:'copy',status:'running',receipt:{disposition:'accepted'},dispatch:'unknown',startedAt:1000,usage:{bytes:8}}]};
    dashboard.setState(mutable);
    mutable.executions[0].usage.bytes = 99;
    mutable.executions[0].receipt.disposition = 'rejected';
    mutable.executions[0].dispatch = 'observed';
    mutable.executions[0].label = 'unpublished';
    mutable.executions[0].startedAt = 9999;`);
  await search('copy');
  assert.deepEqual(await cells('copy'), ['copy','running','accepted','unknown','9 s','bytes: 8']);
  assert.deepEqual(await cdp.evaluate(`(() => {
    const bad = [null, {}, {executions:[{id:''}]}, {executions:[
      {id:'copy',status:'succeeded',receipt:{disposition:'unpublished'},dispatch:'not_dispatched'}, {id:'copy'},
    ]}];
    return bad.map(state => {try {dashboard.setState(state); return false;} catch(error) {return error instanceof TypeError;}});
  })()`), [true,true,true,true]);
  assert.deepEqual(await visibleIds(), ['copy']);
  assert.deepEqual(await cells('copy'), ['copy','running','accepted','unknown','9 s','bytes: 8']);
  await cdp.evaluate('dashboard.setState(mutable)');
  assert.deepEqual(await cells('copy'), ['unpublishedcopy','running','rejected','observed','1 ms','bytes: 99']);
  assert.deepEqual(await cdp.evaluate('effects'), []);
});

test('mounts independent instances, preserves host DOM, and presents a useful empty state', async () => {
  await cdp.evaluate(`window.marker = document.createElement('p'); marker.textContent='Host content';
    document.querySelector('main').append(marker);
    window.otherContainer = document.createElement('div'); document.querySelector('main').append(otherContainer);
    window.other = makeDashboard(otherContainer, {executions:[]});`);
  assert.equal(await cdp.evaluate(`otherContainer.querySelector('tbody').rows.length`), 0);
  assert.equal(await cdp.evaluate(`otherContainer.querySelector('p:last-child').textContent`), 'No executions yet.');
  assert.equal(await cdp.evaluate('timers.size'), 2);
  await search('archive');
  assert.equal(await cdp.evaluate(`otherContainer.querySelector('input').value`), '');
  await cdp.evaluate('dashboard.destroy()');
  assert.deepEqual(await cdp.evaluate('[marker.isConnected, otherContainer.childElementCount, timers.size]'), [true,1,1]);
  await cdp.evaluate(`other.setState({executions:[{id:'independent',status:'accepted'}]})`);
  assert.deepEqual(await visibleIds(), ['independent']);
  await cdp.evaluate('other.destroy()');
  assert.deepEqual(await cdp.evaluate('[marker.isConnected, otherContainer.childElementCount, timers.size]'), [true,0,0]);
});
