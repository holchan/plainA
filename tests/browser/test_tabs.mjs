import assert from 'node:assert/strict';
import { after, before, beforeEach, test } from 'node:test';
import { createServer } from 'node:http';
import { spawn } from 'node:child_process';
import { access, mkdtemp, readFile, rm, writeFile } from 'node:fs/promises';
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
const moduleURL = installedAssets ? '/tabs.js' : '/src/plaina/web/tabs.js';
const styleURL = installedAssets ? '/tabs.css' : '/src/plaina/web/tabs.css';
const delay = ms => new Promise(resolve => setTimeout(resolve, ms));
let server, browser, profile, cdp, fixtureOrigin;
let browserExited;
const browserErrors = [];
const workflow = process.env.PLAINA_WORKFLOW_TABS && JSON.parse(process.env.PLAINA_WORKFLOW_TABS);
const requests = [];

class CDP {
  constructor(socket) {
    this.socket = socket;
    this.sequence = 0;
    this.pending = new Map();
    socket.addEventListener('message', event => {
      const value = JSON.parse(event.data);
      if (value.method === 'Network.requestWillBeSent') requests.push(value.params.request.url);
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
  const source = await readFile(join(assets, 'tabs.js'));
  const css = await readFile(join(assets, 'tabs.css'));
  server = createServer((request, response) => {
    if (request.url === moduleURL) {
      response.writeHead(200, { 'Content-Type': 'text/javascript' });
      response.end(source);
    } else if (request.url === styleURL) {
      response.writeHead(200, { 'Content-Type': 'text/css' });
      response.end(css);
    } else if (request.url === '/') {
      response.writeHead(200, { 'Content-Type': 'text/html' });
      response.end(`<!doctype html><meta charset="utf-8"><link rel="stylesheet" href="${installedAssets ? './tabs.css' : styleURL}"><title>Workspace tabs fixture</title><main></main>`);
    } else {
      response.writeHead(404).end();
    }
  });
  server.listen(0, '127.0.0.1');
  await once(server, 'listening');
  fixtureOrigin = `http://127.0.0.1:${server.address().port}`;
  profile = await mkdtemp(join(tmpdir(), 'tabs-'));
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

beforeEach(async context => {
  const reopen = context.name === 'reopen saved workflow tabs';
  const origin = reopen ? workflow.origin : fixtureOrigin;
  if (reopen) await cdp.call('Network.enable');
  await cdp.call('Page.navigate', { url: `${origin}/` });
  await until(() => cdp.evaluate(`location.origin === ${JSON.stringify(origin)} && document.readyState === 'complete'`), 'Fixture failed to load.');
  if (reopen) {
    const {root} = await cdp.call('DOM.getDocument', {depth: 0});
    await until(async () => (await cdp.call('DOM.querySelector', {
      nodeId: root.nodeId, selector: 'main',
    })).nodeId, 'Installed workspace failed to mount.');
  }
  await cdp.evaluate(`(async () => {
    window.mountTabs = (await import(${JSON.stringify(moduleURL)})).mountTabs;
    window.initial = {tabs: [
      {id:'notes',title:'Notes', resource:{path:'notes.txt'}},
      {id:'flow',title:'Flow'}, {id:'results',title:'Results'},
    ], activeId:'notes', layout:{label:'Workspace'}};
    window.original = structuredClone(initial);
    function freeze(value) {
      if (value && typeof value === 'object') { Object.values(value).forEach(freeze); Object.freeze(value); }
    }
    freeze(initial);
    document.querySelector('main').innerHTML = '<button id="before">Before</button><div id="first"><p id="content">External draft</p></div><div id="second"></div><button id="after">After</button>';
    window.changes = [];
    window.view = mountTabs({container:document.querySelector('#first'), state:initial,
      onChange: next => changes.push(next)});
  })()`);
});

async function click(selector) {
  const point = await cdp.evaluate(`(() => {
    const element = document.querySelector(${JSON.stringify(selector)});
    element.scrollIntoView({block:'nearest', inline:'nearest'});
    const box = element.getBoundingClientRect();
    return {x:box.x + box.width / 2, y:box.y + box.height / 2};
  })()`);
  await cdp.call('Input.dispatchMouseEvent', {type:'mousePressed', ...point, button:'left', clickCount:1});
  await cdp.call('Input.dispatchMouseEvent', {type:'mouseReleased', ...point, button:'left', clickCount:1});
}

async function key(value, modifiers = 0) {
  const codes = {Tab:9, Enter:13, Escape:27, ' ':32, Home:36, End:35, ArrowLeft:37, ArrowUp:38, ArrowRight:39, ArrowDown:40, Delete:46};
  await cdp.call('Input.dispatchKeyEvent', {type:'keyDown', key:value,
    code:value === ' ' ? 'Space' : value, windowsVirtualKeyCode:codes[value], modifiers,
    ...(value === 'Enter' ? {text:'\r'} : value === ' ' ? {text:' '} : {})});
  await cdp.call('Input.dispatchKeyEvent', {type:'keyUp', key:value, modifiers});
}

const tab = id => `#first [role="tab"][data-id="${id}"]`;
const close = id => `#first [data-action="close"][data-id="${id}"]`;
const reopen = '#first [data-action="reopen"]';
const closeOthers = '#first [data-action="close-others"]';
const selected = () => cdp.evaluate(`document.querySelector('#first [aria-selected="true"]')?.dataset.id ?? null`);
const focused = () => cdp.evaluate(`[document.activeElement.dataset.action, document.activeElement.dataset.id]`);
const latest = () => cdp.evaluate('changes.at(-1)');
const order = (mount = '#first') => cdp.evaluate(`Array.from(
  document.querySelectorAll(${JSON.stringify(`${mount} [role="tab"]`)}), el => el.dataset.id)`);

async function requestWorkflow(path, body) {
  const response = await fetch(path, {
    method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body),
  });
  const data = await response.json();
  if (response.ok && body.port?.port === 'tabs') {
    if (window.strip) {
      window.strip.setState(data.value.value);
    } else {
      window.view.destroy();
      const container = document.createElement('main');
      container.id = 'first';
      document.body.replaceChildren(container);
      window.strip = window.mountTabs({container, state: data.value.value,
        onChange: next => window.changes.push(next)});
    }
  }
  return {status: response.status, data};
}

function observeStrip() {
  const tabs = [...document.querySelectorAll('.plaina-tabs [role="tab"]')];
  const active = document.querySelector('.plaina-tabs [role="tab"][aria-selected="true"]');
  return {
    headers: tabs.map(tab => ({id: tab.dataset.id, title: tab.textContent})),
    title: active.textContent,
    changes: window.changes.map(change => change.activeId),
    boxes: tabs.map(tab => {
      const {x, y, width, height} = tab.getBoundingClientRect();
      const hit = document.elementFromPoint(x + width / 2, y + height / 2);
      return {x, y, width, height, hit: hit === tab && tab.dataset.id};
    }),
  };
}

if (workflow) test('reopen saved workflow tabs', async () => {
  const {origin, roots, readers, failures, revision, screenshot} = workflow;
  const ids = roots.map(root => root.ref.object);
  const headers = roots.map(({ref, title}) => ({id: ref.object, title}));
  const expected = {tabs: headers, activeId: ids[1]};
  const {root} = await cdp.call('DOM.getDocument', {depth: 0});
  const {object} = await cdp.call('DOM.resolveNode', {nodeId: root.nodeId});
  async function inPage(callback, ...args) {
    const response = await cdp.call('Runtime.callFunctionOn', {
      objectId: object.objectId, functionDeclaration: callback.toString(),
      arguments: args.map(value => ({value})), awaitPromise: true, returnByValue: true,
    });
    if (response.exceptionDetails) {
      throw new Error(response.exceptionDetails.exception?.description || response.exceptionDetails.text);
    }
    return response.result.value;
  }
  const resolve = (name, port = 'tabs') => inPage(requestWorkflow, '/api/evaluate',
    {port: {node: readers[name], port}, frame: null});
  async function inspectSelection(index) {
    const {ref, child, revision} = roots[index];
    const id = await selected();
    assert.equal(id, ref.object);
    const result = await inPage(requestWorkflow, '/api/inspect', {workspace: ref.workspace, object: id});
    assert.equal(result.status, 200);
    assert.deepEqual(result.data.ref, ref);
    assert.equal(result.data.revision, revision);
    assert.deepEqual(result.data.body.children.workflow, child);
    const nested = await inPage(requestWorkflow, '/api/inspect', child);
    assert.equal(nested.status, 200);
    assert.deepEqual(nested.data.ref, child);
    assert.deepEqual(nested.data.body.owner, ref);
    return nested.data.body.children.external;
  }
  const result = await resolve('saved');
  assert.equal(result.status, 200, JSON.stringify(result.data));
  assert.deepEqual(result.data.value, {kind: 'json', value: expected});
  assert.equal(result.data.value.value.tabs[1].title, 'Report revised');
  assert.deepEqual((await resolve('saved', 'revision')).data.value, {kind: 'json', value: revision});
  assert.deepEqual((await resolve('saved', 'observed')).data.value,
    {kind: 'json', value: roots.map(({ref, revision}) => ({ref, revision}))});
  const rendered = await inPage(observeStrip);
  assert.deepEqual(rendered.headers, headers);
  assert.equal(rendered.title, 'Report revised');
  const {boxes} = rendered;
  assert.deepEqual(boxes.map(box => box.hit), ids);
  assert.ok(boxes.every(box => box.width > 0 && box.height > 0 && box.x >= 0 && box.y >= 0));
  assert.ok(boxes[0].x + boxes[0].width <= boxes[1].x);
  const image = await cdp.call('Page.captureScreenshot');
  await writeFile(screenshot, Buffer.from(image.data, 'base64'));
  const second = await inspectSelection(1);
  await click(tab(ids[0]));
  const first = await inspectSelection(0);
  assert.ok(first && second);
  assert.notDeepEqual(first, second);
  await key('ArrowRight');
  assert.deepEqual(await focused(), ['activate', ids[1]]);
  assert.deepEqual(await inspectSelection(1), second);
  await key('ArrowLeft');
  assert.deepEqual(await inspectSelection(0), first);
  for (const [name, [status, code]] of Object.entries(failures)) {
    const failure = await resolve(name);
    assert.equal(failure.status, status, JSON.stringify(failure));
    assert.deepEqual(Object.keys(failure.data), ['error']);
    assert.equal(failure.data.error.code, code);
    assert.deepEqual((await inPage(observeStrip)).headers, headers);
    assert.equal(await selected(), ids[0]);
  }
  assert.equal((await resolve('saved')).status, 200);
  assert.equal(await selected(), ids[1]);
  assert.deepEqual((await inPage(observeStrip)).changes, [ids[0], ids[1], ids[0]]);
  const paths = requests.map(url => {
    assert.equal(new URL(url).origin, origin);
    return new URL(url).pathname;
  });
  assert.ok(paths.includes('/tabs.js') && paths.includes('/tabs.css'));
  const api = paths.filter(path => path.startsWith('/api/'));
  assert.equal(api.filter(path => path === '/api/command').length, 0);
  assert.deepEqual([...new Set(api)], ['/api/evaluate', '/api/inspect']);
  console.log(JSON.stringify({origin, headers, boxes, api, screenshot}));
});

test('mount renders accessible literal titles without taking focus or changing caller state', async () => {
  assert.equal(await cdp.evaluate('changes.length'), 0);
  assert.deepEqual(await cdp.evaluate('initial'), await cdp.evaluate('original'));
  assert.equal(await selected(), 'notes');
  assert.equal(await cdp.evaluate(`getComputedStyle(document.querySelector('.plaina-tabs')).display`), 'flex');
  assert.equal(await cdp.evaluate(`getComputedStyle(document.querySelector('#before')).cursor`), 'default');
  assert.equal(await cdp.evaluate(`document.querySelector(${JSON.stringify(reopen)}).disabled`), true);
  assert.deepEqual(await cdp.evaluate(`Array.from(document.querySelectorAll('#first [role="tab"]'), el => [el.textContent, el.tabIndex])`),
    [['Notes',0],['Flow',-1],['Results',-1]]);
  await cdp.evaluate(`view.setState({tabs:[{id:'literal',title:'<img src=x onerror=alert(1)> & 漢字'}],activeId:'literal'})`);
  assert.equal(await cdp.evaluate(`document.querySelector('#first [role="tab"]').textContent`), '<img src=x onerror=alert(1)> & 漢字');
  assert.equal(await cdp.evaluate(`document.querySelector('#first [data-action="close"]').getAttribute('aria-label')`), 'Close <img src=x onerror=alert(1)> & 漢字');
  assert.equal(await cdp.evaluate(`document.querySelectorAll('#first img').length`), 0);
  assert.equal(await cdp.evaluate('changes.length'), 0);
});

test('real clicks activate once and preserve independent input and output snapshots', async () => {
  await click(tab('flow'));
  assert.deepEqual(await latest(), {tabs:[
    {id:'notes',title:'Notes',resource:{path:'notes.txt'}},
    {id:'flow',title:'Flow'},{id:'results',title:'Results'},
  ], activeId:'flow',layout:{label:'Workspace'}});
  assert.deepEqual(await focused(), ['activate','flow']);
  await click(tab('flow'));
  assert.equal(await cdp.evaluate('changes.length'), 1);
  await cdp.evaluate(`changes[0].tabs[0].resource.path = 'mutated'; changes[0].tabs.length = 0;`);
  await click(tab('notes'));
  assert.equal((await latest()).tabs[0].resource.path, 'notes.txt');
  assert.deepEqual(await cdp.evaluate('initial'), await cdp.evaluate('original'));
});

test('closing an inactive tab keeps selection; active close picks right then left then empty', async () => {
  await click(close('results'));
  assert.equal(await selected(), 'notes');
  assert.equal((await latest()).activeId, 'notes');
  await click(reopen);
  await click(tab('flow'));
  await click(close('flow'));
  assert.deepEqual((await latest()).tabs.map(tab => tab.id), ['notes','results']);
  assert.equal(await selected(), 'results');
  assert.deepEqual(await focused(), ['activate','results']);
  await click(close('results'));
  assert.equal(await selected(), 'notes');
  await click(close('notes'));
  assert.deepEqual(await latest(), {tabs:[],activeId:null,layout:{label:'Workspace'}});
  assert.deepEqual(await focused(), ['reopen',null]);
  assert.equal(await cdp.evaluate(`document.querySelector('#content').textContent`), 'External draft');
});

test('reopen restores the same identity, metadata and position in most recently closed order', async () => {
  await click(close('flow'));
  await click(close('notes'));
  await click(reopen);
  assert.deepEqual((await latest()).tabs, [
    {id:'notes',title:'Notes',resource:{path:'notes.txt'}},{id:'results',title:'Results'},
  ]);
  assert.deepEqual(await focused(), ['activate','notes']);
  await click(reopen);
  assert.deepEqual((await latest()).tabs.map(tab => tab.id), ['notes','flow','results']);
  assert.equal(await selected(), 'flow');
  assert.equal(await cdp.evaluate(`document.querySelector(${JSON.stringify(reopen)}).disabled`), true);
  await click(reopen);
  assert.equal(await cdp.evaluate('changes.length'), 4);
});

test('keyboard navigation wraps, activates and keeps focus; Delete and Enter close and reopen', async () => {
  await click('#before');
  await key('Tab');
  assert.deepEqual(await focused(), ['activate','notes']);
  for (const [value,id] of [['ArrowLeft','results'],['ArrowRight','notes'],['End','results'],['Home','notes'],['ArrowRight','flow']]) {
    await key(value);
    assert.equal(await selected(), id);
    assert.deepEqual(await focused(), ['activate',id]);
  }
  await key('Delete');
  assert.equal(await selected(), 'results');
  assert.deepEqual(await focused(), ['activate','results']);
  await key('Tab');
  assert.deepEqual(await focused(), ['close','results']);
  await key('Enter');
  assert.equal(await selected(), 'notes');
  await key('Tab');
  await key(' ');
  assert.equal(await selected(), null);
  assert.deepEqual(await focused(), ['reopen',null]);
  await key('Enter');
  assert.equal(await selected(), 'notes');
  assert.deepEqual(await focused(), ['activate','notes']);
});

test('ArrowRight focuses an already active target after a host update without publishing a change', async () => {
  await click(tab('notes'));
  await cdp.evaluate(`view.setState({...original, activeId:'flow'});`);
  assert.equal(await selected(), 'flow');
  assert.deepEqual(await focused(), ['activate','notes']);
  assert.equal(await cdp.evaluate('changes.length'), 0);
  await key('ArrowRight');
  assert.equal(await selected(), 'flow');
  assert.deepEqual(await focused(), ['activate','flow']);
  assert.equal(await cdp.evaluate('changes.length'), 0);
});

test('Home focuses an already active first tab after a host update without publishing a change', async () => {
  await click(tab('flow'));
  await cdp.evaluate(`view.setState(original);`);
  assert.equal(await selected(), 'notes');
  assert.deepEqual(await focused(), ['activate','flow']);
  assert.equal(await cdp.evaluate('changes.length'), 1);
  await key('Home');
  assert.equal(await selected(), 'notes');
  assert.deepEqual(await focused(), ['activate','notes']);
  assert.equal(await cdp.evaluate('changes.length'), 1);
});

// Independent expected data, including metadata on both the closed and open tabs.
const keyInput = {tabs:[
  {id:'notes',title:'Notes',resource:{path:'notes.txt'},metadata:{draft:['kept',null]}},
  {id:'flow',title:'Flow',metadata:{zoom:2}},
  {id:'results',title:'Results',metadata:{rows:[1,2]}},
  {id:'archive',title:'Archive',metadata:{saved:false}},
], activeId:'results', layout:{label:'Workspace', panes:[1,2]}};
const fencedKeys = [
  ['ArrowLeft',0,['flow','results','archive'],'flow'],
  ['ArrowRight',0,['flow','results','archive'],'archive'],
  ['Home',0,['flow','results','archive'],'flow'],
  ['End',0,['flow','results','archive'],'archive'],
  ['Delete',0,['flow','archive'],'archive'],
  ['ArrowLeft',10,['results','flow','archive'],'results'],
  ['ArrowRight',10,['flow','archive','results'],'results'],
];
const expectedKeyState = (ids, activeId) => ({...keyInput,
  tabs:ids.map(id => keyInput.tabs.find(item => item.id === id)), activeId});

async function prepareKeyFence() {
  await cdp.evaluate(`view.destroy();
    window.keyInput = ${JSON.stringify(keyInput)};
    function freeze(value) {
      if (value && typeof value === 'object') { Object.values(value).forEach(freeze); Object.freeze(value); }
    }
    freeze(keyInput);
    window.hostMode = 'accept';
    view = mountTabs({container:document.querySelector('#first'),state:keyInput,
      onChange: next => {changes.push(next); view.setState(hostMode === 'override' ? keyInput : next);}});`);
  await click(close('notes')); // Known history entry, distinct from the focused tab.
  await click('#before');
  await key('Tab');
  assert.deepEqual(await focused(), ['activate','results']);
  await cdp.evaluate(`changes.length = 0;
    window.heldHeader = document.activeElement;
    window.heldDOM = document.querySelector('#first').innerHTML;
    window.observedKeys = [];
    document.addEventListener('keydown', event => observedKeys.push({
      key:event.key, cancelled:event.defaultPrevented, trusted:event.isTrusted}));`);
}

async function assertKeyFence(activeId = 'results') {
  assert.deepEqual(await order(), ['flow','results','archive']);
  assert.equal(await selected(), activeId);
  assert.deepEqual(await focused(), ['activate',activeId]);
  assert.equal(await cdp.evaluate('changes.length'), 0);
  assert.deepEqual(await cdp.evaluate('keyInput'), keyInput);
  assert.deepEqual(await cdp.evaluate(`(() => {
    function frozen(value) { return !value || typeof value !== 'object'
      || (Object.isFrozen(value) && Object.values(value).every(frozen)); }
    return [document.activeElement === heldHeader,
      document.querySelector('#first').innerHTML === heldDOM, frozen(keyInput)];
  })()`), [true,true,true]);
}

async function assertKnownReopen() {
  await click(reopen);
  assert.deepEqual(await latest(), {...keyInput, activeId:'notes'});
  assert.deepEqual(await order(), ['notes','flow','results','archive']);
  assert.equal(await selected(), 'notes');
  assert.deepEqual(await focused(), ['activate','notes']);
  assert.equal(await cdp.evaluate('changes.length'), 1);
  assert.equal(await cdp.evaluate(`document.querySelector(${JSON.stringify(reopen)}).disabled`), true);
}

for (const [value,modifiers,ids,activeId] of fencedKeys) {
  test(`host-cancelled ${modifiers ? 'Ctrl+Shift+' : ''}${value} preserves tabs and recovers once`, async () => {
    await prepareKeyFence();
    await cdp.evaluate(`window.cancelKey = event => event.preventDefault();
      document.querySelector('#first').addEventListener('keydown', cancelKey, true);`);
    await key(value, modifiers);
    await assertKeyFence();
    assert.deepEqual(await cdp.evaluate('observedKeys'), [{key:value,cancelled:true,trusted:true}]);
    // This readback proves the refused key left the complete open state and exact history intact.
    await assertKnownReopen();
    await click(close('notes'));
    await click(tab('results'));
    await cdp.evaluate(`changes.length = 0;
      document.querySelector('#first').removeEventListener('keydown', cancelKey, true);`);
    await key(value, modifiers);
    assert.deepEqual(await order(), ids);
    assert.equal(await selected(), activeId);
    assert.deepEqual(await focused(), ['activate',activeId]);
    assert.deepEqual(await latest(), expectedKeyState(ids, activeId));
    assert.equal(await cdp.evaluate('changes.length'), 1);
    assert.deepEqual(await cdp.evaluate('keyInput'), keyInput);
  });
}

test('injected composition lifecycle fences real CDP keys and ends without remounting', async () => {
  await prepareKeyFence();
  await cdp.evaluate(`document.activeElement.dispatchEvent(new CompositionEvent('compositionstart', {bubbles:true}));`);
  for (const [value,modifiers] of fencedKeys) {
    await key(value, modifiers);
    await assertKeyFence();
  }
  assert.deepEqual(await cdp.evaluate('observedKeys'), fencedKeys.map(([key]) => ({key,cancelled:false,trusted:true})));
  await cdp.evaluate(`document.activeElement.dispatchEvent(new CompositionEvent('compositionend', {bubbles:true}));`);
  await key('ArrowRight', 10);
  assert.deepEqual(await latest(), expectedKeyState(['flow','archive','results'], 'results'));
  assert.deepEqual(await order(), ['flow','archive','results']);
  assert.deepEqual(await focused(), ['activate','results']);
  assert.equal(await cdp.evaluate('changes.length'), 1);
  await key('ArrowLeft', 10);
  await cdp.evaluate('changes.length = 0');
  await assertKnownReopen();
  await cdp.evaluate('changes.length = 0; hostMode = "override"');
  await key('ArrowRight', 10);
  assert.deepEqual(await latest(), expectedKeyState(['flow','notes','results','archive'], 'notes'));
  assert.deepEqual(await order(), ['notes','flow','results','archive']);
  assert.equal(await selected(), 'results');
  assert.deepEqual(await focused(), ['activate','notes']);
  assert.equal(await cdp.evaluate('changes.length'), 1);
  await cdp.evaluate('hostMode = "accept"');
  await key('ArrowRight', 10);
  assert.deepEqual(await latest(), expectedKeyState(['flow','notes','results','archive'], 'results'));
  assert.deepEqual(await order(), ['flow','notes','results','archive']);
  assert.equal(await selected(), 'results');
  assert.deepEqual(await focused(), ['activate','notes']);
  assert.equal(await cdp.evaluate('changes.length'), 2);
});

for (const update of ['unchanged host setState', 'internal pointer activation']) {
  test(`injected composition survives ${update} and fences real keys until recovery`, async () => {
    await prepareKeyFence();
    await cdp.evaluate(`document.activeElement.dispatchEvent(new CompositionEvent('compositionstart', {bubbles:true}));`);
    const activeId = update === 'unchanged host setState' ? 'results' : 'flow';
    if (update === 'unchanged host setState') {
      await cdp.evaluate(`view.setState({...keyInput, tabs:keyInput.tabs.slice(1)});`);
      assert.equal(await cdp.evaluate('changes.length'), 0);
    } else {
      await click(tab('flow'));
      assert.deepEqual(await latest(), expectedKeyState(['flow','results','archive'], 'flow'));
      assert.equal(await cdp.evaluate('changes.length'), 1);
    }
    assert.deepEqual(await order(), ['flow','results','archive']);
    assert.equal(await selected(), activeId);
    assert.deepEqual(await focused(), ['activate',activeId]);
    // Retain the new header: every refused key must keep its exact DOM and focus.
    await cdp.evaluate(`changes.length = 0; observedKeys.length = 0;
      heldHeader = document.activeElement;
      heldDOM = document.querySelector('#first').innerHTML;`);
    for (const [value,modifiers] of fencedKeys) {
      await key(value, modifiers);
      await assertKeyFence(activeId);
    }
    assert.deepEqual(await cdp.evaluate('observedKeys'), fencedKeys.map(([key]) => ({key,cancelled:false,trusted:true})));
    if (update === 'unchanged host setState') {
      await cdp.evaluate(`document.activeElement.dispatchEvent(new CompositionEvent('compositionend', {bubbles:true}));`);
    } else {
      await click('#before');
      await key('Tab'); // Actual focus departure clears the lifecycle without compositionend.
      assert.deepEqual(await focused(), ['activate','flow']);
    }
    await key('ArrowRight', 10);
    const moved = activeId === 'results' ? ['flow','archive','results'] : ['results','flow','archive'];
    assert.deepEqual(await latest(), expectedKeyState(moved, activeId));
    assert.deepEqual(await order(), moved);
    assert.equal(await selected(), activeId);
    assert.deepEqual(await focused(), ['activate',activeId]);
    assert.equal(await cdp.evaluate('changes.length'), 1);
    await key('ArrowLeft', 10);
    assert.deepEqual(await latest(), expectedKeyState(['flow','results','archive'], activeId));
    assert.equal(await cdp.evaluate('changes.length'), 2);
    await cdp.evaluate('changes.length = 0');
    await assertKnownReopen();
    assert.deepEqual(await cdp.evaluate('keyInput'), keyInput);
  });
}

for (const signal of ['isComposing','keyCode 229','AltGraph']) {
  test(`injected ${signal} keys preserve state, propagation and history with real-key recovery`, async () => {
    await prepareKeyFence();
    for (const [value,modifiers] of fencedKeys) {
      // These are synthetic signal checks, not hardware IME or AltGraph conformance.
      await cdp.evaluate(`(() => {
        const event = new KeyboardEvent('keydown', {key:${JSON.stringify(value)},
          bubbles:true, cancelable:true, ctrlKey:${Boolean(modifiers)}, shiftKey:${Boolean(modifiers)},
          isComposing:${signal === 'isComposing'}, keyCode:${signal === 'keyCode 229' ? 229 : 0},
          modifierAltGraph:${signal === 'AltGraph'}});
        document.activeElement.dispatchEvent(event);
      })()`);
      await assertKeyFence();
    }
    assert.deepEqual(await cdp.evaluate('observedKeys'), fencedKeys.map(([key]) => ({key,cancelled:false,trusted:false})));
    await key('ArrowRight');
    assert.deepEqual(await latest(), expectedKeyState(['flow','results','archive'], 'archive'));
    assert.equal(await cdp.evaluate('changes.length'), 1);
    assert.deepEqual(await order(), ['flow','results','archive']);
    assert.equal(await selected(), 'archive');
    assert.deepEqual(await focused(), ['activate','archive']);
    await key('ArrowLeft');
    await cdp.evaluate('changes.length = 0');
    await assertKnownReopen();
  });
}

test('composition recovers on focus departure, stays local to a mount and is inert after destroy', async () => {
  await prepareKeyFence();
  await cdp.evaluate(`window.otherChanges = [];
    window.other = mountTabs({container:document.querySelector('#second'),state:initial,
      onChange: next => otherChanges.push(next)});
    // No focus departure in the first strip: starting a lifecycle there cannot fence the second.
    document.querySelector('#first [role="tab"]').dispatchEvent(new CompositionEvent('compositionstart', {bubbles:true}));`);
  // Tab stays inside the first mount; composition must still fence the header on return.
  await key('Tab');
  assert.deepEqual(await focused(), ['close','results']);
  await key('Tab', 8);
  await key('Delete');
  await assertKeyFence();
  // Focus outside resets the first lifecycle even without compositionend.
  await click('#before');
  await key('Tab');
  await key('ArrowRight', 10);
  assert.deepEqual(await latest(), expectedKeyState(['flow','archive','results'], 'results'));
  assert.equal(await cdp.evaluate('changes.length'), 1);
  await click('#after');
  await key('Tab', 8);
  assert.deepEqual(await focused(), ['close-others',null]);
  await key('Tab', 8); // Active close button of the second mount.
  await key('Tab', 8); // Its active header.
  assert.equal(await cdp.evaluate(`document.activeElement.closest('.plaina-tabs').parentElement.id`), 'second');
  await cdp.evaluate(`document.querySelector('#first [role="tab"]').dispatchEvent(new CompositionEvent('compositionstart', {bubbles:true}));`);
  await key('ArrowRight');
  assert.deepEqual(await order('#second'), ['notes','flow','results']);
  assert.equal(await cdp.evaluate('otherChanges.at(-1).activeId'), 'flow');
  assert.equal(await cdp.evaluate('otherChanges.length'), 1);
  assert.deepEqual(await order(), ['flow','archive','results']);
  await cdp.evaluate(`window.retained = document.querySelector('#first .plaina-tabs'); view.destroy();
    document.querySelector('#first').append(retained);
    retained.dispatchEvent(new CompositionEvent('compositionend', {bubbles:true}));`);
  await click('#before');
  await key('Tab');
  await cdp.evaluate(`document.activeElement.dispatchEvent(new CompositionEvent('compositionstart', {bubbles:true}));
    document.activeElement.dispatchEvent(new CompositionEvent('compositionend', {bubbles:true}));`);
  for (const [value,modifiers] of fencedKeys) await key(value, modifiers);
  await click(close('results'));
  await click(reopen);
  assert.deepEqual(await order(), ['flow','archive','results']);
  assert.equal(await cdp.evaluate('changes.length'), 1);
  assert.equal(await cdp.evaluate('otherChanges.length'), 1);
});

test('Ctrl+Shift arrows move one position without wrapping, preserving selection and detached snapshots', async () => {
  await click(tab('notes'));
  await key('ArrowLeft', 10);
  assert.equal(await cdp.evaluate('changes.length'), 0);
  assert.deepEqual(await order(), ['notes','flow','results']);
  await key('ArrowRight', 10);
  assert.deepEqual(await order(), ['flow','notes','results']);
  assert.deepEqual(await latest(), {tabs:[
    {id:'flow',title:'Flow'}, {id:'notes',title:'Notes',resource:{path:'notes.txt'}},
    {id:'results',title:'Results'},
  ], activeId:'notes',layout:{label:'Workspace'}});
  assert.deepEqual(await focused(), ['activate','notes']);
  assert.equal(await cdp.evaluate('changes.length'), 1);
  await cdp.evaluate(`changes[0].tabs[1].resource.path = 'callback mutation';
    changes[0].layout.label = 'callback mutation'; changes[0].tabs.reverse();`);
  await key('ArrowRight', 10);
  assert.deepEqual(await order(), ['flow','results','notes']);
  const atEnd = await latest();
  assert.equal(atEnd.tabs[2].resource.path, 'notes.txt');
  assert.deepEqual(atEnd.layout, {label:'Workspace'});
  await key('ArrowRight', 10);
  assert.equal(await cdp.evaluate('changes.length'), 2);
  assert.deepEqual(await latest(), atEnd);
  assert.deepEqual(await focused(), ['activate','notes']);
  await key('ArrowLeft', 10);
  assert.deepEqual(await order(), ['flow','notes','results']);
  await key('ArrowLeft', 10);
  assert.deepEqual(await latest(), await cdp.evaluate('original'));
  assert.equal(await cdp.evaluate('changes.length'), 4);
  assert.equal(await selected(), 'notes');
  assert.deepEqual(await cdp.evaluate('initial'), await cdp.evaluate('original'));
  assert.equal(await cdp.evaluate(`document.querySelector('#content').textContent`), 'External draft');
});

test('reordering an inactive focused header survives authoritative and rejected host replacements', async () => {
  await click(close('results'));
  await cdp.evaluate(`view.setState({...original, tabs:[original.tabs[1], original.tabs[0]], activeId:'flow'});`);
  assert.deepEqual(await focused(), ['activate','notes']);
  await key('ArrowLeft', 10);
  assert.deepEqual(await order(), ['notes','flow']);
  assert.equal(await selected(), 'flow');
  assert.deepEqual(await focused(), ['activate','notes']);
  assert.equal(await cdp.evaluate('changes.length'), 2);
  assert.deepEqual(await cdp.evaluate(`(() => {
    const header = document.activeElement;
    try { view.setState({...original, tabs:[original.tabs[0],original.tabs[0]]}); }
    catch (error) { return [error instanceof TypeError, document.activeElement === header]; }
    return [false,false];
  })()`), [true,true]);
  assert.deepEqual(await order(), ['notes','flow']);
  assert.equal(await cdp.evaluate('changes.length'), 2);
  await key('ArrowRight', 10);
  assert.deepEqual(await order(), ['flow','notes']);
  assert.equal(await selected(), 'flow');
  await click(reopen);
  assert.deepEqual(await order(), ['flow','notes','results']);
  assert.equal(await cdp.evaluate('changes.length'), 4);
});

test('closing a moved header records its current index and reopening clamps it after a host replacement', async () => {
  await click(tab('notes'));
  await key('ArrowRight', 10);
  await key('ArrowRight', 10);
  await key('Delete');
  assert.deepEqual(await order(), ['flow','results']);
  await click(reopen);
  assert.deepEqual(await order(), ['flow','results','notes']);
  assert.deepEqual((await latest()).tabs[2], {id:'notes',title:'Notes',resource:{path:'notes.txt'}});
  assert.deepEqual(await focused(), ['activate','notes']);
  await key('Delete');
  await cdp.evaluate(`view.setState({...original, tabs:[original.tabs[1]], activeId:'flow'});`);
  await click(reopen);
  assert.deepEqual(await order(), ['flow','notes']);
  assert.equal(await selected(), 'notes');
  assert.deepEqual((await latest()).tabs[1], {id:'notes',title:'Notes',resource:{path:'notes.txt'}});
  assert.equal(await cdp.evaluate('changes.length'), 6);
});

test('a synchronous host accepts or overrides reordered snapshots silently while focus follows the stable ID', async () => {
  await cdp.evaluate(`view.destroy(); window.override = false;
    view = mountTabs({container:document.querySelector('#first'),state:initial,
      onChange: next => {changes.push(next); view.setState(override ? {...original, activeId:'results'} : next);}});`);
  await click(tab('notes'));
  await key('ArrowRight', 10);
  assert.deepEqual(await order(), ['flow','notes','results']);
  assert.equal(await cdp.evaluate('changes.length'), 1);
  assert.deepEqual(await focused(), ['activate','notes']);
  await cdp.evaluate('override = true');
  await key('ArrowRight', 10);
  assert.deepEqual((await latest()).tabs.map(item => item.id), ['flow','results','notes']);
  assert.deepEqual(await order(), ['notes','flow','results']);
  assert.equal(await selected(), 'results');
  assert.deepEqual(await focused(), ['activate','notes']);
  assert.equal(await cdp.evaluate('changes.length'), 2);
  await key('ArrowLeft', 10);
  assert.equal(await cdp.evaluate('changes.length'), 2);
});

test('unsupported modifiers and keys, close buttons and unrelated typing controls do not reorder tabs', async () => {
  await click(tab('notes'));
  // CDP modifiers: Alt=1, Control=2, Meta=4, Shift=8.
  for (const modifiers of [1,2,4,3,6,9,11,12,14,15]) {
    await key('ArrowRight', modifiers);
    await key('ArrowLeft', modifiers);
  }
  for (const value of ['Home','End','Delete']) await key(value, 10);
  await click(close('flow'));
  await click(reopen);
  await key('Tab'); // The active header's close button.
  assert.deepEqual(await focused(), ['close','flow']);
  await key('ArrowLeft', 10);
  await key('ArrowRight', 10);
  await cdp.evaluate(`document.querySelector('#content').innerHTML =
    '<input id="draft" value="Unsent draft"><textarea id="text">Other draft</textarea><div id="editable" contenteditable="true">Editable draft</div>';`);
  for (const selector of ['#draft','#text','#editable',reopen,'#after']) {
    await click(selector);
    await key('ArrowRight', 10);
    await key('ArrowLeft', 10);
  }
  await click('#draft');
  await cdp.call('Input.insertText', {text:' typed'});
  assert.match(await cdp.evaluate(`document.querySelector('#draft').value`), / typed/);
  assert.deepEqual(await order(), ['notes','flow','results']);
  assert.equal(await cdp.evaluate('changes.length'), 2);
});

test('reorder keeps the moved focused header visible in an overflowing strip in both directions', async () => {
  await cdp.evaluate(`document.querySelector('#first').style.width = '500px';
    view.setState({tabs:Array.from({length:8}, (_,i) => ({id:'view'+i,title:'Workspace '+i})), activeId:'view0'});`);
  await click(tab('view0'));
  const geometry = () => cdp.evaluate(`(() => {
    const list = document.querySelector('#first [role="tablist"]');
    const viewport = list.getBoundingClientRect();
    const header = document.activeElement.getBoundingClientRect();
    return {left:header.left, right:header.right, viewportLeft:viewport.left,
      viewportRight:viewport.left + list.clientWidth, scroll:list.scrollLeft,
      scrollWidth:list.scrollWidth, width:list.clientWidth};
  })()`);
  const start = await geometry();
  assert.ok(start.scrollWidth > start.width, 'Fixture must overflow');
  for (let i = 0; i < 7; i++) {
    await key('ArrowRight', 10);
    assert.deepEqual(await focused(), ['activate','view0']);
    const box = await geometry();
    assert.ok(box.left >= box.viewportLeft - 1 && box.right <= box.viewportRight + 1,
      `Moved header must be visible: ${JSON.stringify(box)}`);
  }
  const end = await geometry();
  assert.ok(end.scroll > start.scroll, 'Moving right must scroll the overflowing strip');
  assert.deepEqual(await order(), ['view1','view2','view3','view4','view5','view6','view7','view0']);
  for (let i = 0; i < 7; i++) {
    await key('ArrowLeft', 10);
    assert.deepEqual(await focused(), ['activate','view0']);
    const box = await geometry();
    assert.ok(box.left >= box.viewportLeft - 1 && box.right <= box.viewportRight + 1,
      `Moved header must be visible: ${JSON.stringify(box)}`);
  }
  assert.ok((await geometry()).scroll < end.scroll, 'Moving left must scroll back');
  assert.equal(await selected(), 'view0');
  assert.equal(await cdp.evaluate('changes.length'), 14);
});

test('setState is silent, preserves internal focus, validates atomically and removes duplicate reopen identities', async () => {
  await click(close('flow'));
  await click(close('notes'));
  await cdp.evaluate(`window.next = {tabs:[{id:'flow',title:'Renamed'},{id:'results',title:'Results'}],activeId:'results'};
    view.setState(next); next.tabs[0].title = 'Host mutation';`);
  assert.equal(await cdp.evaluate(`document.querySelector('#first [data-id="flow"]').textContent`), 'Renamed');
  assert.deepEqual(await focused(), ['activate','results']);
  assert.equal(await cdp.evaluate('changes.length'), 2);
  await click(reopen);
  assert.deepEqual((await latest()).tabs.map(tab => tab.id), ['notes','flow','results']);
  assert.equal(await cdp.evaluate(`document.querySelector(${JSON.stringify(reopen)}).disabled`), true);
  for (const state of [null, {tabs:[],activeId:'missing'}, {tabs:[{id:'a',title:'A'}],activeId:null},
    {tabs:[{id:'a',title:'A'},{id:'a',title:'B'}],activeId:'a'}, {tabs:[{id:'a',title:3}],activeId:'a'}]) {
    assert.equal(await cdp.evaluate(`(() => {try {view.setState(${JSON.stringify(state)}); return false;} catch (error) {return error instanceof TypeError;}})()`), true);
  }
  assert.equal(await selected(), 'notes');
  assert.equal(await cdp.evaluate('changes.length'), 3);
  await click('#after');
  await cdp.evaluate(`view.setState({tabs:[],activeId:null})`);
  assert.equal(await cdp.evaluate('document.activeElement.id'), 'after');
});

test('mount and setState reject non-JSON data atomically, preserving focus and reopen history', async () => {
  await click(close('flow'));
  await click(close('notes'));
  const invalidValues = [
    ['Map', "new Map([['path','notes.txt']])"],
    ['Set', "new Set(['notes'])"],
    ['Date', "new Date('2026-01-01T00:00:00Z')"],
    ['RegExp', '/notes/'],
    ['typed array', 'new Uint8Array([1,2])'],
    ['class instance', "new (class Resource { path = 'notes.txt'; })()"],
    ['boxed string', "new String('notes')"],
    ['undefined', 'undefined'],
    ['function', '() => 1'],
    ['symbol', "Symbol('notes')"],
    ['BigInt', '1n'],
    ['NaN', 'NaN'],
    ['infinity', 'Infinity'],
    ['negative infinity', '-Infinity'],
    ['cycle', '(() => { const value = {}; value.self = value; return value; })()'],
    ['sparse array', 'Array(2)'],
    ['array property', "Object.assign([], {path:'notes.txt'})"],
    ['symbol key', "{[Symbol('path')]:'notes.txt'}"],
    ['nonenumerable property', "Object.defineProperty({}, 'path', {value:'notes.txt'})"],
    ['accessor', "{get path() { window.getterCalls++; return 'notes.txt'; }}"],
  ];
  await cdp.evaluate(`window.getterCalls = 0;
    document.querySelector('#second').textContent = 'External host content';
    window.beforeRejection = document.querySelector('main').innerHTML;
    window.beforeFocus = document.activeElement;
    window.beforeTab = document.querySelector('#first [role="tab"]');`);
  for (const [label, expression] of invalidValues) {
    // Construct these values in the browser; JSON transport would erase the defect.
    for (const field of ['metadata', 'tabMetadata']) {
      assert.deepEqual(await cdp.evaluate(`(() => {
        const state = structuredClone(original);
        const value = {nested:[${expression}]};
        if (${JSON.stringify(field)} === 'metadata') state.metadata = value;
        else state.tabs[0].metadata = value;
        function rejects(action) {
          try { action(); return false; } catch (error) { return error instanceof TypeError; }
        }
        const mountRejected = rejects(() => mountTabs({
          container:document.querySelector('#second'), state, onChange: next => changes.push(next),
        }));
        const replacementRejected = rejects(() => view.setState(state));
        return {mountRejected, replacementRejected,
          sameDOM:document.querySelector('main').innerHTML === beforeRejection,
          sameTab:document.querySelector('#first [role="tab"]') === beforeTab,
          sameFocus:document.activeElement === beforeFocus,
          notifications:changes.length, getterCalls};
      })()`), {mountRejected:true, replacementRejected:true, sameDOM:true,
        sameTab:true, sameFocus:true, notifications:2, getterCalls:0}, `${label} in ${field}`);
    }
  }
  await click(reopen);
  assert.deepEqual((await latest()).tabs.map(tab => tab.id), ['notes','results']);
  await click(reopen);
  assert.deepEqual((await latest()).tabs.map(tab => tab.id), ['notes','flow','results']);
  assert.equal(await cdp.evaluate('changes.length'), 4);
  assert.equal(await cdp.evaluate(`document.querySelector(${JSON.stringify(reopen)}).disabled`), true);
});

test('JSON metadata round-trips without losing values across mount, setState and user changes', async () => {
  const expected = {text:'漢字', empty:'', enabled:false, absent:null, count:0,
    fraction:-2.5, nested:[true, null, {path:'notes.txt'}], ['__proto__']:{label:'data'}};
  await cdp.evaluate(`view.destroy();
    window.jsonState = structuredClone(original);
    jsonState.metadata = JSON.parse(${JSON.stringify(JSON.stringify(expected))});
    jsonState.tabs[0].metadata = Object.assign(Object.create(null), {path:'notes.txt'});
    window.expectedJSON = JSON.stringify(jsonState);
    view = mountTabs({container:document.querySelector('#first'), state:jsonState,
      onChange: next => changes.push(next)});
    view.setState(jsonState);
    jsonState.metadata.nested[2].path = 'host mutation';`);
  assert.equal(await cdp.evaluate('changes.length'), 0);
  await click(tab('notes'));
  await key('ArrowRight', 10);
  assert.deepEqual((await latest()).metadata, expected);
  assert.deepEqual((await latest()).tabs[1].metadata, {path:'notes.txt'});
  await key('ArrowLeft', 10);
  assert.equal(await cdp.evaluate('JSON.stringify(changes.at(-1)) === expectedJSON'), true);
  await click(close('notes'));
  await click(reopen);
  assert.deepEqual((await latest()).metadata, expected);
  assert.deepEqual((await latest()).tabs[0].metadata, {path:'notes.txt'});
  assert.equal(await cdp.evaluate('JSON.stringify(changes.at(-1)) === expectedJSON'), true);
});

test('multiple mounts isolate history, callbacks and cleanup while keeping host content', async () => {
  await cdp.evaluate(`window.otherChanges = [];
    window.other = mountTabs({container:document.querySelector('#second'),state:initial,onChange: next => otherChanges.push(next)});`);
  await click(tab('notes'));
  await key('ArrowRight', 10);
  assert.deepEqual(await order(), ['flow','notes','results']);
  assert.deepEqual(await order('#second'), ['notes','flow','results']);
  await click(close('flow'));
  assert.equal(await cdp.evaluate(`document.querySelector('#second [data-action="reopen"]').disabled`), true);
  assert.equal(await cdp.evaluate('otherChanges.length'), 0);
  await cdp.evaluate(`window.detached = document.querySelector('#first .plaina-tabs'); view.destroy(); view.destroy();
    view.setState({tabs:[],activeId:null});
    document.querySelector('#first').append(detached);`);
  // Reattach the destroyed DOM to exercise real input against aborted listeners.
  await click(tab('notes'));
  await key('ArrowRight', 10);
  await key('Delete');
  await click(close('notes'));
  assert.deepEqual(await order(), ['notes','results']);
  assert.equal(await cdp.evaluate('changes.length'), 2);
  await cdp.evaluate('detached.remove()');
  assert.equal(await cdp.evaluate(`document.querySelector('#content').textContent`), 'External draft');
  assert.equal(await cdp.evaluate(`document.querySelector('#first .plaina-tabs')`), null);
  await click('#second [data-action="close"][data-id="notes"]');
  assert.equal(await cdp.evaluate('otherChanges.at(-1).activeId'), 'flow');
  await click('#second [data-action="reopen"]');
  assert.equal(await cdp.evaluate('otherChanges.at(-1).activeId'), 'notes');
});

test('a synchronous host can accept updates with setState without repeated notifications or lost reopen history', async () => {
  await cdp.evaluate(`view.destroy(); changes = [];
    view = mountTabs({container:document.querySelector('#first'),state:initial,
      onChange: next => {changes.push(next); view.setState(next);}});`);
  await click(close('notes'));
  await click(reopen);
  assert.equal(await cdp.evaluate('changes.length'), 2);
  assert.equal(await selected(), 'notes');
  assert.deepEqual(await focused(), ['activate','notes']);
});

// These complete expected snapshots are authored independently of DOM order and
// the component's insertion calculation. Unicode is literal, including metadata.
const pointerInput = {tabs:[
  {id:'notes',title:'Notes 漢字',resource:{path:'草稿.txt'},metadata:{draft:['é',null]}},
  {id:'flow',title:'Flow 🧭',config:{zoom:2}},
  {id:'results',title:'<Results> Ω',metadata:{rows:[1,2]}},
  {id:'archive',title:'Archive café',history:{saved:false}},
],activeId:'results',layout:{label:'作業 🗂',panes:[1,2]}};
const pointerRight = {tabs:[
  {id:'flow',title:'Flow 🧭',config:{zoom:2}},
  {id:'results',title:'<Results> Ω',metadata:{rows:[1,2]}},
  {id:'archive',title:'Archive café',history:{saved:false}},
  {id:'notes',title:'Notes 漢字',resource:{path:'草稿.txt'},metadata:{draft:['é',null]}},
],activeId:'results',layout:{label:'作業 🗂',panes:[1,2]}};
const pointerLeft = {tabs:[
  {id:'archive',title:'Archive café',history:{saved:false}},
  {id:'notes',title:'Notes 漢字',resource:{path:'草稿.txt'},metadata:{draft:['é',null]}},
  {id:'flow',title:'Flow 🧭',config:{zoom:2}},
  {id:'results',title:'<Results> Ω',metadata:{rows:[1,2]}},
],activeId:'results',layout:{label:'作業 🗂',panes:[1,2]}};
const pointerActiveLeft = {tabs:[
  {id:'results',title:'<Results> Ω',metadata:{rows:[1,2]}},
  {id:'notes',title:'Notes 漢字',resource:{path:'草稿.txt'},metadata:{draft:['é',null]}},
  {id:'flow',title:'Flow 🧭',config:{zoom:2}},
  {id:'archive',title:'Archive café',history:{saved:false}},
],activeId:'results',layout:{label:'作業 🗂',panes:[1,2]}};
const pointerClicked = {tabs:[
  {id:'notes',title:'Notes 漢字',resource:{path:'草稿.txt'},metadata:{draft:['é',null]}},
  {id:'flow',title:'Flow 🧭',config:{zoom:2}},
  {id:'results',title:'<Results> Ω',metadata:{rows:[1,2]}},
  {id:'archive',title:'Archive café',history:{saved:false}},
],activeId:'notes',layout:{label:'作業 🗂',panes:[1,2]}};

async function preparePointer(hostMode = 'local') {
  await cdp.evaluate(`view.destroy();
    // Observe actual animation ownership, without replacing the browser scheduler.
    window.pendingFrames = new Set();
    const requestFrame = window.requestAnimationFrame.bind(window);
    const cancelFrame = window.cancelAnimationFrame.bind(window);
    window.requestAnimationFrame = callback => {
      const id = requestFrame(time => {pendingFrames.delete(id); callback(time);});
      pendingFrames.add(id);
      return id;
    };
    window.cancelAnimationFrame = id => {pendingFrames.delete(id); cancelFrame(id);};
    window.pointerInput = ${JSON.stringify(pointerInput)};
    function freeze(value) {
      if (value && typeof value === 'object') { Object.values(value).forEach(freeze); Object.freeze(value); }
    }
    freeze(pointerInput);
    window.hostMode = ${JSON.stringify(hostMode)};
    view = mountTabs({container:document.querySelector('#first'),state:pointerInput,
      onChange: next => {
        changes.push(next);
        if (hostMode !== 'local') view.setState(hostMode === 'override' ? pointerInput : next);
      }});
    window.pointerId = null;
    document.querySelector('#first').addEventListener('pointerdown', event => {pointerId = event.pointerId;}, true);
    window.content = document.querySelector('#content');
    content.innerHTML = '<textarea id="unsent">Unsent 漢字 draft</textarea>';
    // Detect accidental work through the usual browser I/O and form boundaries.
    window.effects = [];
    window.fetch = (...args) => {effects.push('fetch'); throw new Error('Unexpected fetch');};
    XMLHttpRequest.prototype.open = () => {effects.push('xhr'); throw new Error('Unexpected XHR');};
    document.addEventListener('submit', event => {effects.push('submit'); event.preventDefault();});`);
}

async function point(selector, fraction = 0.5) {
  return cdp.evaluate(`(() => {
    const box = document.querySelector(${JSON.stringify(selector)}).getBoundingClientRect();
    return {x:box.left + box.width * ${fraction}, y:box.top + box.height / 2};
  })()`);
}
async function mouse(type, position, extra = {}) {
  // Chromium requires the held button on moves as well as buttons:1; button:none
  // releases capture between moves even though pointermove reports buttons:1.
  await cdp.call('Input.dispatchMouseEvent', {type,...position,
    button:'left',
    buttons:type === 'mouseReleased' ? 0 : 1, clickCount:type === 'mouseMoved' ? 0 : 1,...extra});
}
async function press(selector) {
  const start = await point(selector);
  await mouse('mousePressed', start);
  return start;
}
async function beginDrag(source = 'notes', target = 'archive', fraction = 0.9, mount = '#first') {
  await press(`${mount} [role="tab"][data-id="${source}"]`);
  const end = await point(`${mount} [role="tab"][data-id="${target}"]`, fraction);
  await mouse('mouseMoved', end);
  return end;
}

async function beginRightEdgeDrag(source) {
  await cdp.evaluate(`document.querySelector('#first [role="tablist"]').scrollLeft = 0`);
  await press(tab(source));
  const edge = await cdp.evaluate(`(() => {
    const list = document.querySelector('#first [role="tablist"]');
    const box = list.getBoundingClientRect();
    return {x:box.left + list.clientWidth - 2,y:box.top + box.height / 2};
  })()`);
  await mouse('mouseMoved',edge);
  await until(() => cdp.evaluate(`(() => {
    const list = document.querySelector('#first [role="tablist"]');
    return list.scrollLeft >= list.scrollWidth - list.clientWidth - 1;
  })()`),'Real edge drag did not expose the end of the strip');
  return edge;
}
const markerCount = () => cdp.evaluate(`document.querySelectorAll('#first .plaina-tabs-insertion').length`);
async function assertNoGestureResources() {
  assert.equal(await markerCount(), 0);
  assert.equal(await cdp.evaluate('pendingFrames.size'), 0, 'No animation survives gesture cleanup');
  assert.equal(await cdp.evaluate(`document.querySelector('#first [role="tablist"]').hasPointerCapture(pointerId)`), false);
}
async function assertPointerInput() {
  assert.deepEqual(await cdp.evaluate('pointerInput'), pointerInput);
  assert.equal(await cdp.evaluate(`(() => {
    function frozen(value) { return !value || typeof value !== 'object'
      || (Object.isFrozen(value) && Object.values(value).every(frozen)); }
    return frozen(pointerInput);
  })()`), true);
  assert.deepEqual(await cdp.evaluate('effects'), []);
  assert.deepEqual(await cdp.evaluate(`[document.querySelector('#content') === content,
    document.querySelector('#unsent').value]`), [true,'Unsent 漢字 draft']);
}

for (const [source,target,fraction,expected] of [
  ['notes','archive',0.9,pointerRight],
  ['archive','notes',0.1,pointerLeft],
  ['results','notes',0.1,pointerActiveLeft],
]) {
  test(`real mouse drags ${source} across multiple positions, previews silently and commits once`, async () => {
    await preparePointer();
    const end = await beginDrag(source,target,fraction);
    assert.deepEqual(await order(), ['notes','flow','results','archive']);
    assert.deepEqual(await cdp.evaluate(`Array.from(document.querySelectorAll('#first [role="tab"]'), el => el.textContent)`),
      ['Notes 漢字','Flow 🧭','<Results> Ω','Archive café']);
    assert.equal(await selected(), 'results');
    assert.equal(await cdp.evaluate('changes.length'), 0);
    assert.equal(await markerCount(), 1);
    assert.equal(await cdp.evaluate(`document.querySelector('#first [role="tablist"]').hasPointerCapture(pointerId)`), true);
    const marker = await cdp.evaluate(`(() => {
      const marker = document.querySelector('.plaina-tabs-insertion');
      const box = marker.getBoundingClientRect();
      return {hidden:marker.hidden,width:box.width,height:box.height};
    })()`);
    assert.equal(marker.hidden, false);
    assert.ok(marker.width > 0 && marker.height > 0, 'Insertion marker must be visible');
    await mouse('mouseReleased', end);
    assert.deepEqual(await latest(), expected);
    assert.deepEqual(await order(), expected.tabs.map(tab => tab.id));
    assert.equal(await selected(), 'results');
    assert.deepEqual(await focused(), ['activate',source]);
    assert.equal(await cdp.evaluate('changes.length'), 1);
    await assertNoGestureResources();
    await assertPointerInput();
    // A distinct ordinary click still activates an inactive tab after suppression.
    await click(tab(source === 'results' ? 'flow' : source));
    assert.equal(await cdp.evaluate('changes.length'), 2);
  });
}

test('real no-op return suppresses trailing activation; a four-pixel press remains an ordinary click', async () => {
  await preparePointer();
  await beginDrag();
  const start = await point(tab('notes'));
  await mouse('mouseMoved', start);
  assert.equal(await markerCount(), 1, 'Return remains a genuine captured drag');
  await mouse('mouseReleased', start);
  assert.deepEqual(await order(), ['notes','flow','results','archive']);
  assert.equal(await selected(), 'results');
  assert.equal(await cdp.evaluate('changes.length'), 0);
  await assertNoGestureResources();
  const down = await press(tab('notes'));
  const small = {...down,x:down.x + 4};
  await mouse('mouseMoved', small);
  assert.equal(await markerCount(), 0);
  await mouse('mouseReleased', small);
  assert.deepEqual(await latest(), pointerClicked);
  assert.equal(await cdp.evaluate('changes.length'), 1);
  assert.deepEqual(await focused(), ['activate','notes']);
  await assertPointerInput();
});

test('five CSS pixels starts capture and follows header midpoints, including a close-button drop', async () => {
  await preparePointer();
  const start = await press(tab('notes'));
  await mouse('mouseMoved', {...start,x:start.x + 5});
  assert.equal(await markerCount(), 1);
  // Just before/after the midpoint must produce distinct insertion boundaries.
  const middle = await point(tab('results'));
  await mouse('mouseMoved', {...middle,x:middle.x - 1});
  assert.equal(await markerCount(), 1);
  const left = await cdp.evaluate(`document.querySelector('.plaina-tabs-insertion').getBoundingClientRect().left`);
  await mouse('mouseMoved', {...middle,x:middle.x + 1});
  const right = await cdp.evaluate(`document.querySelector('.plaina-tabs-insertion').getBoundingClientRect().left`);
  assert.ok(right > left, 'Crossing the header midpoint advances the marker');
  const end = await point(close('archive'));
  await mouse('mouseMoved', end);
  await mouse('mouseReleased', end);
  assert.deepEqual(await latest(), pointerRight);
  assert.equal(await cdp.evaluate('changes.length'), 1, 'Trailing click must not close its drop target');
  assert.equal(await cdp.evaluate(`document.querySelector(${JSON.stringify(reopen)}).disabled`), true);
});

test('close and reopen retain a mouse-moved tab at its new index with complete metadata', async () => {
  await preparePointer();
  const end = await beginDrag();
  await mouse('mouseReleased', end);
  await click(close('notes'));
  assert.deepEqual(await latest(), {tabs:[
    {id:'flow',title:'Flow 🧭',config:{zoom:2}},
    {id:'results',title:'<Results> Ω',metadata:{rows:[1,2]}},
    {id:'archive',title:'Archive café',history:{saved:false}},
  ],activeId:'results',layout:{label:'作業 🗂',panes:[1,2]}});
  await click(reopen);
  assert.deepEqual(await latest(), {tabs:[
    {id:'flow',title:'Flow 🧭',config:{zoom:2}},
    {id:'results',title:'<Results> Ω',metadata:{rows:[1,2]}},
    {id:'archive',title:'Archive café',history:{saved:false}},
    {id:'notes',title:'Notes 漢字',resource:{path:'草稿.txt'},metadata:{draft:['é',null]}},
  ],activeId:'notes',layout:{label:'作業 🗂',panes:[1,2]}});
  assert.deepEqual(await focused(), ['activate','notes']);
  assert.equal(await cdp.evaluate('changes.length'), 3);
  await assertPointerInput();
});

for (const mode of ['accept','override']) {
  test(`synchronous host ${mode} governs a committed mouse drop with one callback`, async () => {
    await preparePointer(mode);
    const end = await beginDrag();
    await mouse('mouseReleased', end);
    assert.deepEqual(await latest(), pointerRight);
    assert.deepEqual(await order(), mode === 'accept'
      ? ['flow','results','archive','notes'] : ['notes','flow','results','archive']);
    assert.equal(await selected(), 'results');
    assert.deepEqual(await focused(), ['activate','notes']);
    assert.equal(await cdp.evaluate('changes.length'), 1);
    await assertNoGestureResources();
    await assertPointerInput();
  });
}

for (const cancellation of ['Escape','outside release','authoritative replacement','pointercancel','lostpointercapture']) {
  test(`${cancellation} cancels a real drag without stale writes and permits mouse and keyboard recovery`, async () => {
    await preparePointer();
    const end = await beginDrag();
    if (cancellation === 'Escape') await key('Escape');
    else if (cancellation === 'authoritative replacement') {
      await cdp.evaluate(`view.setState({...pointerInput,activeId:'flow'});`);
    } else if (cancellation === 'outside release') {
      const outside = await point('#after');
      await mouse('mouseMoved', outside);
      await mouse('mouseReleased', outside);
    } else {
      // Inject lifecycle signals separately; all gesture movement still uses CDP hit testing.
      await cdp.evaluate(`document.querySelector('#first [role="tablist"]').dispatchEvent(
        new PointerEvent(${JSON.stringify(cancellation)}, {bubbles:true,pointerId}));`);
    }
    if (cancellation !== 'outside release') await mouse('mouseReleased', end);
    assert.deepEqual(await order(), ['notes','flow','results','archive']);
    assert.equal(await selected(), cancellation === 'authoritative replacement' ? 'flow' : 'results');
    assert.equal(await cdp.evaluate('changes.length'), 0);
    await assertNoGestureResources();
    await cdp.evaluate('view.setState(pointerInput)');
    const fresh = await beginDrag();
    await mouse('mouseReleased', fresh);
    assert.deepEqual(await latest(), pointerRight);
    assert.equal(await cdp.evaluate('changes.length'), 1);
    assert.deepEqual(await focused(), ['activate','notes']);
    await key('ArrowLeft', 10);
    assert.deepEqual(await latest(), {tabs:[
      {id:'flow',title:'Flow 🧭',config:{zoom:2}},
      {id:'results',title:'<Results> Ω',metadata:{rows:[1,2]}},
      {id:'notes',title:'Notes 漢字',resource:{path:'草稿.txt'},metadata:{draft:['é',null]}},
      {id:'archive',title:'Archive café',history:{saved:false}},
    ],activeId:'results',layout:{label:'作業 🗂',panes:[1,2]}});
    assert.equal(await cdp.evaluate('changes.length'), 2);
    await assertPointerInput();
  });
}

test('invalid setState keeps the same usable captured drag and accepted state', async () => {
  await preparePointer();
  const end = await beginDrag();
  assert.deepEqual(await cdp.evaluate(`(() => {
    const dom = document.querySelector('#first').innerHTML;
    const focus = document.activeElement;
    try { view.setState({...pointerInput,tabs:[pointerInput.tabs[0],pointerInput.tabs[0]]}); }
    catch (error) { return [error instanceof TypeError,
      dom === document.querySelector('#first').innerHTML,document.activeElement === focus,
      document.querySelector('#first [role="tablist"]').hasPointerCapture(pointerId)]; }
  })()`), [true,true,true,true]);
  assert.equal(await cdp.evaluate('changes.length'), 0);
  await mouse('mouseReleased', end);
  assert.deepEqual(await latest(), pointerRight);
  assert.equal(await cdp.evaluate('changes.length'), 1);
});

test('consumed, modified and composing Escape leave the drag usable; eligible Escape cancels', async () => {
  await preparePointer();
  await beginDrag();
  await cdp.evaluate(`window.consumeEscape = event => {
      if (event.key === 'Escape') event.preventDefault();
    };
    document.addEventListener('keydown', consumeEscape, true);
    window.escapes = [];
    window.addEventListener('keydown', event => escapes.push(event.defaultPrevented));`);
  await key('Escape');
  assert.equal(await markerCount(), 1);
  await cdp.evaluate(`document.removeEventListener('keydown', consumeEscape, true);`);
  await key('Escape', 8);
  assert.equal(await markerCount(), 1);
  for (const extra of ['isComposing:true','keyCode:229','modifierAltGraph:true']) {
    await cdp.evaluate(`document.activeElement.dispatchEvent(new KeyboardEvent('keydown', {
      key:'Escape',bubbles:true,cancelable:true,${extra}}));`);
    assert.equal(await markerCount(), 1);
  }
  await cdp.evaluate(`document.activeElement.dispatchEvent(new CompositionEvent('compositionstart', {bubbles:true}));`);
  await key('Escape');
  assert.equal(await markerCount(), 1);
  await cdp.evaluate(`document.activeElement.dispatchEvent(new CompositionEvent('compositionend', {bubbles:true}));`);
  await key('Escape');
  assert.equal(await markerCount(), 0);
  assert.deepEqual(await cdp.evaluate('escapes'), [true,false,false,false,false,false,true]);
  await mouse('mouseReleased', await point(tab('archive')));
  assert.equal(await cdp.evaluate('changes.length'), 0);
});

test('ineligible real presses do not reorder; injected nonmouse signals are ignored', async () => {
  await preparePointer();
  const start = await point(tab('notes'));
  const end = await point(tab('archive'), 0.9);
  for (const modifiers of [1,2,4,8]) {
    await mouse('mousePressed', start, {modifiers});
    await mouse('mouseMoved', end, {modifiers});
    assert.equal(await markerCount(), 0);
    await mouse('mouseReleased', end, {modifiers});
  }
  for (const [button,buttons] of [['right',2],['middle',4]]) {
    await mouse('mousePressed', start, {button,buttons});
    await mouse('mouseMoved', end, {button,buttons});
    assert.equal(await markerCount(), 0);
    await mouse('mouseReleased', end, {button});
  }
  // A host's capturing cancellation must be honored before the component handles down.
  await cdp.evaluate(`window.consumeDown = event => event.preventDefault();
    document.addEventListener('pointerdown', consumeDown, true);`);
  await mouse('mousePressed', start);
  await mouse('mouseMoved', end);
  assert.equal(await markerCount(), 0);
  await mouse('mouseReleased', end);
  await cdp.evaluate(`document.removeEventListener('pointerdown', consumeDown, true);
    document.querySelector('#first [role="tab"]').focus();
    document.activeElement.dispatchEvent(new CompositionEvent('compositionstart', {bubbles:true}));`);
  await mouse('mousePressed', start);
  await mouse('mouseMoved', end);
  assert.equal(await markerCount(), 0);
  await mouse('mouseReleased', end);
  await cdp.evaluate(`document.activeElement.dispatchEvent(new CompositionEvent('compositionend', {bubbles:true}));`);
  for (const pointerType of ['touch','pen']) {
    await cdp.evaluate(`document.querySelector(${JSON.stringify(tab('notes'))}).dispatchEvent(
      new PointerEvent('pointerdown', {bubbles:true,pointerType:${JSON.stringify(pointerType)},
        isPrimary:true,button:0,buttons:1,pointerId:99}));`);
    await mouse('mouseMoved', end);
    assert.equal(await markerCount(), 0);
  }
  for (const selector of [close('notes'),reopen]) {
    await press(selector);
    await mouse('mouseMoved', end);
    assert.equal(await markerCount(), 0);
    await mouse('mouseReleased', end);
  }
  assert.deepEqual(await order(), ['notes','flow','results','archive']);
  assert.equal(await cdp.evaluate('changes.length'), 0);
  const fresh = await beginDrag();
  await mouse('mouseReleased', fresh);
  assert.deepEqual(await latest(), pointerRight);
});

test('edge dragging scrolls to initially offscreen targets in both directions and stops at actual bounds', async () => {
  await preparePointer();
  await cdp.evaluate(`document.querySelector('#first').style.width = '500px';`);
  const geometry = () => cdp.evaluate(`(() => {
    const list = document.querySelector('#first [role="tablist"]');
    const box = list.getBoundingClientRect();
    const last = list.querySelector('[data-id="archive"]').getBoundingClientRect();
    const first = list.querySelector('[data-id="notes"]').getBoundingClientRect();
    return {left:box.left,right:box.left + list.clientWidth,y:box.top + 15,
      scroll:list.scrollLeft,max:list.scrollWidth - list.clientWidth,
      firstLeft:first.left,lastLeft:last.left,lastRight:last.right};
  })()`);
  const start = await geometry();
  assert.ok(start.max > 0);
  assert.ok(start.lastLeft >= start.right, 'Last target must initially be offscreen');
  await press(tab('notes'));
  const edge = {x:start.right - 2,y:start.y};
  await mouse('mouseMoved', edge);
  await until(async () => {const box = await geometry(); return box.scroll >= box.max - 1;}, 'Right edge failed to reach scroll bound');
  const right = await geometry();
  assert.ok(right.scroll > start.scroll);
  assert.ok(right.lastRight <= right.right + 1, 'Offscreen target must become reachable');
  assert.equal(await cdp.evaluate('changes.length'), 0);
  await mouse('mouseReleased', edge);
  assert.deepEqual(await latest(), pointerRight);
  assert.equal(await cdp.evaluate('changes.length'), 1);
  assert.deepEqual(await focused(), ['activate','notes']);
  const fromRight = await geometry();
  assert.ok(fromRight.firstLeft > fromRight.left);
  const hiddenFirst = await cdp.evaluate(`document.querySelector('#first [data-id="flow"]').getBoundingClientRect().right`);
  assert.ok(hiddenFirst <= fromRight.left, 'New first target must initially be offscreen to the left');
  await press(tab('notes'));
  const leftEdge = {x:fromRight.left + 2,y:fromRight.y};
  await mouse('mouseMoved', leftEdge);
  await until(async () => (await geometry()).scroll === 0, 'Left edge failed to reach scroll bound');
  await mouse('mouseReleased', leftEdge);
  assert.deepEqual(await latest(), pointerInput);
  assert.equal(await cdp.evaluate('changes.length'), 2);
  assert.deepEqual(await focused(), ['activate','notes']);
  const stopped = (await geometry()).scroll;
  await cdp.evaluate(`new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))`);
  assert.equal((await geometry()).scroll, stopped);
  assert.equal(await markerCount(), 0);
  await assertPointerInput();
});

test('two mounts isolate drags; destroy stops edge scrolling and retained DOM stays inert', async () => {
  await preparePointer();
  await cdp.evaluate(`window.otherChanges = [];
    window.other = mountTabs({container:document.querySelector('#second'),state:pointerInput,
      onChange: next => otherChanges.push(next)});`);
  const end = await beginDrag();
  // Replacing another mount cannot cancel this mount's provisional order.
  await cdp.evaluate(`other.setState(pointerInput);`);
  assert.equal(await markerCount(), 1);
  await mouse('mouseReleased', end);
  assert.deepEqual(await latest(), pointerRight);
  assert.deepEqual(await order('#second'), ['notes','flow','results','archive']);
  assert.equal(await cdp.evaluate('otherChanges.length'), 0);
  await cdp.evaluate(`view.setState(pointerInput); document.querySelector('#first').style.width = '500px';`);
  await press(tab('notes'));
  const edge = await cdp.evaluate(`(() => {
    const box = document.querySelector('#first [role="tablist"]').getBoundingClientRect();
    return {x:box.right - 2,y:box.top + 15};
  })()`);
  await mouse('mouseMoved', edge);
  await until(() => cdp.evaluate(`document.querySelector('#first [role="tablist"]').scrollLeft > 5`), 'Drag never scrolled');
  await cdp.evaluate(`window.retained = document.querySelector('#first .plaina-tabs');
    view.destroy(); view.destroy(); view.setState({tabs:[],activeId:null});
    document.querySelector('#first').append(retained);
    window.stoppedScroll = retained.querySelector('[role="tablist"]').scrollLeft;`);
  await mouse('mouseReleased', edge);
  await cdp.evaluate(`new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))`);
  assert.equal(await cdp.evaluate(`retained.querySelector('[role="tablist"]').scrollLeft === stoppedScroll`), true);
  assert.equal(await markerCount(), 0);
  assert.equal(await cdp.evaluate(`retained.querySelector('[role="tablist"]').hasPointerCapture(pointerId)`), false);
  // Real gestures on reinserted DOM cannot revive listeners or publish stale work.
  await cdp.evaluate(`document.querySelector('#first').style.width = '900px';`);
  const inert = await beginDrag();
  await mouse('mouseReleased', inert);
  await key('ArrowRight', 10);
  assert.deepEqual(await order(), ['notes','flow','results','archive']);
  assert.equal(await cdp.evaluate('changes.length'), 1);
  const otherEnd = await beginDrag('archive','notes',0.1,'#second');
  await mouse('mouseReleased', otherEnd);
  assert.deepEqual(await cdp.evaluate('otherChanges'), [pointerLeft]);
  assert.deepEqual(await order(), ['notes','flow','results','archive']);
  await assertPointerInput();
});

const retry = '#first [data-action="retry"]';
const reportingInput = {...pointerInput, tabs:[
  pointerInput.tabs[0], pointerInput.tabs[1],
  {...pointerInput.tabs[2], title:'<img src=x onerror="throw 1"> 漢字 Ω',
    metadata:JSON.parse('{"__proto__":{"polluted":true},"rows":[1,null,"🧭"]}')},
  pointerInput.tabs[3],
], context:{label:'</script> café', flags:[false,0,null]}};
// Explicit ID order/selection is the oracle; only unchanged fixture metadata is reused.
const expectedReport = (ids, activeId) => ({...reportingInput,
  tabs:ids.map(id => reportingInput.tabs.find(tab => tab.id === id)), activeId});

async function prepareReporting() {
  await preparePointer();
  await cdp.evaluate(`view.destroy();
    window.reportingInput = JSON.parse(${JSON.stringify(JSON.stringify(reportingInput))});
    window.hostThrows = true;
    window.mutateArgument = false;
    window.hostHook = () => {};
    window.argumentsSeen = [];
    window.changes = [];
    const form = document.createElement('form');
    document.querySelector('main').append(form);
    form.append(document.querySelector('#first'));
    view = mountTabs({container:document.querySelector('#first'),state:reportingInput,
      onChange: next => {
        changes.push(structuredClone(next));
        argumentsSeen.push(next);
        hostHook(next);
        if (mutateArgument) {
          next.tabs[0]?.metadata?.draft?.push('host mutation');
          next.tabs.reverse();
          next.tabs.length = 0;
          next.activeId = 'host mutation';
          next.context.flags.push('host mutation');
        }
        if (hostThrows) throw {
          get message() { effects.push('read error message'); return '<img src=x onerror="throw 2">'; },
          toString() { effects.push('stringify error'); return 'private host detail'; },
        };
      }});
    window.resourceBaseline = performance.getEntriesByType('resource').map(entry => entry.name);`);
}

async function assertReporting(visible = true) {
  assert.deepEqual(await cdp.evaluate(`(() => {
    const button = document.querySelector(${JSON.stringify(retry)});
    const alert = button.closest('[role="alert"]');
    return {visible:button.getClientRects().length > 0,type:button.type,
      label:button.textContent,message:alert.textContent,images:alert.querySelectorAll('img').length};
  })()`), {visible,type:'button',label:'Retry tab edit',
    message:'Tab edit report is unconfirmed. Retry tab edit',images:0});
  assert.deepEqual(await cdp.evaluate('effects'), []);
  assert.deepEqual(await cdp.evaluate(`performance.getEntriesByType('resource').map(entry => entry.name)`),
    await cdp.evaluate('resourceBaseline'));
  assert.deepEqual(await cdp.evaluate(`[document.querySelector('#content') === content,
    document.querySelector('#unsent').value]`), [true,'Unsent 漢字 draft']);
}

async function assertReportState(expected, focus) {
  assert.deepEqual(await order(), expected.tabs.map(tab => tab.id));
  assert.equal(await selected(), expected.activeId);
  assert.deepEqual(await cdp.evaluate(`Array.from(document.querySelectorAll('#first [role="tab"]'),
    element => element.textContent)`), expected.tabs.map(tab => tab.title));
  if (focus) assert.deepEqual(await focused(), focus);
}

for (const [action, ids, activeId, focus] of [
  ['activation',['notes','flow','results','archive'],'flow','flow'],
  ['navigation',['notes','flow','results','archive'],'flow','flow'],
  ['Delete',['flow','results','archive'],'results','results'],
  ['keyboard reorder',['flow','notes','results','archive'],'results','notes'],
  ['mouse drop',['flow','results','archive','notes'],'results','notes'],
  ['close other tabs',['results'],'results','results'],
]) {
  test(`a throwing ${action} report retains the exact usable proposal for pointer and keyboard Retry`, async () => {
    await prepareReporting();
    await cdp.evaluate('mutateArgument = true');
    if (action === 'activation') await click(tab('flow'));
    else if (action === 'close other tabs') await click(closeOthers);
    else if (action === 'mouse drop') {
      const end = await beginRightEdgeDrag('notes');
      await mouse('mouseReleased', end);
      await assertNoGestureResources();
    } else {
      await cdp.evaluate(`document.querySelector(${JSON.stringify(tab('notes'))}).focus()`);
      await key(action === 'Delete' ? 'Delete' : 'ArrowRight', action === 'keyboard reorder' ? 10 : 0);
    }
    const expected = expectedReport(ids, activeId);
    await assertReportState(expected, ['activate',focus]);
    assert.deepEqual(await cdp.evaluate('changes'), [expected]);
    await assertReporting();
    await click(retry);
    await assertReportState(expected, ['retry',null]);
    assert.deepEqual(await cdp.evaluate('changes'), [expected,expected]);
    await assertReporting();
    await cdp.evaluate('hostThrows = false');
    await key('Enter');
    assert.deepEqual(await cdp.evaluate('changes'), [expected,expected,expected]);
    await assertReportState(expected, ['activate',activeId]);
    await assertReporting(false);
    assert.equal(await cdp.evaluate(`argumentsSeen[0] !== argumentsSeen[1]
      && argumentsSeen[1] !== argumentsSeen[2]
      && argumentsSeen[0].context !== argumentsSeen[1].context
      && argumentsSeen[1].context.flags !== argumentsSeen[2].context.flags`), true);
    assert.deepEqual(await cdp.evaluate('reportingInput'), reportingInput);
    if (action === 'close other tabs') {
      for (const [ids,id] of [
        [['notes','results'],'notes'], [['notes','flow','results'],'flow'],
        [['notes','flow','results','archive'],'archive'],
      ]) {
        await click(reopen);
        assert.deepEqual(await latest(), expectedReport(ids,id));
      }
      assert.equal(await cdp.evaluate(`document.querySelector(${JSON.stringify(reopen)}).disabled`), true);
    } else if (action === 'Delete') {
      await click(reopen);
      assert.deepEqual(await latest(), expectedReport(['notes','flow','results','archive'],'notes'));
      assert.equal(await cdp.evaluate(`document.querySelector(${JSON.stringify(reopen)}).disabled`), true);
    } else {
      assert.equal(await cdp.evaluate(`document.querySelector(${JSON.stringify(reopen)}).disabled`), true);
    }
  });
}

test('failed close and reopen reports preserve the next Reopen identity and original position', async () => {
  await prepareReporting();
  const afterFlow = expectedReport(['notes','results','archive'],'results');
  const afterArchive = expectedReport(['notes','results'],'results');
  const reopenArchive = expectedReport(['notes','results','archive'],'archive');
  const reopenFlow = expectedReport(['notes','flow','results','archive'],'flow');
  await click(close('flow'));
  await assertReportState(afterFlow, ['activate','results']);
  await assertReporting();
  await click(retry);
  await click(close('archive'));
  await assertReportState(afterArchive, ['activate','results']);
  await click(retry);
  await click(reopen);
  await assertReportState(reopenArchive, ['activate','archive']);
  await assertReporting();
  await click(retry);
  await cdp.evaluate('hostThrows = false');
  // Retry must not have popped the older flow entry or pushed archive again.
  await click(reopen);
  await assertReportState(reopenFlow, ['activate','flow']);
  assert.deepEqual(await cdp.evaluate('changes'),
    [afterFlow,afterFlow,afterArchive,afterArchive,reopenArchive,reopenArchive,reopenFlow]);
  assert.equal(await cdp.evaluate(`document.querySelector(${JSON.stringify(reopen)}).disabled`), true);
  await assertReporting(false);
});

test('Retry remains usable when every tab is closed and does not change the closed stack', async () => {
  await prepareReporting();
  const expected = [
    expectedReport(['flow','results','archive'],'results'),
    expectedReport(['results','archive'],'results'),
    expectedReport(['archive'],'archive'),
    expectedReport([],null),
  ];
  for (const id of ['notes','flow','results','archive']) await click(close(id));
  await assertReportState(expected[3], ['reopen',null]);
  await assertReporting();
  await click(retry);
  await key(' ');
  await cdp.evaluate('hostThrows = false');
  await key('Enter');
  assert.deepEqual(await cdp.evaluate('changes'), [...expected,expected[3],expected[3],expected[3]]);
  await assertReportState(expected[3], ['reopen',null]);
  await assertReporting(false);
  for (const [id,ids] of [
    ['archive',['archive']], ['results',['results','archive']],
    ['flow',['flow','results','archive']], ['notes',['notes','flow','results','archive']],
  ]) {
    await click(reopen);
    const state = expectedReport(ids,id);
    expected.push(state);
    await assertReportState(state, ['activate',id]);
  }
  assert.deepEqual(await cdp.evaluate('changes'),
    [...expected.slice(0,4),expected[3],expected[3],expected[3],...expected.slice(4)]);
  assert.equal(await cdp.evaluate(`document.querySelector(${JSON.stringify(reopen)}).disabled`), true);
});

test('no-ops, focus and composition recovery and cancelled drags retain a report until an explicit attempt', async () => {
  await prepareReporting();
  await click(tab('notes'));
  const notes = expectedReport(['notes','flow','results','archive'],'notes');
  await click(tab('notes'));
  await key('ArrowLeft',10);
  await cdp.evaluate(`document.querySelector(${JSON.stringify(tab('archive'))}).focus()`);
  await key('Home');
  await assertReportState(notes, ['activate','notes']);
  await cdp.evaluate(`document.activeElement.dispatchEvent(new CompositionEvent('compositionstart',{bubbles:true}))`);
  await key('ArrowRight');
  await cdp.evaluate(`document.activeElement.dispatchEvent(new CompositionEvent('compositionend',{bubbles:true}))`);
  const end = await beginDrag();
  await key('Escape');
  await mouse('mouseReleased',end);
  await assertNoGestureResources();
  assert.deepEqual(await cdp.evaluate('changes'), [notes]);
  await assertReporting();
  await click(retry);
  assert.deepEqual(await cdp.evaluate('changes'), [notes,notes]);
  await click(tab('flow'));
  const flow = expectedReport(['notes','flow','results','archive'],'flow');
  await click(retry);
  assert.deepEqual(await cdp.evaluate('changes'), [notes,notes,flow,flow]);
  await cdp.evaluate('hostThrows = false');
  await key('Tab');
  await click(tab('results'));
  const results = expectedReport(['notes','flow','results','archive'],'results');
  assert.deepEqual(await cdp.evaluate('changes'), [notes,notes,flow,flow,results]);
  await assertReportState(results, ['activate','results']);
  await assertReporting(false);
});

test('invalid authoritative replacement preserves Retry; a valid replacement supersedes it silently', async () => {
  await prepareReporting();
  await click(close('flow'));
  const proposal = expectedReport(['notes','results','archive'],'results');
  const rejected = await cdp.evaluate(`(() => {
    try { view.setState({...reportingInput, activeId:'missing'}); return false; }
    catch (error) { return error instanceof TypeError; }
  })()`);
  assert.equal(rejected,true);
  await assertReportState(proposal, ['activate','results']);
  await assertReporting();
  await click(retry);
  assert.deepEqual(await cdp.evaluate('changes'), [proposal,proposal]);
  await cdp.evaluate(`view.setState({...reportingInput,
    tabs:[reportingInput.tabs[3],reportingInput.tabs[0]],activeId:'archive'})`);
  const replacement = expectedReport(['archive','notes'],'archive');
  await assertReportState(replacement, ['activate','archive']);
  await assertReporting(false);
  assert.deepEqual(await cdp.evaluate('changes'), [proposal,proposal]);
  await cdp.evaluate('hostThrows = false');
  await click(reopen);
  assert.deepEqual(await latest(), expectedReport(['archive','flow','notes'],'flow'));
});

for (const trigger of ['edit','close other tabs','retry']) {
  for (const authority of ['echo','override','invalid']) {
    test(`${authority} setState inside a throwing ${trigger} callback has the correct precedence`, async () => {
      await prepareReporting();
      const proposal = trigger === 'close other tabs' ? expectedReport(['results'],'results')
        : expectedReport(['notes','flow','results','archive'],'flow');
      if (trigger === 'retry') await click(tab('flow'));
      await cdp.evaluate(`hostHook = next => {
        ${authority === 'invalid' ? `try { view.setState({...next,activeId:'missing'}); }
          catch (error) { if (!(error instanceof TypeError)) throw error; }`
          : `view.setState(${authority === 'echo' ? 'next' : 'reportingInput'});`}
      };`);
      if (trigger === 'retry') await click(retry);
      else if (trigger === 'close other tabs') await click(closeOthers);
      else await click(tab('flow'));
      assert.deepEqual(await cdp.evaluate('changes'), trigger === 'retry' ? [proposal,proposal] : [proposal]);
      const focus = trigger === 'close other tabs' ? ['activate','results']
        : trigger === 'edit' || authority === 'echo' ? ['activate','flow']
        : authority === 'override' ? ['activate','results'] : ['retry',null];
      await assertReportState(authority === 'override' ? reportingInput : proposal, focus);
      await assertReporting(authority === 'invalid');
      await cdp.evaluate('hostHook = () => {}; hostThrows = false');
      if (authority === 'invalid') {
        await click(retry);
        assert.deepEqual(await latest(), proposal);
      } else {
        // A same-state echo still advances authority; no stale Retry can remain.
        await cdp.evaluate(`document.querySelector(${JSON.stringify(retry)}).click()`);
        assert.equal(await cdp.evaluate('changes.length'), trigger === 'retry' ? 2 : 1);
      }
      if (trigger === 'close other tabs') {
        assert.equal(await cdp.evaluate(`document.querySelector(${JSON.stringify(reopen)}).disabled`),
          authority === 'override');
        if (authority !== 'override') {
          await click(reopen);
          assert.deepEqual(await latest(),expectedReport(['notes','results'],'notes'));
        }
      }
    });
  }
}

test('keyboard Retry cancels an unfinished real drag before reporting and later release is inert', async () => {
  await prepareReporting();
  await click(tab('flow'));
  const proposal = expectedReport(['notes','flow','results','archive'],'flow');
  const end = await beginDrag();
  assert.equal(await markerCount(),1);
  await cdp.evaluate(`document.querySelector(${JSON.stringify(retry)}).focus();
    hostHook = () => {
      window.cleanupAtReport = {
        frames:pendingFrames.size,
        markers:document.querySelectorAll('#first .plaina-tabs-insertion').length,
        captured:document.querySelector('#first [role="tablist"]').hasPointerCapture(pointerId),
      };
    };`);
  await key('Enter');
  assert.deepEqual(await cdp.evaluate('cleanupAtReport'), {frames:0,markers:0,captured:false});
  await assertNoGestureResources();
  await mouse('mouseReleased',end);
  await cdp.evaluate(`new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))`);
  assert.deepEqual(await cdp.evaluate('changes'), [proposal,proposal]);
  await assertReportState(proposal, ['retry',null]);
  await assertReporting();
});

async function listenersOn(expression) {
  const {result} = await cdp.call('Runtime.evaluate', {expression});
  try {
    const {listeners} = await cdp.call('DOMDebugger.getEventListeners', {objectId:result.objectId});
    return listeners.length;
  } finally {
    await cdp.call('Runtime.releaseObject', {objectId:result.objectId});
  }
}

// Literal complete records form the oracle; no expected state comes from a report.
const a = {id:'a',title:'<img src=x onerror="throw 3"> 漢字 & A',
  metadata:{draft:['café',null,{text:'🧭'}],saved:false}};
const b = {id:'b',title:'B </script> Ω',resource:{path:'草稿/β.txt',lines:[0,'é']}};
const c = {id:'c',title:'C <svg onload="throw 4">',metadata:{nested:{'漢字':['🗂',true]}}};
const d = {id:'d',title:'D café 🧭',history:{revisions:[{label:'初',value:0}]}};
const z = {id:'z',title:'Older Ω',metadata:{retained:[false,null,'終']}};
const declutterState = (tabs, activeId) => ({tabs,activeId,
  layout:{label:'作業 🗂',panes:[1,2]},context:{flags:[false,0,null],label:'</script> café'}});

const closedTabs = '#first [data-action="closed-tabs"]';
const choices = '#first .plaina-tabs-chooser select';
const recover = '#first [data-action="recover"]';
const choiceTitles = () => cdp.evaluate(`Array.from(document.querySelector(${JSON.stringify(choices)}).options,
  option => option.textContent)`);

async function prepareSelective() {
  await prepareReporting();
  await cdp.evaluate(`hostThrows = false;
    view.setState(${JSON.stringify(declutterState([a,b,c,d],'a'))});`);
  for (const id of ['b','d','c']) await click(close(id));
  assert.deepEqual(await cdp.evaluate('changes'),[
    declutterState([a,c,d],'a'),declutterState([a,c],'a'),declutterState([a],'a'),
  ]);
  await cdp.evaluate('changes = []; argumentsSeen = []');
}

test('Closed tabs uses Tab, arrows and Enter to recover an older full record without disturbing newer history', async () => {
  await prepareSelective();
  await key('Tab'); // active header -> its close button
  await key('Tab'); // Reopen
  await key('Tab'); // Close other tabs is disabled
  assert.deepEqual(await focused(),['closed-tabs',null]);
  await key('Enter');
  assert.equal(await cdp.evaluate('document.activeElement.tagName'),'SELECT');
  assert.equal(await cdp.evaluate(`document.activeElement.labels[0].textContent.startsWith('Choose a closed tab')`),true);
  assert.deepEqual(await choiceTitles(),[`1. ${c.title}`,`2. ${d.title}`,`3. ${b.title}`]);
  await key('Home');
  await key('ArrowDown');
  await key('ArrowDown');
  assert.deepEqual(await cdp.evaluate('changes'),[]);
  assert.deepEqual(await order(),['a']);
  assert.equal(await selected(),'a');
  await key('Escape');
  assert.deepEqual(await focused(),['closed-tabs',null]);
  await click(closedTabs);
  await click('#first .plaina-tabs-chooser button:last-child');
  assert.deepEqual(await cdp.evaluate('changes'),[]);
  await click(closedTabs);
  await key('End');
  await key('Enter');
  const expected = [declutterState([a,b],'b')];
  assert.deepEqual(await cdp.evaluate('changes'),expected);
  await assertReportState(expected[0],['activate','b']);
  await click(reopen);
  expected.push(declutterState([a,b,c],'c'));
  await click(reopen);
  expected.push(declutterState([a,b,c,d],'d'));
  assert.deepEqual(await cdp.evaluate('changes'),expected);
  assert.equal(await cdp.evaluate(`document.querySelector(${JSON.stringify(closedTabs)}).disabled`),true);
  await assertReporting(false);
});

test('pointer choices disambiguate duplicate hostile Unicode titles with visible ordinals and preserve stored titles', async () => {
  const title = '<img src=x onerror="throw 7"> 漢字 & 🧭 e\u0301';
  const left = {...b,title};
  const right = {...d,title};
  await prepareReporting();
  await cdp.evaluate(`hostThrows = false; view.setState(${JSON.stringify(declutterState([a,left,right],'a'))})`);
  await click(close('b'));
  await click(close('d'));
  await cdp.evaluate('changes = []');
  await click(closedTabs);
  assert.deepEqual(await choiceTitles(),[`1. ${title}`,`2. ${title}`]);
  assert.equal(await cdp.evaluate(`document.querySelectorAll('#first img, #first svg').length`),0);
  await click(`${choices} option:nth-child(2)`);
  assert.deepEqual(await cdp.evaluate('changes'),[]);
  await click(recover);
  await click(reopen);
  assert.deepEqual(await cdp.evaluate('changes'),[
    declutterState([a,left],'b'),declutterState([a,left,right],'d'),
  ]);
  await assertReporting(false);
});

test('empty chooser is disabled and a scrollable native history reaches entries beyond the visible rows', async () => {
  assert.equal(await cdp.evaluate(`document.querySelector(${JSON.stringify(closedTabs)}).disabled`),true);
  await click(closedTabs);
  const records = Array.from({length:18},(_,index) => ({id:`entry${index}`,title:`Closed ${index} 漢字`,metadata:{index}}));
  await prepareReporting();
  await cdp.evaluate(`hostThrows = false; view.setState(${JSON.stringify(declutterState([a,...records],'a'))})`);
  await click(closeOthers);
  await cdp.evaluate('changes = []');
  await click(closedTabs);
  assert.deepEqual(await choiceTitles(),records.map((record,index) => `${index+1}. ${record.title}`));
  await key('End');
  assert.equal(await cdp.evaluate(`document.querySelector(${JSON.stringify(choices)}).selectedIndex`),17);
  // Scroll and hit-test an initially hidden option using the real pointer fixture.
  await click(`${choices} option:last-child`);
  await click(recover);
  assert.deepEqual(await cdp.evaluate('changes'),[declutterState([a,records[17]],'entry17')]);
  await click(reopen);
  assert.deepEqual(await latest(),declutterState([a,records[0],records[17]],'entry0'));
  await assertReporting(false);
});

test('selected recovery retains its exact failed proposal for Retry without consuming another history entry', async () => {
  await prepareSelective();
  await cdp.evaluate('hostThrows = true; mutateArgument = true');
  await click(closedTabs);
  await key('End');
  await key('Enter');
  const proposal = declutterState([a,b],'b');
  await assertReporting();
  await click(closedTabs);
  assert.deepEqual(await choiceTitles(),[`1. ${c.title}`,`2. ${d.title}`]);
  await key('Home');
  assert.equal(await cdp.evaluate(`(() => {
    const select = document.querySelector(${JSON.stringify(choices)});
    const option = select.selectedOptions[0];
    try {view.setState({tabs:[],activeId:'invalid'}); return false;}
    catch (error) {return error instanceof TypeError && select.selectedOptions[0] === option
      && !select.closest('.plaina-tabs-chooser').hidden;}
  })()`),true);
  await key('Escape');
  await click(retry);
  await click(retry);
  assert.deepEqual(await cdp.evaluate('changes'),[proposal,proposal,proposal]);
  await cdp.evaluate('hostThrows = false; mutateArgument = false');
  await click(reopen);
  await click(reopen);
  assert.deepEqual(await cdp.evaluate('changes'),[
    proposal,proposal,proposal,declutterState([a,b,c],'c'),declutterState([a,b,c,d],'d'),
  ]);
  await assertReporting(false);
});

test('valid authority dismisses stale choices, prunes externally reopened IDs and clamps selected recovery indices', async () => {
  await prepareSelective();
  await click(closedTabs);
  await key('End');
  const corrected = {...b,title:'Host corrected B',resource:{path:'current.txt'}};
  await cdp.evaluate(`window.heldRecovery = document.querySelector(${JSON.stringify(recover)});
    view.setState(${JSON.stringify(declutterState([corrected],'b'))});
    heldRecovery.click();`);
  assert.deepEqual(await cdp.evaluate('changes'),[]);
  assert.equal(await cdp.evaluate(`document.querySelector('#first .plaina-tabs-chooser').hidden`),true);
  await click(closedTabs);
  assert.deepEqual(await choiceTitles(),[`1. ${c.title}`,`2. ${d.title}`]);
  await key('End');
  await key('Enter');
  assert.deepEqual(await cdp.evaluate('changes'),[declutterState([corrected,d],'d')]);
  await click(reopen);
  assert.deepEqual(await latest(),declutterState([corrected,c,d],'c'));
});

test('synchronous valid authority inside a throwing selected-recovery report stays authoritative', async () => {
  await prepareSelective();
  const corrected = {...c,title:'Current C'};
  const authority = declutterState([corrected],'c');
  await cdp.evaluate(`hostThrows = true;
    hostHook = () => view.setState(${JSON.stringify(authority)});`);
  await click(closedTabs);
  await key('End');
  await key('Enter');
  assert.deepEqual(await cdp.evaluate('changes'),[declutterState([a,b],'b')]);
  await assertReportState(authority,['activate','c']);
  await assertReporting(false);
  await cdp.evaluate('hostHook = () => {}; hostThrows = false');
  await click(closedTabs);
  assert.deepEqual(await choiceTitles(),[`1. ${d.title}`]);
  await key('Home');
  await key('Enter');
  assert.deepEqual(await latest(),declutterState([corrected,d],'d'));
});

test('invalid synchronous replacement in selected recovery keeps the completed proposal and remaining history usable', async () => {
  await prepareSelective();
  await cdp.evaluate(`hostHook = () => view.setState({tabs:[],activeId:'invalid'});`);
  await click(closedTabs);
  await key('End');
  await key('Enter');
  const proposal = declutterState([a,b],'b');
  await assertReportState(proposal,['activate','b']);
  await assertReporting();
  await click(retry);
  assert.deepEqual(await cdp.evaluate('changes'),[proposal,proposal]);
  await cdp.evaluate('hostHook = () => {}');
  await click(reopen);
  await click(reopen);
  assert.deepEqual(await cdp.evaluate('changes'),[
    proposal,proposal,declutterState([a,b,c],'c'),declutterState([a,b,c,d],'d'),
  ]);
  await assertReporting(false);
});

test('selected recovery cancels real pointer capture and animation before reporting; late release is inert', async () => {
  await prepareDeclutter('a');
  await click(close('b'));
  await click(closedTabs);
  await key('Home'); // b is newer than z
  await cdp.evaluate(`window.heldRecovery = document.querySelector(${JSON.stringify(recover)})`);
  const end = await beginRightEdgeDrag('a');
  assert.equal(await markerCount(),1);
  await cdp.evaluate(`changes = []; heldRecovery.focus(); hostHook = () => {
    window.cleanupAtReport = {frames:pendingFrames.size,
      markers:document.querySelectorAll('#first .plaina-tabs-insertion').length,
      captured:document.querySelector('#first [role="tablist"]').hasPointerCapture(pointerId)};
  };`);
  await key('Enter');
  assert.deepEqual(await cdp.evaluate('cleanupAtReport'),{frames:0,markers:0,captured:false});
  await assertNoGestureResources();
  await mouse('mouseReleased',end);
  await cdp.evaluate('new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))');
  assert.deepEqual(await cdp.evaluate('changes'),[declutterState([a,b,c,d],'b')]);
  await assertReportState(declutterState([a,b,c,d],'b'),['activate','b']);
  await click(reopen);
  assert.deepEqual(await latest(),declutterState([a,b,c,d,z],'z'));
});

test('chooser choices and history are mount-local and retained controls are inert after callback destruction', async () => {
  await prepareSelective();
  await cdp.evaluate(`window.otherChanges = [];
    window.other = mountTabs({container:document.querySelector('#second'),
      state:${JSON.stringify(declutterState([a,b,c,d],'a'))},onChange:next => otherChanges.push(next)});`);
  assert.equal(await cdp.evaluate(`document.querySelector('#second [data-action="closed-tabs"]').disabled`),true);
  await click('#second [data-action="close"][data-id="d"]');
  await click('#second [data-action="closed-tabs"]');
  await click('#second .plaina-tabs-chooser option');
  assert.deepEqual(await cdp.evaluate(`Array.from(document.querySelector('#second select').options,o => o.textContent)`),[`1. ${d.title}`]);
  await key('Escape');
  await click(closedTabs);
  await key('End');
  await cdp.evaluate(`hostThrows = true; hostHook = () => {
    window.retained = document.querySelector('#first .plaina-tabs');
    window.heldSelect = retained.querySelector('select');
    window.heldRecovery = retained.querySelector('[data-action="recover"]');
    view.destroy();
    window.postDestroyMutations = [];
    window.observer = new MutationObserver(records => postDestroyMutations.push(...records.map(r => r.type)));
    observer.observe(retained,{subtree:true,attributes:true,childList:true,characterData:true});
  };`);
  await key('Enter');
  assert.deepEqual(await cdp.evaluate('postDestroyMutations'),[]);
  await cdp.evaluate(`observer.disconnect(); document.querySelector('#first').append(retained);
    view.setState(${JSON.stringify(declutterState([a,b,c,d],'a'))});`);
  for (const element of ['retained','heldSelect','heldRecovery',"retained.querySelector('.plaina-tabs-chooser')"]) {
    assert.equal(await listenersOn(element),0);
  }
  await key('End');
  await key('Enter');
  await click(recover);
  await click(closedTabs);
  assert.deepEqual(await cdp.evaluate('changes'),[declutterState([a,b],'b')]);
  await cdp.evaluate('retained.remove()');
  await click('#second [data-action="closed-tabs"]');
  await key('Home');
  await click('#second [data-action="recover"]');
  assert.deepEqual(await cdp.evaluate('otherChanges'),[
    declutterState([a,b,c],'a'),declutterState([a,b,c,d],'d'),
  ]);
  await cdp.evaluate('other.destroy()');
  assert.deepEqual(await cdp.evaluate('effects'),[]);
});

async function prepareDeclutter(activeId = 'c') {
  await prepareReporting();
  await cdp.evaluate(`hostThrows = false;
    window.declutterInput = JSON.parse(${JSON.stringify(JSON.stringify(declutterState([a,b,c,d,z],activeId)))});
    function freeze(value) {
      if (value && typeof value === 'object') {Object.values(value).forEach(freeze);Object.freeze(value);}
    }
    freeze(declutterInput);
    view.setState(declutterInput);
    document.querySelector('#before').type = 'button';
    document.querySelector('form').prepend(document.querySelector('#before'));
    window.save = () => {effects.push('save');};
    window.run = () => {effects.push('run');};`);
  await click(close('z'));
  assert.deepEqual(await latest(), declutterState([a,b,c,d],activeId));
  await cdp.evaluate(`changes = []; argumentsSeen = [];
    window.control = document.querySelector(${JSON.stringify(closeOthers)});`);
}

for (const active of [a,c,d]) {
  for (const input of ['primary pointer','Tab/Enter']) {
    test(`Close other tabs keeps the ${active.id} record via ${input} and reopens left to right before older history`, async () => {
      await prepareDeclutter(active.id);
      await cdp.evaluate(`document.querySelector('#first').style.width = '570px'`);
      assert.equal(await cdp.evaluate(`document.querySelector('#first [role="tablist"]').scrollWidth
        > document.querySelector('#first [role="tablist"]').clientWidth`),true);
      assert.deepEqual(await cdp.evaluate(`({tag:control.tagName,type:control.type,
        label:control.textContent,disabled:control.disabled})`),
      {tag:'BUTTON',type:'button',label:'Close other tabs',disabled:false});
      if (input === 'primary pointer') await click(closeOthers);
      else {
        await click('#before');
        await key('Tab');
        assert.equal(await cdp.evaluate('document.activeElement.id'),'unsent');
        await key('Tab');
        assert.deepEqual(await focused(),['activate',active.id]);
        await key('Tab');
        assert.deepEqual(await focused(),['close',active.id]);
        await key('Tab');
        assert.deepEqual(await focused(),['reopen',null]);
        await key('Tab');
        assert.deepEqual(await focused(),['close-others',null]);
        await key('Enter');
      }
      const expected = [declutterState([active],active.id)];
      await assertReportState(expected[0],['activate',active.id]);
      assert.deepEqual(await cdp.evaluate('changes'),expected);
      assert.equal(await cdp.evaluate('control.disabled'),true);
      assert.equal(await cdp.evaluate(`document.querySelectorAll('#first img, #first svg').length`),0);
      const sequence = active === a ? [[a,b],[a,b,c],[a,b,c,d]]
        : active === c ? [[a,c],[a,b,c],[a,b,c,d]] : [[a,d],[a,b,d],[a,b,c,d]];
      const reopened = active === a ? [b,c,d] : active === c ? [a,b,d] : [a,b,c];
      for (let index = 0; index < sequence.length; index++) {
        await click(reopen);
        expected.push(declutterState(sequence[index],reopened[index].id));
        await assertReportState(expected.at(-1),['activate',reopened[index].id]);
        assert.deepEqual(await cdp.evaluate('changes'),expected);
      }
      await click(reopen);
      expected.push(declutterState([a,b,c,d,z],'z'));
      assert.deepEqual(await cdp.evaluate('changes'),expected);
      assert.equal(await cdp.evaluate(`document.querySelector(${JSON.stringify(reopen)}).disabled`),true);
      assert.deepEqual(await cdp.evaluate('declutterInput'),declutterState([a,b,c,d,z],active.id));
      assert.equal(await cdp.evaluate(`Object.isFrozen(declutterInput.tabs[0].metadata.draft[2])`),true);
      await assertReporting(false);
    });
  }
}

test('empty and one-tab Close other tabs are disabled no-ops that preserve an exact unconfirmed report', async () => {
  await prepareDeclutter();
  await cdp.evaluate('hostThrows = true; mutateArgument = true');
  await click(closeOthers);
  const one = declutterState([c],'c');
  assert.deepEqual(await cdp.evaluate('changes'),[one]);
  for (const expected of [one,declutterState([],null)]) {
    if (!expected.tabs.length) await click(close('c'));
    const before = await cdp.evaluate('changes');
    assert.equal(await cdp.evaluate('control.disabled'),true);
    await click(closeOthers);
    await cdp.evaluate('control.click()');
    assert.deepEqual(await cdp.evaluate('changes'),before);
    await assertReporting();
    await click(retry);
    assert.deepEqual(await cdp.evaluate('changes'),[...before,expected]);
    await assertReporting();
  }
  await cdp.evaluate('hostThrows = false; mutateArgument = false');
  // No-op and Retry did not push/pop history: the last single close comes first.
  for (const [tabs,id] of [[[c],'c'],[[a,c],'a'],[[a,b,c],'b'],[[a,b,c,d],'d'],[[a,b,c,d,z],'z']]) {
    await click(reopen);
    assert.deepEqual(await latest(),declutterState(tabs,id));
  }
  await assertReporting(false);
});

test('Close other tabs cancels an unfinished real drag before reporting accepted state; late release is inert', async () => {
  await prepareDeclutter();
  const end = await beginRightEdgeDrag('a');
  assert.equal(await markerCount(),1);
  assert.deepEqual(await order(),['a','b','c','d']);
  await cdp.evaluate(`control.focus(); hostHook = () => {
    window.cleanupAtReport = {frames:pendingFrames.size,
      markers:document.querySelectorAll('#first .plaina-tabs-insertion').length,
      captured:document.querySelector('#first [role="tablist"]').hasPointerCapture(pointerId)};
  };`);
  await key('Enter');
  assert.deepEqual(await cdp.evaluate('cleanupAtReport'),{frames:0,markers:0,captured:false});
  await assertNoGestureResources();
  await mouse('mouseReleased',end);
  await cdp.evaluate('new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))');
  assert.deepEqual(await cdp.evaluate('changes'),[declutterState([c],'c')]);
  await assertReportState(declutterState([c],'c'),['activate','c']);
  await click(reopen);
  assert.deepEqual(await latest(),declutterState([a,c],'a'));
  await assertReporting(false);
});

test('invalid authority preserves close-other history and Retry; corrected authority prunes duplicates and clamps original indices', async () => {
  await prepareDeclutter();
  await cdp.evaluate('hostThrows = true');
  await click(closeOthers);
  const proposal = declutterState([c],'c');
  for (const invalid of [
    declutterState([c],'missing'),declutterState([c,c],'c'),
    {tabs:[],activeId:'c'},declutterState([{id:'x',title:4}],'x'),
  ]) {
    assert.equal(await cdp.evaluate(`(() => {
      try {view.setState(${JSON.stringify(invalid)});return false;}
      catch (error) {return error instanceof TypeError;}
    })()`),true);
    await assertReportState(proposal,['activate','c']);
    await assertReporting();
  }
  await click(retry);
  assert.deepEqual(await cdp.evaluate('changes'),[proposal,proposal]);
  // A corrected authoritative copy of b removes its closed entry, without losing a/d/z.
  const correctedB = {...b,resource:{path:'corrected/漢字',lines:[9]}};
  await cdp.evaluate(`view.setState(${JSON.stringify(declutterState([correctedB],'b'))}); hostThrows = false`);
  await assertReporting(false);
  await click(reopen);
  assert.deepEqual(await latest(),declutterState([a,correctedB],'a'));
  await click(close('a'));
  assert.deepEqual(await latest(),declutterState([correctedB],'b'));
  await click(reopen);
  assert.deepEqual(await latest(),declutterState([a,correctedB],'a'));
  // d's pre-action index 3 and older z's index 4 clamp to the changed list length.
  await click(reopen);
  assert.deepEqual(await latest(),declutterState([a,correctedB,d],'d'));
  await click(reopen);
  assert.deepEqual(await latest(),declutterState([a,correctedB,d,z],'z'));
  assert.equal(await cdp.evaluate(`document.querySelector(${JSON.stringify(reopen)}).disabled`),true);
  await assertReporting(false);
});

test('two mounts isolate Close other tabs and retained controls work only until their owner is destroyed', async () => {
  await prepareDeclutter();
  await cdp.evaluate(`window.otherChanges = [];
    window.other = mountTabs({container:document.querySelector('#second'),state:declutterInput,
      onChange:next => otherChanges.push(next)});
    control.remove();document.querySelector('#first .plaina-tabs').append(control);`);
  await click(closeOthers);
  assert.deepEqual(await cdp.evaluate('changes'),[declutterState([c],'c')]);
  assert.deepEqual(await order('#second'),['a','b','c','d','z']);
  await click('#second [data-action="close-others"]');
  assert.deepEqual(await cdp.evaluate('otherChanges'),[declutterState([c],'c')]);
  await cdp.evaluate(`window.retainedRoot = control.parentElement; view.destroy();
    document.querySelector('#first').append(retainedRoot);
    control.disabled = false; control.remove(); retainedRoot.append(control);`);
  await click(closeOthers);
  await key('Enter');
  assert.deepEqual(await cdp.evaluate('changes'),[declutterState([c],'c')]);
  await click('#second [data-action="reopen"]');
  assert.deepEqual(await cdp.evaluate('otherChanges'),[declutterState([c],'c'),declutterState([a,c],'a')]);
  await cdp.evaluate('other.destroy()');
  assert.deepEqual(await cdp.evaluate('effects'),[]);
});

test('two unconfirmed mounts retain independent proposals and authoritative recovery', async () => {
  await prepareReporting();
  await cdp.evaluate(`window.otherChanges = [];
    window.other = mountTabs({container:document.querySelector('#second'),state:reportingInput,
      onChange: next => {otherChanges.push(next); throw new Error('Other host report');}});`);
  await click(close('flow'));
  const first = expectedReport(['notes','results','archive'],'results');
  await click('#second [data-action="close"][data-id="notes"]');
  const second = expectedReport(['flow','results','archive'],'results');
  await click('#second [data-action="retry"]');
  assert.deepEqual(await cdp.evaluate('changes'), [first]);
  assert.deepEqual(await cdp.evaluate('otherChanges'), [second,second]);
  await cdp.evaluate('other.setState(reportingInput)');
  await assertReporting();
  assert.equal(await cdp.evaluate(`document.querySelector('#second [role="alert"]').hidden`), true);
  await click(retry);
  assert.deepEqual(await cdp.evaluate('changes'), [first,first]);
  await cdp.evaluate('other.destroy()');
});

for (const trigger of ['edit','close other tabs','retry']) {
  for (const throws of [false,true]) {
    test(`destroy inside a ${throws ? 'throwing' : 'normal'} ${trigger} callback leaves retained Retry inert`, async () => {
      await prepareReporting();
      await cdp.evaluate(`window.otherChanges = [];
        window.other = mountTabs({container:document.querySelector('#second'),state:reportingInput,
          onChange: next => otherChanges.push(next)});`);
      await click(tab('flow'));
      const flow = expectedReport(['notes','flow','results','archive'],'flow');
      await assertReporting();
      assert.ok(await listenersOn(`document.querySelector('#first .plaina-tabs')`) > 0);
      assert.ok(await listenersOn(`document.querySelector('#first [role="tablist"]')`) > 0);
      await cdp.evaluate(`hostThrows = ${throws};
        hostHook = () => {
          window.retained = document.querySelector('#first .plaina-tabs');
          window.retainedRetry = retained.querySelector('[data-action="retry"]');
          window.retainedCloseOthers = retained.querySelector('[data-action="close-others"]');
          view.destroy();
          window.postDestroyMutations = [];
          window.observer = new MutationObserver(records => postDestroyMutations.push(...records.map(r => r.type)));
          observer.observe(retained, {subtree:true,attributes:true,childList:true,characterData:true});
        };`);
      if (trigger === 'retry') await click(retry);
      else if (trigger === 'close other tabs') await click(closeOthers);
      else await click(close('notes'));
      const finalProposal = trigger === 'retry' ? flow : trigger === 'close other tabs'
        ? expectedReport(['flow'],'flow') : expectedReport(['flow','results','archive'],'flow');
      assert.deepEqual(await cdp.evaluate('changes'), [flow,finalProposal]);
      assert.deepEqual(await cdp.evaluate('postDestroyMutations'), [], 'No status or DOM writes after callback teardown');
      assert.equal(await cdp.evaluate(`document.querySelector('#first .plaina-tabs')`), null);
      assert.deepEqual(await order('#second'), ['notes','flow','results','archive']);
      await cdp.evaluate(`view.destroy(); view.setState(reportingInput);
        document.querySelector('#first').append(retained);`);
      for (const expression of ['retained','retained.querySelector(\'[role="tablist"]\')','retainedRetry','retainedCloseOthers','window']) {
        assert.equal(await listenersOn(expression),0, `No retained listeners on ${expression}`);
      }
      await click(retry);
      await key('Enter');
      await key(' ');
      await cdp.evaluate('retainedRetry.remove(); retainedRetry.click(); retained.append(retainedRetry)');
      await cdp.evaluate('retainedCloseOthers.remove(); retainedCloseOthers.click(); retained.append(retainedCloseOthers)');
      await click(closeOthers);
      await click(tab('flow'));
      await key('Delete');
      assert.deepEqual(await cdp.evaluate('changes'), [flow,finalProposal]);
      await click('#second [data-action="close"][data-id="archive"]');
      assert.deepEqual(await cdp.evaluate('otherChanges'), [expectedReport(['notes','flow','results'],'results')]);
      assert.deepEqual(await cdp.evaluate('effects'), []);
      await cdp.evaluate('observer.disconnect(); other.destroy()');
    });
  }
}
