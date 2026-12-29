import assert from 'node:assert/strict';
import { after, before, beforeEach, test } from 'node:test';
import { createServer } from 'node:http';
import { spawn } from 'node:child_process';
import { access, mkdtemp, readFile, rm, writeFile } from 'node:fs/promises';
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

class CDP {
  constructor(socket) {
    this.socket = socket;
    this.sequence = 0;
    this.pending = new Map();
    socket.addEventListener('message', event => {
      const value = JSON.parse(event.data);
      if (value.method === 'Runtime.executionContextCreated' && value.params.context.auxData?.isDefault) {
        this.pageContext = value.params.context;
      }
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
      response.end(`<!doctype html><meta charset="utf-8"><link rel="stylesheet" href="${installedAssets ? './dashboard.css' : styleURL}"><title>Execution dashboard fixture</title><main></main>`);
    } else {
      response.writeHead(404).end();
    }
  });
  server.listen(0, '127.0.0.1');
  await once(server, 'listening');
  origin = `http://127.0.0.1:${server.address().port}`;
  profile = await mkdtemp(join(tmpdir(), 'plaina-dashboard-browser-'));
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

for (const termination of ['normal', 'signal']) {
  test(`shutdown recognizes a real child exiting by ${termination}`, async () => {
    const child = spawn(process.execPath, ['-e',
      "process.stdin.resume(); process.stdin.on('end', () => process.exit(0));"], {
      windowsHide: true, stdio: ['pipe', 'ignore', 'ignore'],
    });
    const exited = once(child, 'exit');
    try {
      await once(child, 'spawn');
      assert.equal(hasExited(child), false, 'A live child must not satisfy shutdown');
      if (termination === 'signal') assert.equal(child.kill('SIGTERM'), true);
      else child.stdin.end();
      await exited;
      assert.equal(child.exitCode, termination === 'normal' ? 0 : null);
      assert.equal(child.signalCode, termination === 'signal' ? 'SIGTERM' : null);
      await until(() => hasExited(child), 'Headless browser did not exit.');
    } finally {
      if (child.exitCode === null && child.signalCode === null) child.kill();
      await exited;
    }
  });
}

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
      onSave: () => effects.push('save'),
    });
    window.dashboard = makeDashboard();
  })()`);
});

// Wrapped labels provide the accessible names of the native controls.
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

const click = selector => clickElement(`document.querySelector(${JSON.stringify(selector)})`);
const clickControl = (name, scope) => clickElement(control(name, scope));

async function key(key, code, modifiers = 0) {
  // Enter's character event is required for native summary activation in Chromium.
  await cdp.call('Input.dispatchKeyEvent', { type:'keyDown', key, windowsVirtualKeyCode:code, modifiers,
    ...(key === 'Enter' ? {text:'\r'} : {}),
  });
  await cdp.call('Input.dispatchKeyEvent', { type:'keyUp', key, windowsVirtualKeyCode:code, modifiers });
}

async function search(text) {
  await clickControl('Search executions');
  await key('a', 65, process.platform === 'darwin' ? 4 : 2);
  await cdp.call('Input.insertText', { text });
}

async function selectOption(name, text, scope) {
  const index = await cdp.evaluate(`Array.from((${control(name, scope)}).options).findIndex(option => option.textContent === ${JSON.stringify(text)})`);
  assert.ok(index >= 0, `Missing ${name} option: ${text}`);
  await clickControl(name, scope);
  await key('Home', 36);
  for (let step = 0; step < index; step++) await key('ArrowDown', 40);
  await key('Enter', 13);
  assert.equal(await cdp.evaluate(`(${control(name, scope)}).selectedOptions[0].textContent`), text);
}

const visibleIds = (scope = 'document') => cdp.evaluate(`Array.from(${scope}.querySelectorAll('tbody tr:not([hidden])'), row => row.dataset.executionId)`);
// Keep asserting the original label and ID independently of the additive disclosure.
const cellText = `cell => cell.tagName === 'TH'
  ? cell.querySelector('span').textContent + cell.querySelector('small').textContent : cell.textContent`;
const cells = id => cdp.evaluate(`Array.from(document.querySelector('[data-execution-id="${id}"]').cells, ${cellText})`);

async function inPage(probe, ...values) {
  const response = await cdp.call('Runtime.callFunctionOn', {
    uniqueContextId:cdp.pageContext.uniqueId, functionDeclaration:probe.toString(),
    arguments:values.map(value => ({value})), awaitPromise:true, returnByValue:true,
  });
  if (response.exceptionDetails) {
    throw new Error(response.exceptionDetails.exception?.description || response.exceptionDetails.text);
  }
  return response.result.value;
}

test('follows a literal placed action across revisions, parent filters and missing pages', async () => {
  const node = {workspace:'Space', object:' Node<A> '};
  const target = {node, port:'Run'};
  const ref = {workspace:'Space', object:'parent'};
  const action = (id, extra) => ({id, label:'Build report', target, status:'succeeded', dispatch:'observed',
    parent:{execution:ref}, ...extra});
  const executions = [
    {id:'root', ref},
    action('original', {definition:{revision:'first'}, startedAt:20}),
    action('replacement', {definition:{revision:'second'}, label:'New provider', startedAt:10,
      parent:{execution:{...ref, object:'other'}}}),
    action('failed', {status:'failed', dispatch:'unknown'}),
    action('other-instance', {target:{...target, node:{...node, object:node.object.trim()}}}),
    action('foreign', {target:{...target, node:{...node, workspace:'space'}}}),
    action('other-port', {target:{node, port:'run'}}),
    action('padded', {target:{node, port:'Run '}}),
    action('missing', {target:null}), action('incomplete', {target:{node:{object:node.object}, port:'Run'}}),
    action('empty', {target:{node, port:''}}), action('malformed', {target:{node, port:['Run']}}),
  ];
  await inPage(rows => {
    dashboard.setState({executions:rows});
    rows[1].target.node.workspace = 'changed';
    rows[1].target.port = 'changed';
  }, executions);
  assert.deepEqual(await inPage(() => Array.from(document.querySelectorAll('tbody button:not([hidden])'))
    .filter(button => button.textContent === 'Same action').map(button => button.closest('tr').dataset.executionId)),
  ['original','replacement','failed','other-instance','foreign','other-port','padded']);
  await click('[data-execution-id=root] button');
  await click('[data-execution-id=original] button:not([hidden])');
  assert.deepEqual(await visibleIds(), ['original','failed']);
  await click('p button');
  await selectOption('Execution order', 'Started oldest first');
  assert.deepEqual(await visibleIds(), ['replacement','original','failed']);
  await selectOption('Execution status', 'Active');
  assert.deepEqual(await visibleIds(), []);
  await selectOption('Execution status', 'Finished');
  await selectOption('Exact execution status', 'succeeded');
  assert.deepEqual(await visibleIds(), ['replacement','original']);
  await selectOption('Exact dispatch observation', 'Unknown');
  assert.deepEqual(await visibleIds(), []);
  await selectOption('Exact dispatch observation', 'observed');
  await search('second');
  assert.deepEqual(await visibleIds(), ['replacement']);
  const refresh = rows => inPage(executions => dashboard.setState({executions}), rows);
  await refresh([executions[2], executions[4]]);
  assert.deepEqual(await visibleIds(), ['replacement']);
  await refresh([]);
  assert.equal(await inPage(() => document.querySelector('p:last-child').textContent),
    'No executions of this action in this supplied page.');
  const impostor = action('original', {target:{node,port:'run'}, definition:{revision:'second'}});
  await refresh([impostor]);
  assert.deepEqual(await visibleIds(), []);
  assert.equal(await inPage(() => document.querySelector('[role=status]').textContent), 'Showing 0 of 1 executions');
  await refresh([impostor, executions[2]]);
  assert.deepEqual(await visibleIds(), ['replacement']);
  await click('p:not([hidden]) button');
  assert.equal(await inPage(() => document.activeElement === document.querySelector('input')), true);
  assert.deepEqual(await visibleIds(), ['replacement','original']);
  await click('[data-execution-id=replacement] button:not([hidden])');
  await refresh(executions);
  await click('.plaina-dashboard-controls button');
  assert.deepEqual(await visibleIds(), ['replacement','original', ...executions.filter(row => !row.startedAt).map(row => row.id)]);
  assert.deepEqual(await inPage(() => effects), []);
});

test('drills into literal direct children and retains the selected Ref, not the row ID', async () => {
  const ref = {workspace:'Space', object:' Run<A> '};
  const child = (id, execution, extra) => ({id, parent:{execution}, ...extra});
  const executions = [
    {id:'root', ref, parent:null},
    child('invoke', ref, {ref:{workspace:'Space',object:'op'}, startedAt:30, status:'succeeded', dispatch:'observed'}),
    child('retain', ref, {startedAt:10, status:'failed', dispatch:'unknown'}),
    child('grandchild', {workspace:'Space',object:'op'}),
    child('foreign', {...ref, workspace:'space'}),
    child('substring', {...ref, object:ref.object + '2'}),
    child('case', {...ref, object:ref.object.toLowerCase()}),
    child('trimmed', {...ref, object:ref.object.trim()}),
    child('incomplete', {object:ref.object}),
    {id:'missing', label:ref.object, ref:{object:'missing'}},
    {id:'other', ref:{workspace:'Space',object:''}, parent:null},
  ];
  await inPage(rows => {
    dashboard.setState({executions:rows});
    rows[0].ref.object = 'mutated';
    rows[1].parent.execution.workspace = 'mutated';
  }, executions);
  assert.deepEqual(await inPage(() => Array.from(document.querySelectorAll('tbody button:not([hidden])'),
    button => [button.closest('tr').dataset.executionId, button.textContent])),
  [['root','Show direct children'],['invoke','Show direct children']]);
  await click('[data-execution-id=root] summary');
  await key('Tab', 9);
  assert.equal(await inPage(() => document.activeElement.textContent), 'Show direct children');
  await key('Enter', 13);
  assert.equal(await inPage(() => document.activeElement.textContent), 'Remove parent filter');
  assert.deepEqual(await visibleIds(), ['invoke','retain']);
  assert.equal(await inPage(() => document.querySelector('p button').parentElement.textContent.includes(' Run<A> ')), true);
  await click('[data-execution-id=invoke] button');
  assert.deepEqual(await visibleIds(), ['grandchild']);
  await click('p button');
  assert.equal(await inPage(() => document.activeElement.closest('tr').dataset.executionId), 'invoke');
  await click('[data-execution-id=root] button');
  await selectOption('Execution order', 'Started oldest first');
  assert.deepEqual(await visibleIds(), ['retain','invoke']);
  await selectOption('Execution status', 'Finished');
  await selectOption('Exact execution status', 'succeeded');
  assert.deepEqual(await visibleIds(), ['invoke']);
  await selectOption('Exact dispatch observation', 'Unknown');
  assert.deepEqual(await visibleIds(), []);
  assert.equal(await inPage(() => document.querySelector('p:last-child').textContent), 'No executions match the filters.');
  await selectOption('Exact dispatch observation', 'observed');
  await search('retain');
  assert.deepEqual(await visibleIds(), []);
  await click('.plaina-dashboard-controls button');
  assert.equal((await visibleIds()).length, executions.length);
  assert.equal(await inPage(() => document.activeElement.type), 'search');

  await click('[data-execution-id=root] button');
  const refresh = rows => inPage(next => dashboard.setState({executions:next}), rows);
  const replacement = {id:'root', ref:{...ref, object:'mutated'}};
  const unrelated = child('replacement', replacement.ref);
  await refresh([replacement, executions[2], unrelated]);
  assert.deepEqual(await visibleIds(), ['retain']);
  await refresh([replacement, unrelated]);
  assert.deepEqual(await visibleIds(), []);
  assert.equal(await inPage(() => document.querySelector('p:last-child').textContent), 'No direct children in this supplied page.');
  await refresh([]);
  await refresh(executions);
  assert.deepEqual(await visibleIds(), ['retain','invoke']);
  await click('p button');
  assert.equal(await inPage(() => document.activeElement === document.querySelector('[data-execution-id=root] button')), true);
  assert.equal((await visibleIds()).length, executions.length);
  await inPage(() => {
    const retainedRoot = document.querySelector('.plaina-dashboard');
    dashboard.destroy();
    document.querySelector('main').append(retainedRoot);
    window.callsBefore = clockCalls;
  });
  await click('[data-execution-id=root] button');
  assert.deepEqual(await inPage(() => [clockCalls === callsBefore, timers.size, effects]), [true,0,[]]);
});

// These captured identities deliberately disagree with labels, status and receipt errors.
const capturedSnapshot = { executions: [
  {id:'root-run', label:'failed run Run', status:'succeeded', command_id:' command-root ',
    target:{node:{workspace:' target-root ',object:'node-root'},port:'run'},
    definition:{ref:{workspace:'definitions-root',object:'definition-root'},revision:' rev-root '},
    parent:null, error_code:null, receipt:{disposition:'rejected',error_code:'receipt_root_error'},
    dispatch:'unknown', startedAt:1000, finishedAt:3250, usage:{bytes:0}},
  {id:'child-run', label:'failed run Run', status:'failed', command_id:'command-child',
    target:{node:{workspace:'target-child',object:'<img src="/unexpected" onerror="window.injected=true">'},port:'Run'},
    definition:{ref:{workspace:'definitions-child',object:'definition-child'},revision:'rev-child'},
    parent:{execution:{workspace:'parent-workspace',object:'parent-execution'},edge:' body ',iteration:0},
    error_code:'invalid_result', receipt:{disposition:'accepted',error_code:'receipt_child_error'},
    dispatch:'observed', startedAt:2000, finishedAt:2000, usage:{outputTokens:4},
    error:{code:'wrong_nested_error',message:'private-error-message',stack:'private-stack'},
    inputs:{text:'private-input'}, outputs:{text:'private-output'}, closure:{text:'private-closure'}},
] };

const rootDetails = [
  ['Command ID',' command-root '], ['Target workspace',' target-root '], ['Target node','node-root'],
  ['Action port','run'], ['Definition workspace','definitions-root'], ['Definition ID','definition-root'],
  ['Definition revision',' rev-root '], ['Parent workspace','Root execution'],
  ['Parent execution','Root execution'], ['Parent edge','Root execution'], ['Parent iteration','Root execution'],
  ['Execution error code','No error code recorded'],
];
const childDetails = [
  ['Command ID','command-child'], ['Target workspace','target-child'],
  ['Target node','<img src="/unexpected" onerror="window.injected=true">'], ['Action port','Run'],
  ['Definition workspace','definitions-child'], ['Definition ID','definition-child'], ['Definition revision','rev-child'],
  ['Parent workspace','parent-workspace'], ['Parent execution','parent-execution'], ['Parent edge',' body '],
  ['Parent iteration','0'], ['Execution error code','invalid_result'],
];
const detailPairs = id => cdp.evaluate(`Array.from(document.querySelector('[data-execution-id="${id}"] details')
  .querySelectorAll('li > strong'), label => [label.textContent, label.nextElementSibling.textContent])`);

async function openReportDashboard(context, url) {
  await cdp.call('Page.navigate', {url});
  await until(() => cdp.pageContext?.origin === new URL(url).origin, 'WorkspaceServer did not open');
  await until(() => inPage(expected => location.href === expected && document.readyState === 'complete'
    && !!document.querySelector('#workspace .plaina-dashboard'), url),
    'WorkspaceServer did not mount the workspace');
  await inPage(() => {
    const module = document.createElement('script');
    module.type = 'module';
    module.textContent = "import * as workbench from '/workbench.js'; window.workbench = workbench;";
    document.head.append(module);
  });
  await until(() => inPage(() => !!window.workbench), 'Workspace API did not load');
  const requests = [];
  const network = [];
  const trackRequests = event => {
    const {method, params} = JSON.parse(event.data);
    if (method === 'Network.requestWillBeSent') {
      requests.push(new URL(params.request.url).pathname);
      network.push({method:params.request.method, url:params.request.url});
    }
  };
  cdp.socket.addEventListener('message', trackRequests);
  context.after(async () => {
    cdp.socket.removeEventListener('message', trackRequests);
    await cdp.call('Network.disable');
    await cdp.call('Page.navigate', {url:'about:blank'});
  });
  await cdp.call('Network.enable');
  const page = await inPage(async () => {
    const {mountWorkspace, createLocalAdapter} = window.workbench;
    const response = await fetch('/api/telemetry');
    if (!response.ok) throw Error('Telemetry HTTP ' + response.status);
    const page = await response.json();
    document.querySelector('#workspace').hidden = true;
    const container = document.createElement('main');
    document.body.prepend(container);
    window.runCalls = 0;
    const adapter = createLocalAdapter(localStorage);
    window.workspaceView = mountWorkspace({container, adapter:{...adapter,
      run(request) { runCalls++; return adapter.run(request); }}});
    window.accepted = {...workspaceView.getState(), executions:page.executions};
    workspaceView.setState(accepted);
    window.panel = container.querySelector('.plaina-dashboard');
    return page;
  });
  return {page, requests, network};
}

if (process.env.PLAINA_WORKFLOW_CASE) test('direct actions of one report', async context => {
  const {url, first, output} = JSON.parse(process.env.PLAINA_WORKFLOW_CASE);
  const {page, requests} = await openReportDashboard(context, url);
  assert.equal(page.executions.length, 6);
  assert.equal(page.next_cursor, null);
  assert.ok(page.executions.some(row => row.parent?.edge === 'invoke'));
  const status = () => inPage(() => panel.querySelector('[role=status]').textContent);
  const totals = () => inPage(() => Array.from(panel.querySelectorAll('dd'), cell => cell.textContent));
  const counts = await totals();
  assert.equal(counts[0], '6');
  assert.equal(await status(), 'Showing 6 of 6 executions');
  const hit = async (selector, id = null) => {
    const box = await inPage((control, executionId) => {
      const scope = executionId === null ? panel
        : Array.from(panel.querySelectorAll('tbody tr')).find(row => row.dataset.executionId === executionId);
      const node = scope.querySelector(control);
      node.scrollIntoView({block:'center', inline:'center'});
      const {x,y,width,height} = node.getBoundingClientRect();
      return {x,y,width,height,hit:node.contains(document.elementFromPoint(x+width/2,y+height/2))};
    }, selector, id);
    context.diagnostic(JSON.stringify({selector, id, box}));
    assert.ok(box.width > 0 && box.height > 0 && box.hit);
    const point = {x:box.x + box.width/2, y:box.y + box.height/2};
    await cdp.call('Input.dispatchMouseEvent', {type:'mousePressed', ...point, button:'left', clickCount:1});
    await cdp.call('Input.dispatchMouseEvent', {type:'mouseReleased', ...point, button:'left', clickCount:1});
  };
  const root = page.executions.find(row => row.ref.workspace === first.workspace && row.ref.object === first.object);
  assert.equal(root.parent, null);
  await hit('button', root.id);
  assert.equal(await inPage(() => document.activeElement.textContent), 'Remove parent filter');
  assert.equal(await status(), 'Showing 2 of 6 executions');
  assert.deepEqual(await totals(), counts);
  const ids = await visibleIds('panel');
  assert.equal(ids.length, 2);
  await key('Tab', 9);
  await key('Tab', 9);
  assert.equal(await inPage(() => document.activeElement === panel.querySelector('tr:not([hidden]) summary')), true);
  await key('Enter', 13);
  await hit('summary', ids[1]);
  const rows = [];
  for (const id of ids) {
    assert.equal(await inPage(executionId => Array.from(panel.querySelectorAll('tbody tr:not([hidden])'))
      .find(row => row.dataset.executionId === executionId).querySelector('details').open, id), true);
    const execution = page.executions.find(row => row.id === id);
    rows.push({ref:execution.ref, details:Object.fromEntries(await detailPairs(id)), observations:(await cells(id)).slice(1,4)});
  }
  context.diagnostic(JSON.stringify({status:await status(), counts, rows}));
  await writeFile(join(output, 'direct-actions.png'), Buffer.from((await cdp.call('Page.captureScreenshot')).data, 'base64'));
  await inPage(() => workspaceView.setState({...accepted, executions:[...accepted.executions].reverse()}));
  assert.deepEqual(await visibleIds('panel'), [...ids].reverse());
  await inPage(() => workspaceView.setState(accepted));
  await search('invoke');
  assert.deepEqual(await visibleIds('panel'), rows.filter(row => row.details['Parent edge'] === 'invoke').map(row => row.ref.object));
  await hit('.plaina-dashboard-controls button');
  assert.equal(await inPage(() => document.activeElement === panel.querySelector('input')), true);
  assert.equal(await status(), 'Showing 6 of 6 executions');
  assert.deepEqual(await visibleIds('panel'), page.executions.map(row => row.id));
  await delay(1100);
  assert.equal(await inPage(() => JSON.stringify(workspaceView.getState()) === JSON.stringify(accepted)), true);
  await inPage(() => workspaceView.destroy());
  assert.deepEqual(await inPage(() => [panel.isConnected, runCalls]), [false,0]);
  assert.deepEqual(requests, ['/api/telemetry']);
  context.diagnostic(JSON.stringify({requests, output}));
  await writeFile(join(output, 'direct-actions.json'), JSON.stringify({rows, requests}));
});

if (process.env.PLAINA_ACTION_CASE) test('follow action across adoption', async context => {
  const {url, first, output} = JSON.parse(process.env.PLAINA_ACTION_CASE);
  const {page, network:requests} = await openReportDashboard(context, url);
  assert.equal(page.executions.length, 6);
  assert.equal(page.next_cursor, null);
  assert.ok(page.executions.some(row => row.id === first && row.parent?.edge === 'invoke'));
  const status = () => inPage(() => panel.querySelector('[role=status]').textContent);
  const totals = () => inPage(() => Array.from(panel.querySelectorAll('dd'), cell => cell.textContent));
  const counts = await totals();
  assert.equal(counts[0], '6');
  assert.equal(await status(), 'Showing 6 of 6 executions');
  const hit = async (text, id = null) => {
    const box = await inPage((name, executionId) => {
      const scope = executionId === null ? panel : Array.from(panel.querySelectorAll('tbody tr:not([hidden])'))
        .find(row => row.dataset.executionId === executionId);
      const node = Array.from(scope.querySelectorAll('button, summary')).find(control => control.textContent === name);
      node.scrollIntoView({block:'center', inline:'center'});
      const {x,y,width,height} = node.getBoundingClientRect();
      return {x:x+width/2,y:y+height/2,width,height,hit:node.contains(document.elementFromPoint(x+width/2,y+height/2))};
    }, text, id);
    context.diagnostic(JSON.stringify({text, id, box}));
    assert.ok(box.width > 0 && box.height > 0 && box.hit);
    const point = {x:box.x, y:box.y, button:'left', clickCount:1};
    await cdp.call('Input.dispatchMouseEvent', {type:'mousePressed', ...point});
    await cdp.call('Input.dispatchMouseEvent', {type:'mouseReleased', ...point});
  };
  const trigger = 'Same action';
  const remove = 'Remove action filter';
  const focused = () => inPage(() => document.activeElement.textContent);
  const atOrigin = () => inPage(id => document.activeElement.closest('tr')?.dataset.executionId === id
    && document.activeElement.textContent === 'Same action', first);
  await hit(trigger, first);
  assert.equal(await focused(), 'Remove action filter');
  assert.equal(await status(), 'Showing 2 of 6 executions');
  await hit(remove);
  assert.ok(await atOrigin());
  assert.deepEqual(await visibleIds('panel'), page.executions.map(row => row.id));
  await key('Tab', 9, 8);
  assert.equal(await focused(), 'Show direct children');
  await key('Tab', 9);
  assert.ok(await atOrigin());
  await key('Enter', 13);
  assert.equal(await focused(), 'Remove action filter');
  await key('Tab', 9);
  await key('Tab', 9, 8);
  assert.equal(await focused(), 'Remove action filter');
  assert.equal(await status(), 'Showing 2 of 6 executions');
  assert.deepEqual(await totals(), counts);
  const ids = await visibleIds('panel');
  assert.equal(ids.length, 2);
  const rows = [];
  for (const id of ids) {
    await hit('Execution details', id);
    assert.equal(await inPage(() => document.activeElement.closest('details').open), true);
    rows.push({id, details:Object.fromEntries(await detailPairs(id)), observations:(await cells(id)).slice(1,4)});
  }
  context.diagnostic(JSON.stringify({status:await status(), ids}));
  await writeFile(join(output, 'same-action.png'), Buffer.from((await cdp.call('Page.captureScreenshot')).data, 'base64'));
  await hit(remove);
  await key('Enter', 13);
  assert.equal(await focused(), 'Remove action filter');
  await key('Enter', 13);
  assert.ok(await atOrigin());
  assert.equal(await status(), 'Showing 6 of 6 executions');
  assert.equal(await inPage(() => JSON.stringify(workspaceView.getState()) === JSON.stringify(accepted)), true);
  await inPage(() => workspaceView.destroy());
  assert.equal(await inPage(() => runCalls), 0);
  assert.deepEqual(requests, [{method:'GET', url:new URL('/api/telemetry', url).href}]);
  context.diagnostic(JSON.stringify({requests, output}));
  await writeFile(join(output, 'same-action.json'), JSON.stringify({rows, requests}));
});

test('opens literal captured identity and execution errors with primary pointer and Tab/Enter', async () => {
  await cdp.evaluate(`dashboard.setState(${JSON.stringify(capturedSnapshot)})`);
  assert.deepEqual(await cells('root-run'), ['failed run Runroot-run','succeeded','rejected','unknown','2 s','bytes: 0']);
  assert.deepEqual(await cells('child-run'), ['failed run Runchild-run','failed','accepted','observed','0 ms','outputTokens: 4']);
  assert.deepEqual(await cdp.evaluate(`Array.from(document.querySelectorAll('thead th'), cell => cell.textContent)`),
    ['Execution','Status','Local receipt','Dispatch','Elapsed','Usage']);
  assert.deepEqual(await cdp.evaluate(`Array.from(document.querySelectorAll('details'), node => [node.open,node.firstChild.tagName,node.firstChild.textContent])`),
    [[false,'SUMMARY','Execution details'],[false,'SUMMARY','Execution details']]);
  await click('[data-execution-id="root-run"] summary');
  assert.equal(await cdp.evaluate(`document.querySelector('[data-execution-id="root-run"] details').open`), true);
  assert.deepEqual(await detailPairs('root-run'), rootDetails);
  await key('Tab', 9);
  assert.equal(await inPage(() => document.activeElement.textContent), 'Same action');
  await key('Tab', 9);
  assert.equal(await cdp.evaluate(`document.activeElement === document.querySelector('[data-execution-id="child-run"] summary')`), true);
  await key('Enter', 13);
  assert.equal(await cdp.evaluate(`document.querySelector('[data-execution-id="child-run"] details').open`), true);
  assert.deepEqual(await detailPairs('child-run'), childDetails);
  assert.equal(await cdp.evaluate(`Array.from(document.querySelectorAll('details li > strong, details li > span'), node =>
    node.getBoundingClientRect().height > 0).every(Boolean)`), true, 'Every labeled value is rendered in the open disclosures.');
  assert.deepEqual(await cdp.evaluate(`[
    document.querySelectorAll('main img, main script').length, window.injected === undefined,
    /private-|wrong_nested_error|receipt_child_error|receipt_root_error/.test(document.querySelector('main').textContent),
    ...Array.from(document.querySelectorAll('dd'), node => node.textContent),
  ]`), [0,true,false,'2','0','0','2','0']);
  // Supplied captured identity and error strings participate in literal search.
  for (const query of ['command-child','target-child','definition-child','parent-execution','invalid_result']) {
    await search(query);
    assert.deepEqual(await visibleIds(), ['child-run'], query);
  }
  await click('button');
  assert.deepEqual(await visibleIds(), ['root-run','child-run']);
  assert.deepEqual(await cdp.evaluate('effects'), []);
});

test('renders optional malformed captured evidence without inferring identities or errors', async () => {
  await cdp.evaluate(`dashboard.setState({executions:[
    {id:'missing'},
    {id:'null',command_id:null,target:null,definition:null,parent:null,error_code:null},
    {id:'arrays',command_id:[],target:[],definition:[],parent:[],error_code:[]},
    {id:'scalars',command_id:9,target:'target',definition:true,parent:7,error_code:7},
    {id:'empty',command_id:'',target:{node:{workspace:'',object:''},port:''},
      definition:{ref:{workspace:'',object:''},revision:''},parent:{execution:{workspace:'',object:''},edge:'',iteration:''},error_code:''},
    {id:'nested',command_id:{},target:{node:[],port:{}},definition:{ref:[],revision:1},
      parent:{execution:[],edge:false,iteration:true},error_code:{code:'not-a-summary'}},
    {id:'negative',parent:{iteration:-1}}, {id:'fraction',parent:{iteration:0.5}},
    {id:'string-zero',parent:{iteration:'0'}}, {id:'zero',parent:{iteration:0}},
    {id:'infinite',parent:{iteration:Infinity}},
    {id:'whitespace',command_id:'  ',target:{node:{workspace:' WS ',object:' Node '},port:' Run '},
      definition:{ref:{workspace:' DefWS ',object:' Def '},revision:' r0 '},
      parent:{execution:{workspace:' ParentWS ',object:' Parent '},edge:' Edge ',iteration:2},error_code:'  '},
  ]})`);
  const unknownDetails = [
    ['Command ID','Unknown'], ['Target workspace','Unknown'], ['Target node','Unknown'], ['Action port','Unknown'],
    ['Definition workspace','Unknown'], ['Definition ID','Unknown'], ['Definition revision','Unknown'],
    ['Parent workspace','Unknown'], ['Parent execution','Unknown'], ['Parent edge','Unknown'], ['Parent iteration','Unknown'],
    ['Execution error code','No error code recorded'],
  ];
  for (const id of ['missing','arrays','scalars','empty','nested','negative','fraction','string-zero','infinite']) {
    assert.deepEqual(await detailPairs(id), unknownDetails, id);
  }
  assert.deepEqual(await detailPairs('null'), [
    ['Command ID','Unknown'], ['Target workspace','Unknown'], ['Target node','Unknown'], ['Action port','Unknown'],
    ['Definition workspace','Unknown'], ['Definition ID','Unknown'], ['Definition revision','Unknown'],
    ['Parent workspace','Root execution'], ['Parent execution','Root execution'], ['Parent edge','Root execution'],
    ['Parent iteration','Root execution'], ['Execution error code','No error code recorded'],
  ]);
  assert.deepEqual((await detailPairs('zero')).slice(7), [
    ['Parent workspace','Unknown'], ['Parent execution','Unknown'], ['Parent edge','Unknown'],
    ['Parent iteration','0'], ['Execution error code','No error code recorded'],
  ]);
  assert.deepEqual(await detailPairs('whitespace'), [
    ['Command ID','  '], ['Target workspace',' WS '], ['Target node',' Node '], ['Action port',' Run '],
    ['Definition workspace',' DefWS '], ['Definition ID',' Def '], ['Definition revision',' r0 '],
    ['Parent workspace',' ParentWS '], ['Parent execution',' Parent '], ['Parent edge',' Edge '],
    ['Parent iteration','2'], ['Execution error code','  '],
  ]);
  assert.deepEqual(await cdp.evaluate('effects'), []);
});

test('retains open disclosure DOM, focus and scroll across adopted evidence, reorder and filter recovery', async () => {
  await cdp.evaluate(`window.captured = ${JSON.stringify(capturedSnapshot)};
    captured.executions.push(...Array.from({length:36}, (_, index) => ({id:'extra-'+index,status:'queued'})));
    dashboard.setState(captured);
    window.savedRow = document.querySelector('[data-execution-id="child-run"]');
    window.savedDetails = savedRow.querySelector('details'); window.savedSummary = savedDetails.querySelector('summary');`);
  await click('[data-execution-id="child-run"] summary');
  await cdp.evaluate(`window.scrollBox = document.querySelector('.plaina-dashboard-table');
    scrollBox.querySelector('table').style.minWidth = '1400px';
    scrollBox.scrollTop = 100; scrollBox.scrollLeft = 100;
    window.savedTop = scrollBox.scrollTop; window.savedLeft = scrollBox.scrollLeft;
    const child = captured.executions[1];
    child.command_id = 'new-command'; child.target.node.workspace = 'new-target-workspace';
    child.target.node.object = 'new-target'; child.target.port = 'new-action';
    child.definition.ref.workspace = 'new-definition-workspace'; child.definition.ref.object = 'new-definition';
    child.definition.revision = 'new-revision'; child.parent.execution.workspace = 'new-parent-workspace';
    child.parent.execution.object = 'new-parent'; child.parent.edge = 'new-edge'; child.parent.iteration = 3;
    child.error_code = 'new-error';
    window.freezeDeep = value => { if (value && typeof value === 'object') {
      Object.values(value).forEach(freezeDeep); Object.freeze(value); } return value; };
    window.frozen = freezeDeep(structuredClone(captured)); window.frozenJSON = JSON.stringify(frozen);
    dashboard.setState(frozen);`);
  const newDetails = [
    ['Command ID','new-command'], ['Target workspace','new-target-workspace'], ['Target node','new-target'], ['Action port','new-action'],
    ['Definition workspace','new-definition-workspace'], ['Definition ID','new-definition'], ['Definition revision','new-revision'],
    ['Parent workspace','new-parent-workspace'], ['Parent execution','new-parent'], ['Parent edge','new-edge'],
    ['Parent iteration','3'], ['Execution error code','new-error'],
  ];
  assert.deepEqual(await detailPairs('child-run'), newDetails);
  const retained = `[
    savedRow === document.querySelector('[data-execution-id="child-run"]'), savedDetails === savedRow.querySelector('details'),
    savedSummary === savedDetails.querySelector('summary'), savedDetails.open, document.activeElement === savedSummary,
    scrollBox.scrollTop === savedTop, savedTop > 0, scrollBox.scrollLeft === savedLeft, savedLeft > 0,
  ]`;
  assert.deepEqual(await cdp.evaluate(retained), Array(9).fill(true));
  await cdp.evaluate(`dashboard.setState({executions:[...frozen.executions].reverse()})`);
  assert.deepEqual(await cdp.evaluate(retained), Array(9).fill(true), 'Reorder keeps the focused native summary and scroll.');
  assert.equal(await cdp.evaluate(`document.querySelector('tbody').lastChild.dataset.executionId`), 'root-run');
  assert.equal(await cdp.evaluate('JSON.stringify(frozen) === frozenJSON'), true);
  // Adopt mutable nested objects, then alter every recognized nested branch without setState.
  await cdp.evaluate(`{ dashboard.setState(captured);
    const child = captured.executions[1]; child.target.node.workspace = 'unadopted'; child.target.node.object = 'unadopted';
    child.target.port = 'unadopted'; child.definition.ref.workspace = 'unadopted'; child.definition.ref.object = 'unadopted';
    child.definition.revision = 'unadopted'; child.parent.execution.workspace = 'unadopted'; child.parent.execution.object = 'unadopted';
    child.parent.edge = 'unadopted'; child.parent.iteration = 99; child.command_id = 'unadopted'; child.error_code = 'unadopted'; }`);
  await search('failed');
  assert.deepEqual(await detailPairs('child-run'), newDetails);
  for (const [name, away, back] of [
    ['Execution status','Queued','Finished'], ['Exact execution status','succeeded','failed'],
    ['Exact dispatch observation','Unknown','observed'],
  ]) {
    await click('button');
    await selectOption(name, away);
    assert.ok(!(await visibleIds()).includes('child-run'));
    await selectOption(name, back);
    assert.ok((await visibleIds()).includes('child-run'));
    assert.equal(await cdp.evaluate('savedDetails.open'), true);
  }
  await click('button');
  await search('no-match'); assert.deepEqual(await visibleIds(), []);
  await search('child-run'); assert.deepEqual(await visibleIds(), ['child-run']);
  assert.equal(await cdp.evaluate('savedDetails.open'), true);
  await click('button');
  // A duplicate replacement must not partially adopt evidence or rebuild controls.
  await click('[data-execution-id="child-run"] summary'); // close, then reopen with keyboard
  await key('Enter', 13);
  assert.equal(await cdp.evaluate(`(() => {
    try { dashboard.setState({executions:[{id:'child-run',command_id:'poison'},{id:'child-run'}]}); return false; }
    catch (error) { return error instanceof TypeError; }
  })()`), true);
  assert.deepEqual(await detailPairs('child-run'), newDetails);
  assert.deepEqual(await cdp.evaluate(`[savedDetails === savedRow.querySelector('details'),savedDetails.open,
    document.activeElement === savedSummary]`), [true,true,true]);
  await selectOption('Execution status','Finished');
  await selectOption('Exact execution status','failed');
  await selectOption('Exact dispatch observation','observed');
  await search('child-run');
  assert.deepEqual(await visibleIds(), ['child-run']);
  assert.equal(await cdp.evaluate(`document.querySelector('[role=status]').textContent`), 'Showing 1 of 38 executions');
  await cdp.evaluate('dashboard.setState(captured)');
  assert.deepEqual((await detailPairs('child-run')).slice(7), [
    ['Parent workspace','unadopted'], ['Parent execution','unadopted'], ['Parent edge','unadopted'],
    ['Parent iteration','99'], ['Execution error code','unadopted'],
  ]);
  await cdp.evaluate('dashboard.setState({executions:[]})');
  assert.equal(await cdp.evaluate('savedDetails.isConnected'), false);
  await cdp.evaluate('dashboard.setState(frozen)');
  assert.deepEqual(await visibleIds(), ['child-run']);
  assert.deepEqual(await cdp.evaluate(`[
    savedDetails === document.querySelector('[data-execution-id="child-run"] details'),
    document.querySelector('[data-execution-id="child-run"] details').open,
  ]`), [false,false], 'Removal discards disclosure state even when the ID later returns.');
  assert.deepEqual(await cdp.evaluate('effects'), []);
});

test('keeps disclosures mount-local and disposed retained DOM inert while native toggling still works', async () => {
  await cdp.evaluate(`dashboard.setState(${JSON.stringify(capturedSnapshot)});
    window.firstRoot = document.querySelector('.plaina-dashboard');
    window.otherContainer = document.createElement('div'); document.querySelector('main').append(otherContainer);
    window.other = makeDashboard(otherContainer, ${JSON.stringify(capturedSnapshot)});`);
  await clickElement(`firstRoot.querySelector('[data-execution-id="root-run"] summary')`);
  assert.deepEqual(await cdp.evaluate(`[firstRoot.querySelector('details').open,otherContainer.querySelector('details').open,timers.size]`), [true,false,2]);
  await clickElement(`otherContainer.querySelector('[data-execution-id="child-run"] summary')`);
  await cdp.evaluate(`window.oldDetails = firstRoot.querySelector('details');
    window.oldText = firstRoot.textContent; dashboard.destroy();
    oldDetails.querySelector('summary').click(); // Native default activation also works detached.
    dashboard.setState({executions:[]});`);
  assert.deepEqual(await cdp.evaluate('[oldDetails.open,firstRoot.isConnected,timers.size]'), [false,false,1]);
  await cdp.evaluate(`document.querySelector('main').prepend(firstRoot);`);
  await clickElement('oldDetails.querySelector("summary")');
  assert.equal(await cdp.evaluate('oldDetails.open'), true);
  assert.equal(await cdp.evaluate(`otherContainer.querySelector('[data-execution-id="child-run"] details').open`), true);
  await cdp.evaluate('other.destroy(); window.callsAfterDestroy = clockCalls; clock = 999000;');
  // Cross a real elapsed interval after both owners were destroyed.
  await delay(1100);
  await selectOption('Execution status','Finished','firstRoot');
  await selectOption('Exact execution status','failed','firstRoot');
  await selectOption('Exact dispatch observation','observed','firstRoot');
  await search('retained input'); await click('button');
  await clickElement('oldDetails.querySelector("summary")');
  await key('Enter',13);
  assert.deepEqual(await cdp.evaluate(`[
    timers.size,clockCalls === callsAfterDestroy,firstRoot.textContent === oldText,
    firstRoot.querySelector('input').value,oldDetails.open,
  ]`), [0,true,true,'retained input',true]);
  assert.deepEqual(await cdp.evaluate('effects'), []);
});

// Authored independently of the filter: execution outcome and receipt deliberately disagree
// with dispatch, and searchable text contains observations belonging to other rows.
const dispatchSnapshot = { executions: [
  {id:'cut', label:'Report export', status:'interrupted', receipt:{disposition:'accepted'}, dispatch:'unknown'},
  {id:'seen', label:'Report export', status:'interrupted', receipt:{disposition:'accepted'}, dispatch:'observed'},
  {id:'success-unknown', label:'Report summary', status:'succeeded', receipt:{disposition:'accepted'}, dispatch:'unknown'},
  {id:'pending', status:'accepted', receipt:{disposition:'accepted'}, dispatch:'not_dispatched'},
  {id:'misleading-unknown', label:'unknown observed', status:'running', receipt:{disposition:'unknown'}, dispatch:'observed'},
  {id:'misleading-observed', label:'observed unknown', status:'failed', receipt:{disposition:'observed'}, dispatch:'not_dispatched'},
  {id:'variant-unknown', label:'Report import', status:' InTeRrUpTeD ', receipt:{disposition:' accepted '}, dispatch:' UnKnOwN '},
  {id:'variant-observed', status:'succeeded', dispatch:' ObSeRvEd '},
  {id:'variant-not', status:'queued', dispatch:' NOT_DISPATCHED '},
  {id:'missing', status:'unknown'},
  {id:'null', status:'failed', receipt:null, dispatch:null},
  {id:'number', status:'accepted', dispatch:7},
  {id:'object', status:'running', dispatch:{value:'observed'}},
  {id:'array', status:'interrupted', dispatch:['observed']},
  {id:'empty', status:'succeeded', dispatch:''},
  {id:'blank', status:'failed', dispatch:' \t '},
  {id:'unicode', status:'interrupted', dispatch:' 审核⚙️ '},
  {id:'unicode-variant', status:'accepted', dispatch:'审核⚙️'},
  {id:'literal-all', status:'completed', dispatch:' ALL '},
  {id:'prefixed', status:'unknown', dispatch:'dispatch:unknown'},
] };

test('isolates exact dispatch independently of status, receipts and searchable text', async () => {
  await cdp.evaluate(`dashboard.setState(${JSON.stringify(dispatchSnapshot)})`);
  assert.deepEqual(await visibleIds(), [
    'cut','seen','success-unknown','pending','misleading-unknown','misleading-observed',
    'variant-unknown','variant-observed','variant-not','missing','null','number','object',
    'array','empty','blank','unicode','unicode-variant','literal-all','prefixed',
  ]);
  assert.deepEqual(await cdp.evaluate(`Array.from((${control('Exact dispatch observation')}).options, option => option.textContent)`), [
    'All dispatch observations','all','dispatch:unknown','not_dispatched','observed','Unknown','审核⚙️',
  ]);
  assert.equal(await cdp.evaluate(`(${control('Exact dispatch observation')}).selectedOptions[0].textContent`), 'All dispatch observations');
  assert.equal(await cdp.evaluate(`(() => {
    const values = Array.from((${control('Exact dispatch observation')}).options, option => option.value);
    return new Set(values).size === values.length;
  })()`), true);
  const allValue = await cdp.evaluate(`(${control('Exact dispatch observation')}).value`);
  await search('unknown');
  assert.deepEqual(await visibleIds(), ['success-unknown','misleading-unknown','misleading-observed','variant-unknown','missing','prefixed']);
  await click('button');
  await selectOption('Execution status', 'Finished');
  assert.deepEqual(await visibleIds(), [
    'cut','seen','success-unknown','misleading-observed','variant-unknown','variant-observed',
    'null','array','empty','blank','unicode','literal-all',
  ]);
  await click('button');
  await selectOption('Exact dispatch observation', 'Unknown');
  assert.deepEqual(await visibleIds(), ['cut','success-unknown','variant-unknown','missing','null','number','object','array','empty','blank']);
  assert.deepEqual((await cells('cut')).slice(1, 4), ['interrupted','accepted','unknown']);
  assert.deepEqual((await cells('success-unknown')).slice(1, 4), ['succeeded','accepted','unknown']);
  assert.deepEqual((await cells('variant-unknown')).slice(1, 4), [' InTeRrUpTeD ',' accepted ',' UnKnOwN ']);
  assert.deepEqual((await cells('null')).slice(1, 4), ['failed','No receipt recorded','Unknown']);
  for (const id of ['missing','number','object','array','empty']) assert.equal((await cells(id))[3], 'Unknown', id);
  assert.equal((await cells('blank'))[3], ' \t ', 'Whitespace-only display remains verbatim even though the exact observation is Unknown.');
  assert.deepEqual(await cdp.evaluate(`Array.from(document.querySelectorAll('dd'), cell => cell.textContent)`), ['20','4','2','12','2']);
  assert.equal(await cdp.evaluate(`document.querySelector('[role=status]').textContent`), 'Showing 10 of 20 executions');
  await selectOption('Execution status', 'Finished');
  assert.deepEqual(await visibleIds(), ['cut','success-unknown','variant-unknown','null','array','empty','blank']);
  await selectOption('Exact execution status', 'interrupted');
  assert.deepEqual(await visibleIds(), ['cut','variant-unknown','array']);
  await search('REPORT');
  assert.deepEqual(await visibleIds(), ['cut','variant-unknown']);
  await search('IMPORT');
  assert.deepEqual(await visibleIds(), ['variant-unknown']);
  assert.equal(await cdp.evaluate(`document.querySelector('[role=status]').textContent`), 'Showing 1 of 20 executions');
  // Options must still come from the whole snapshot despite three other active filters.
  await selectOption('Exact dispatch observation', 'observed');
  assert.deepEqual(await visibleIds(), []);
  assert.equal(await cdp.evaluate(`document.querySelector('[role=status]').textContent`), 'Showing 0 of 20 executions');
  assert.equal(await cdp.evaluate(`document.querySelector('.plaina-dashboard > p:last-child').textContent`), 'No executions match the filters.');
  assert.deepEqual(await cdp.evaluate(`Array.from(document.querySelectorAll('dd'), cell => cell.textContent)`), ['20','4','2','12','2']);
  await click('button');
  assert.deepEqual(await cdp.evaluate(`[
    document.activeElement === (${control('Search executions')}), (${control('Search executions')}).value,
    (${control('Execution status')}).value, (${control('Exact execution status')}).selectedOptions[0].textContent,
    (${control('Exact dispatch observation')}).selectedOptions[0].textContent,
  ]`), [true,'','all','All execution statuses','All dispatch observations']);
  await selectOption('Exact dispatch observation', 'observed');
  assert.deepEqual(await visibleIds(), ['seen','misleading-unknown','variant-observed']);
  assert.deepEqual((await cells('seen')).slice(1, 4), ['interrupted','accepted','observed']);
  assert.equal((await cells('variant-observed'))[3], ' ObSeRvEd ');
  await search('unknown');
  assert.deepEqual(await visibleIds(), ['misleading-unknown']);
  await search('');
  await selectOption('Exact dispatch observation', 'not_dispatched');
  assert.deepEqual(await visibleIds(), ['pending','misleading-observed','variant-not']);
  assert.deepEqual((await cells('pending')).slice(1, 4), ['accepted','accepted','not_dispatched']);
  assert.equal((await cells('variant-not'))[3], ' NOT_DISPATCHED ');
  await selectOption('Exact dispatch observation', '审核⚙️');
  assert.deepEqual(await visibleIds(), ['unicode','unicode-variant']);
  assert.equal((await cells('unicode'))[3], ' 审核⚙️ ');
  await selectOption('Exact dispatch observation', 'all');
  assert.deepEqual(await visibleIds(), ['literal-all']);
  assert.notEqual(await cdp.evaluate(`(${control('Exact dispatch observation')}).value`), allValue);
  assert.equal((await cells('literal-all'))[3], ' ALL ');
  await selectOption('Exact dispatch observation', 'dispatch:unknown');
  assert.deepEqual(await visibleIds(), ['prefixed']);
  await selectOption('Exact dispatch observation', 'All dispatch observations');
  assert.equal(await cdp.evaluate(`document.querySelector('[role=status]').textContent`), 'Showing 20 of 20 executions');
  assert.deepEqual(await cdp.evaluate('effects'), []);
});

test('retains dispatch selection, controls, rows and real scroll through detached snapshot replacements', async () => {
  await cdp.evaluate(`window.freezeDispatch = state => {
    for (const row of state.executions) {
      if (row.receipt) Object.freeze(row.receipt);
      Object.freeze(row);
    }
    Object.freeze(state.executions); return Object.freeze(state);
  };
  window.original = freezeDispatch({executions:Array.from({length:36}, (_, index) => ({
    id:'row'+index, status:' InTeRrUpTeD ', receipt:{disposition:'accepted'}, dispatch:' UnKnOwN ',
  }))});
  window.originalJSON = JSON.stringify(original); dashboard.setState(original);`);
  await search('ROW');
  await selectOption('Execution status', 'Finished');
  await selectOption('Exact execution status', 'interrupted');
  await selectOption('Exact dispatch observation', 'Unknown');
  await cdp.evaluate(`window.savedDispatch = ${control('Exact dispatch observation')};
    window.savedExact = ${control('Exact execution status')};
    window.savedSearch = ${control('Search executions')};
    window.savedGroup = ${control('Execution status')};
    window.savedSelection = savedDispatch.value;
    window.savedRow = document.querySelector('[data-execution-id=row15]');
    window.scrollBox = document.querySelector('.plaina-dashboard-table');
    scrollBox.querySelector('table').style.minWidth = '1400px';
    scrollBox.scrollTop = 700; scrollBox.scrollLeft = 150;
    window.savedTop = scrollBox.scrollTop; window.savedLeft = scrollBox.scrollLeft;
    window.reordered = freezeDispatch({executions:[...original.executions].reverse().map(row =>
      row.id === 'row15' ? {...row,receipt:{disposition:'rejected'},dispatch:'unknown'} : row)});
    window.reorderedJSON = JSON.stringify(reordered); dashboard.setState(reordered);`);
  assert.deepEqual(await visibleIds(), [
    'row35','row34','row33','row32','row31','row30','row29','row28','row27','row26','row25','row24',
    'row23','row22','row21','row20','row19','row18','row17','row16','row15','row14','row13','row12',
    'row11','row10','row9','row8','row7','row6','row5','row4','row3','row2','row1','row0',
  ]);
  assert.deepEqual(await cdp.evaluate(`[
    savedDispatch === (${control('Exact dispatch observation')}), savedDispatch === document.activeElement,
    savedDispatch.value === savedSelection, savedExact === (${control('Exact execution status')}),
    savedSearch === (${control('Search executions')}), savedGroup === (${control('Execution status')}),
    savedExact.selectedOptions[0].textContent, savedSearch.value, savedGroup.value,
    savedRow === document.querySelector('[data-execution-id=row15]'),
    scrollBox.scrollTop === savedTop, savedTop > 0, scrollBox.scrollHeight > scrollBox.clientHeight,
    scrollBox.scrollLeft === savedLeft, savedLeft > 0, scrollBox.scrollWidth > scrollBox.clientWidth,
  ]`), [true,true,true,true,true,true,'interrupted','ROW','finished',true,true,true,true,true,true,true]);
  assert.deepEqual((await cells('row15')).slice(1, 4), [' InTeRrUpTeD ','rejected','unknown']);
  await cdp.evaluate(`window.absent = freezeDispatch({executions:[{
    id:'row15',status:'interrupted',receipt:{disposition:'unknown'},dispatch:'observed',
  }]}); window.absentJSON = JSON.stringify(absent); dashboard.setState(absent);`);
  assert.deepEqual(await visibleIds(), []);
  assert.deepEqual(await cdp.evaluate(`[
    savedDispatch.value === savedSelection, savedDispatch === document.activeElement,
    savedRow === document.querySelector('[data-execution-id=row15]'),
    document.querySelector('[role=status]').textContent,
    document.querySelector('.plaina-dashboard > p:last-child').textContent,
    ...Array.from(savedDispatch.options, option => option.textContent),
  ]`), [true,true,true,'Showing 0 of 1 executions','No executions match the filters.',
    'All dispatch observations','observed','Unknown']);
  await cdp.evaluate(`window.savedOptions = savedDispatch.innerHTML;
    window.savedStatusOptions = savedExact.innerHTML;
    window.invalid = freezeDispatch({executions:[
      {id:'row15',status:'poison',dispatch:'poison'}, {id:'row15',status:'all',dispatch:'all'},
    ]}); window.invalidJSON = JSON.stringify(invalid);`);
  assert.equal(await cdp.evaluate(`(() => {
    try { dashboard.setState(invalid); return false; } catch (error) { return error instanceof TypeError; }
  })()`), true);
  assert.deepEqual(await cdp.evaluate(`[
    savedOptions === savedDispatch.innerHTML, savedStatusOptions === savedExact.innerHTML,
    savedDispatch.value === savedSelection, savedDispatch === document.activeElement,
    savedRow === document.querySelector('[data-execution-id=row15]'),
    ...Array.from(savedRow.cells).slice(1,4).map(cell => cell.textContent),
    savedExact.selectedOptions[0].textContent, savedSearch.value, savedGroup.value,
  ]`), [true,true,true,true,true,'interrupted','unknown','observed','interrupted','ROW','finished']);
  await selectOption('Exact dispatch observation', 'observed');
  assert.deepEqual(await visibleIds(), ['row15'], 'Accepted rows and options remain usable after refusal.');
  await selectOption('Exact dispatch observation', 'Unknown');
  await cdp.evaluate('dashboard.setState({executions:[]})');
  assert.deepEqual(await visibleIds(), []);
  assert.equal(await cdp.evaluate(`document.querySelector('.plaina-dashboard > p:last-child').textContent`), 'No executions yet.');
  assert.deepEqual(await cdp.evaluate(`Array.from(document.querySelectorAll('dd'), cell => cell.textContent)`), ['0','0','0','0','0']);
  assert.equal(await cdp.evaluate('savedDispatch.value === savedSelection'), true);
  await cdp.evaluate('dashboard.setState(original)');
  assert.deepEqual(await visibleIds(), [
    'row0','row1','row2','row3','row4','row5','row6','row7','row8','row9','row10','row11',
    'row12','row13','row14','row15','row16','row17','row18','row19','row20','row21','row22','row23',
    'row24','row25','row26','row27','row28','row29','row30','row31','row32','row33','row34','row35',
  ]);
  assert.deepEqual(await cdp.evaluate(`[
    savedDispatch.value === savedSelection, savedDispatch === document.activeElement,
    JSON.stringify(original) === originalJSON, JSON.stringify(reordered) === reorderedJSON,
    JSON.stringify(absent) === absentJSON, JSON.stringify(invalid) === invalidJSON,
    savedExact.selectedOptions[0].textContent, savedSearch.value, savedGroup.value,
  ]`), [true,true,true,true,true,true,'interrupted','ROW','finished']);
  assert.deepEqual(await cdp.evaluate('effects'), []);
});

test('keeps dispatch filters local to each mount and recovers with pointer and Tab keyboard Clear', async () => {
  await cdp.evaluate(`dashboard.setState(${JSON.stringify(dispatchSnapshot)});
    window.firstRoot = document.querySelector('.plaina-dashboard');
    window.otherContainer = document.createElement('div'); document.querySelector('main').append(otherContainer);
    window.other = makeDashboard(otherContainer, ${JSON.stringify(dispatchSnapshot)});`);
  await selectOption('Exact dispatch observation', 'Unknown', 'firstRoot');
  await selectOption('Execution status', 'Finished', 'firstRoot');
  await selectOption('Exact execution status', 'interrupted', 'firstRoot');
  await search('IMPORT');
  await selectOption('Exact dispatch observation', 'observed', 'otherContainer');
  assert.deepEqual(await visibleIds('firstRoot'), ['variant-unknown']);
  assert.deepEqual(await visibleIds('otherContainer'), ['seen','misleading-unknown','variant-observed']);
  await click('button');
  assert.equal(await cdp.evaluate(`document.activeElement === (${control('Search executions', 'firstRoot')})`), true);
  assert.equal(await cdp.evaluate(`(${control('Exact dispatch observation', 'firstRoot')}).selectedOptions[0].textContent`), 'All dispatch observations');
  assert.deepEqual(await visibleIds('otherContainer'), ['seen','misleading-unknown','variant-observed']);
  await selectOption('Exact dispatch observation', 'all', 'firstRoot');
  assert.deepEqual(await visibleIds('firstRoot'), ['literal-all']);
  // A native select closes with focus intact; Tab must reach Clear in the real tab order.
  await key('Tab', 9);
  assert.equal(await cdp.evaluate(`document.activeElement === firstRoot.querySelector('button')`), true);
  await key(' ', 32);
  assert.deepEqual(await cdp.evaluate(`[
    document.activeElement === (${control('Search executions', 'firstRoot')}),
    (${control('Exact dispatch observation', 'firstRoot')}).selectedOptions[0].textContent,
    firstRoot.querySelector('[role=status]').textContent,
  ]`), [true,'All dispatch observations','Showing 20 of 20 executions']);
  await cdp.evaluate('other.setState({executions:[]})');
  assert.deepEqual(await visibleIds('otherContainer'), []);
  assert.equal(await cdp.evaluate(`(${control('Exact dispatch observation', 'otherContainer')}).selectedOptions[0].textContent`), 'observed');
  assert.equal(await cdp.evaluate(`otherContainer.querySelector('p:last-child').textContent`), 'No executions yet.');
  await cdp.evaluate(`other.setState({executions:[{id:'arriving',status:'failed',dispatch:' OBSERVED '}]})`);
  assert.deepEqual(await visibleIds('otherContainer'), ['arriving']);
  await cdp.evaluate('dashboard.destroy()');
  assert.deepEqual(await visibleIds('otherContainer'), ['arriving']);
  assert.equal(await cdp.evaluate('timers.size'), 1);
  await cdp.evaluate('other.destroy()');
  assert.equal(await cdp.evaluate('timers.size'), 0);
  assert.deepEqual(await cdp.evaluate('effects'), []);
});

const mixedSnapshot = { executions: [
  {id:'success', label:'failed interrupted report', status:'succeeded', receipt:{disposition:'failed'}, dispatch:'interrupted'},
  {id:'failure', label:'Report export', status:'failed', receipt:{disposition:'accepted'}, dispatch:'unknown'},
  {id:'failure-variant', label:'Report import', status:' FAILED '},
  {id:'interrupt', label:'failed report', status:'interrupted', receipt:{disposition:'accepted'}, dispatch:'unknown'},
  {id:'interrupt-variant', label:'Report wait', status:' InTeRrUpTeD '},
  {id:'cancel', label:'failed report', status:'cancelled'},
  {id:'failed-running', label:'Report running', status:'running', receipt:{disposition:'failed'}, dispatch:'failed'},
  {id:'missing', label:'Report missing'},
  {id:'blank', label:'Report blank', status:' \t '},
  {id:'unicode', label:'failed report', status:'  审核⚙️  '},
  {id:'unicode-variant', status:'审核⚙️'},
  {id:'literal-all', status:'all'},
  {id:'unknown', status:' UNKNOWN '},
  {id:'literal-other', status:'other'},
  {id:'literal-finished', status:'finished'},
] };

test('isolates literal normalized statuses and ANDs exact, group and substring filters', async () => {
  await cdp.evaluate(`dashboard.setState(${JSON.stringify(mixedSnapshot)})`);
  assert.deepEqual(await visibleIds(), [
    'success','failure','failure-variant','interrupt','interrupt-variant','cancel','failed-running',
    'missing','blank','unicode','unicode-variant','literal-all','unknown','literal-other','literal-finished',
  ]);
  assert.deepEqual(await cdp.evaluate(`Array.from((${control('Exact execution status')}).options, option => option.textContent)`), [
    'All execution statuses','all','cancelled','failed','finished','interrupted','other','running','succeeded','Unknown','审核⚙️',
  ]);
  assert.equal(await cdp.evaluate(`(${control('Exact execution status')}).selectedOptions[0].textContent`), 'All execution statuses');
  const allValue = await cdp.evaluate(`(${control('Exact execution status')}).value`);
  await selectOption('Exact execution status', 'failed');
  assert.deepEqual(await visibleIds(), ['failure','failure-variant']);
  assert.deepEqual((await cells('failure')).slice(1, 4), ['failed','accepted','unknown']);
  assert.equal((await cells('failure-variant'))[1], ' FAILED ');
  await search('FAILED');
  assert.deepEqual(await visibleIds(), ['failure','failure-variant'], 'IDs and labels containing failed cannot override the exact predicate.');
  await selectOption('Execution status', 'Finished');
  assert.deepEqual(await visibleIds(), ['failure','failure-variant']);
  await search('IMPORT');
  assert.deepEqual(await visibleIds(), ['failure-variant']);
  assert.equal(await cdp.evaluate(`document.querySelector('[role=status]').textContent`), 'Showing 1 of 15 executions');
  await selectOption('Execution status', 'Active');
  assert.deepEqual(await visibleIds(), []);
  assert.equal(await cdp.evaluate(`document.querySelector('[role=status]').textContent`), 'Showing 0 of 15 executions');
  assert.equal(await cdp.evaluate(`document.querySelector('.plaina-dashboard > p:last-child').textContent`), 'No executions match the filters.');
  assert.deepEqual(await cdp.evaluate(`Array.from(document.querySelectorAll('dd'), cell => cell.textContent)`), ['15','0','1','7','7']);
  await click('button');
  assert.deepEqual(await cdp.evaluate(`[
    document.activeElement === (${control('Search executions')}), (${control('Search executions')}).value,
    (${control('Execution status')}).value, (${control('Exact execution status')}).selectedOptions[0].textContent,
  ]`), [true,'','all','All execution statuses']);
  assert.deepEqual(await visibleIds(), [
    'success','failure','failure-variant','interrupt','interrupt-variant','cancel','failed-running',
    'missing','blank','unicode','unicode-variant','literal-all','unknown','literal-other','literal-finished',
  ]);
  await selectOption('Exact execution status', 'interrupted');
  assert.deepEqual(await visibleIds(), ['interrupt','interrupt-variant']);
  assert.equal((await cells('interrupt-variant'))[1], ' InTeRrUpTeD ');
  await search('failed');
  assert.deepEqual(await visibleIds(), ['interrupt']);
  await search('');
  await selectOption('Exact execution status', 'cancelled');
  assert.deepEqual(await visibleIds(), ['cancel']);
  await selectOption('Exact execution status', 'running');
  assert.deepEqual(await visibleIds(), ['failed-running']);
  assert.deepEqual((await cells('failed-running')).slice(1, 4), ['running','failed','failed']);
  await selectOption('Exact execution status', 'Unknown');
  assert.deepEqual(await visibleIds(), ['missing','blank','unknown']);
  assert.deepEqual([(await cells('missing'))[1], (await cells('blank'))[1], (await cells('unknown'))[1]], ['Unknown','Unknown',' UNKNOWN ']);
  await selectOption('Exact execution status', '审核⚙️');
  assert.deepEqual(await visibleIds(), ['unicode','unicode-variant']);
  assert.equal((await cells('unicode'))[1], '  审核⚙️  ');
  await selectOption('Exact execution status', 'other');
  assert.deepEqual(await visibleIds(), ['literal-other']);
  await selectOption('Exact execution status', 'finished');
  assert.deepEqual(await visibleIds(), ['literal-finished']);
  await selectOption('Exact execution status', 'all');
  assert.notEqual(await cdp.evaluate(`(${control('Exact execution status')}).value`), allValue);
  assert.deepEqual(await visibleIds(), ['literal-all']);
  await selectOption('Exact execution status', 'All execution statuses');
  assert.deepEqual(await cdp.evaluate('effects'), []);
});

test('retains exact selection through frozen reordered, absent, rejected and returning snapshots', async () => {
  await cdp.evaluate(`window.freezeSnapshot = state => {
    for (const row of state.executions) {
      if (row.receipt) Object.freeze(row.receipt);
      Object.freeze(row);
    }
    Object.freeze(state.executions); return Object.freeze(state);
  };
  window.original = freezeSnapshot({executions:Array.from({length:36}, (_, index) => ({
    id:'row'+index, status:' FAILED ', receipt:{disposition:'accepted'}, dispatch:'unknown',
  }))});
  window.originalJSON = JSON.stringify(original);
  dashboard.setState(original);`);
  await selectOption('Execution status', 'Finished');
  await selectOption('Exact execution status', 'failed');
  await search('ROW');
  await selectOption('Exact execution status', 'failed');
  await cdp.evaluate(`window.savedExact = ${control('Exact execution status')};
    window.savedSelection = savedExact.value;
    window.savedRow = document.querySelector('[data-execution-id=row15]');
    window.scrollBox = document.querySelector('.plaina-dashboard-table');
    scrollBox.querySelector('table').style.minWidth = '1400px';
    scrollBox.scrollTop = 700; scrollBox.scrollLeft = 150;
    window.savedTop = scrollBox.scrollTop; window.savedLeft = scrollBox.scrollLeft;
    window.reordered = freezeSnapshot({executions:[...original.executions].reverse().map(row =>
      row.id === 'row15' ? {...row,receipt:{disposition:'rejected'},dispatch:'observed'} : row)});
    window.reorderedJSON = JSON.stringify(reordered);
    dashboard.setState(reordered);`);
  assert.deepEqual(await visibleIds(), [
    'row35','row34','row33','row32','row31','row30','row29','row28','row27','row26','row25','row24',
    'row23','row22','row21','row20','row19','row18','row17','row16','row15','row14','row13','row12',
    'row11','row10','row9','row8','row7','row6','row5','row4','row3','row2','row1','row0',
  ]);
  assert.deepEqual(await cdp.evaluate(`[
    savedExact === (${control('Exact execution status')}), savedExact === document.activeElement,
    savedExact.value === savedSelection, savedExact.selectedOptions[0].textContent,
    (${control('Execution status')}).value, (${control('Search executions')}).value,
    savedRow === document.querySelector('[data-execution-id=row15]'),
    scrollBox.scrollTop === savedTop, savedTop > 0, scrollBox.scrollHeight > scrollBox.clientHeight,
    scrollBox.scrollLeft === savedLeft, savedLeft > 0, scrollBox.scrollWidth > scrollBox.clientWidth,
  ]`), [true,true,true,'failed','finished','ROW',true,true,true,true,true,true,true]);
  assert.deepEqual((await cells('row15')).slice(1, 4), [' FAILED ','rejected','observed']);
  await cdp.evaluate(`window.absent = freezeSnapshot({executions:[{id:'row15',status:'interrupted'}]});
    window.absentJSON = JSON.stringify(absent); dashboard.setState(absent);`);
  assert.deepEqual(await visibleIds(), []);
  assert.deepEqual(await cdp.evaluate(`[
    savedExact.value === savedSelection, savedExact.selectedOptions[0].textContent,
    savedExact === document.activeElement, savedRow === document.querySelector('[data-execution-id=row15]'),
    document.querySelector('[role=status]').textContent,
    document.querySelector('.plaina-dashboard > p:last-child').textContent,
    ...Array.from(savedExact.options, option => option.textContent),
  ]`), [true,'failed',true,true,'Showing 0 of 1 executions','No executions match the filters.',
    'All execution statuses','failed','interrupted']);
  await cdp.evaluate(`window.savedOptions = savedExact.innerHTML;
    window.invalid = freezeSnapshot({executions:[{id:'row15',status:'poison'}, {id:'row15',status:'all'}]});
    window.invalidJSON = JSON.stringify(invalid);`);
  assert.equal(await cdp.evaluate(`(() => {
    try { dashboard.setState(invalid); return false; } catch (error) { return error instanceof TypeError; }
  })()`), true);
  assert.deepEqual(await cdp.evaluate(`[
    savedOptions === savedExact.innerHTML, savedExact.value === savedSelection,
    savedExact === document.activeElement, savedRow === document.querySelector('[data-execution-id=row15]'),
    savedRow.cells[1].textContent, document.querySelector('[role=status]').textContent,
  ]`), [true,true,true,true,'interrupted','Showing 0 of 1 executions']);
  await cdp.evaluate('dashboard.setState(original)');
  assert.deepEqual(await visibleIds(), [
    'row0','row1','row2','row3','row4','row5','row6','row7','row8','row9','row10','row11',
    'row12','row13','row14','row15','row16','row17','row18','row19','row20','row21','row22','row23',
    'row24','row25','row26','row27','row28','row29','row30','row31','row32','row33','row34','row35',
  ]);
  assert.deepEqual(await cdp.evaluate(`[
    savedExact.value === savedSelection, savedExact === document.activeElement,
    savedRow === document.querySelector('[data-execution-id=row15]'),
    JSON.stringify(original) === originalJSON, JSON.stringify(reordered) === reorderedJSON,
    JSON.stringify(absent) === absentJSON, JSON.stringify(invalid) === invalidJSON,
  ]`), [true,true,true,true,true,true,true]);
  await selectOption('Execution status', 'Active');
  assert.deepEqual(await visibleIds(), []);
  await selectOption('Execution status', 'Finished');
  assert.equal(await cdp.evaluate('savedExact.value === savedSelection'), true);
  await click('button');
  assert.equal(await cdp.evaluate(`(${control('Exact execution status')}).selectedOptions[0].textContent`), 'All execution statuses');
  assert.deepEqual(await cdp.evaluate('effects'), []);
});

test('keeps exact, group and search filters independent between two mounts', async () => {
  await cdp.evaluate(`dashboard.setState(${JSON.stringify(mixedSnapshot)});
    window.firstRoot = document.querySelector('.plaina-dashboard');
    window.otherContainer = document.createElement('div'); document.querySelector('main').append(otherContainer);
    window.other = makeDashboard(otherContainer, ${JSON.stringify(mixedSnapshot)});`);
  await selectOption('Exact execution status', 'failed', 'firstRoot');
  await selectOption('Execution status', 'Finished', 'firstRoot');
  await search('IMPORT');
  await selectOption('Exact execution status', 'interrupted', 'otherContainer');
  assert.deepEqual(await visibleIds('firstRoot'), ['failure-variant']);
  assert.deepEqual(await visibleIds('otherContainer'), ['interrupt','interrupt-variant']);
  assert.deepEqual(await cdp.evaluate(`[
    (${control('Execution status', 'otherContainer')}).value,
    (${control('Search executions', 'otherContainer')}).value,
  ]`), ['all','']);
  await click('button');
  assert.deepEqual(await visibleIds('otherContainer'), ['interrupt','interrupt-variant']);
  await cdp.evaluate('other.setState({executions:[{id:"arriving",status:"interrupted"}]})');
  assert.deepEqual(await visibleIds('otherContainer'), ['arriving']);
  assert.equal(await cdp.evaluate(`(${control('Exact execution status', 'firstRoot')}).selectedOptions[0].textContent`), 'All execution statuses');
  await cdp.evaluate('dashboard.destroy()');
  assert.deepEqual(await visibleIds('otherContainer'), ['arriving']);
  assert.equal(await cdp.evaluate('timers.size'), 1);
  await cdp.evaluate('other.destroy()');
  assert.equal(await cdp.evaluate('timers.size'), 0);
  assert.deepEqual(await cdp.evaluate('effects'), []);
});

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
  await clickControl('Execution status');
  await key('Home', 36);
  await key('ArrowDown', 40);
  await key('Enter', 13);
  assert.deepEqual(await visibleIds(), ['accepted']);
  await clickControl('Execution status');
  await key('ArrowDown', 40);
  await key('Enter', 13);
  assert.deepEqual(await visibleIds(), ['independent']);
  await clickControl('Execution status');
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
  await clickControl('Execution status');
  await key('Home', 36);
  await key('ArrowDown', 40);
  await key('ArrowDown', 40);
  await key('Enter', 13);
  assert.equal(await cdp.evaluate(`(${control('Execution status')}).value`), 'active');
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
  await clickControl('Execution status');
  await key('Home', 36);
  await key('ArrowDown', 40);
  await key('Enter', 13);
  await cdp.evaluate(`fixture.executions[0].status = 'running'; dashboard.setState(fixture)`);
  assert.equal(await cdp.evaluate(`(${control('Execution status')}).value`), 'queued');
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
  await clickControl('Execution status');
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
    savedFocus === document.activeElement, document.querySelector('input').value, (${control('Execution status')}).value,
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
    window.oldResult = oldRoot.querySelector('[role=status]').textContent;
    window.callsBeforeDestroy = clockCalls;
    dashboard.destroy(); dashboard.destroy();
    oldSearch.value = 'stale'; oldSearch.dispatchEvent(new Event('input'));
    dashboard.setState(fixture);`);
  assert.deepEqual(await cdp.evaluate('[timers.size, oldRoot.isConnected, clockCalls === callsBeforeDestroy]'), [0,false,true]);
  // Retained controls are live DOM again, but their disposed mount must stay inert.
  await cdp.evaluate('document.querySelector("main").append(oldRoot)');
  await selectOption('Exact execution status', 'failed');
  await selectOption('Execution status', 'Finished');
  await selectOption('Exact dispatch observation', 'observed');
  await search('retained control');
  await click('button');
  assert.deepEqual(await cdp.evaluate(`[
    clockCalls === callsBeforeDestroy, timers.size, oldSearch.value,
    (${control('Execution status')}).value, (${control('Exact execution status')}).selectedOptions[0].textContent,
    (${control('Exact dispatch observation')}).selectedOptions[0].textContent,
    oldRoot.querySelector('[role=status]').textContent === oldResult,
  ]`), [true,0,'retained control','finished','failed','observed',true]);
  assert.deepEqual(await cdp.evaluate('effects'), []);
});

test('renders hostile identity, status, receipt, dispatch and usage strings literally without effects', async () => {
  const hostile = '<img src="/unexpected" onerror="window.injected=true"><script>window.injected=true</script>';
  await cdp.evaluate(`dashboard.setState({executions:[{id:${JSON.stringify(hostile)},label:${JSON.stringify(hostile)},
    status:${JSON.stringify(hostile)},receipt:{disposition:${JSON.stringify(hostile)}},
    dispatch:${JSON.stringify(hostile)},usage:{[${JSON.stringify(hostile)}]:7}}]})`);
  assert.deepEqual(await cdp.evaluate(`[
    ...Array.from(document.querySelector('tbody tr').cells, ${cellText}),
    document.querySelectorAll('main img, main script').length, window.injected === undefined,
  ]`), [hostile,hostile,hostile,hostile,'Unknown',`${hostile}: 7`,0,true]);
  await search('<img');
  assert.equal((await visibleIds()).length, 1);
  await selectOption('Exact execution status', hostile);
  assert.equal((await visibleIds()).length, 1);
  assert.equal(await cdp.evaluate(`(${control('Exact execution status')}).selectedOptions[0].textContent`), hostile);
  await selectOption('Exact dispatch observation', hostile);
  assert.equal((await visibleIds()).length, 1);
  assert.equal(await cdp.evaluate(`(${control('Exact dispatch observation')}).selectedOptions[0].textContent`), hostile);
  assert.equal(await cdp.evaluate(`document.querySelectorAll('main img, main script').length`), 0);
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
  await selectOption('Exact dispatch observation', 'Unknown');
  assert.deepEqual(await visibleIds(), ['copy']);
  assert.deepEqual(await cdp.evaluate(`Array.from((${control('Exact dispatch observation')}).options, option => option.textContent)`), ['All dispatch observations','Unknown']);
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
  assert.deepEqual(await visibleIds(), [], 'Only an accepted refresh changes the detached dispatch predicate.');
  assert.deepEqual(await cells('copy'), ['unpublishedcopy','running','rejected','observed','1 ms','bytes: 99']);
  await selectOption('Exact dispatch observation', 'observed');
  assert.deepEqual(await visibleIds(), ['copy']);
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
