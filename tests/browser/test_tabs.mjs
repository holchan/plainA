import assert from 'node:assert/strict';
import { after, before, beforeEach, test } from 'node:test';
import { createServer } from 'node:http';
import { spawn } from 'node:child_process';
import { access, mkdir, mkdtemp, readFile, rm } from 'node:fs/promises';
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
  origin = `http://127.0.0.1:${server.address().port}`;
  const scratch = process.platform === 'win32' ? 'C:/tmp' : tmpdir();
  await mkdir(scratch, {recursive:true});
  profile = await mkdtemp(join(scratch, 'plaina-tabs-browser-'));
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
  const codes = {Tab:9, Enter:13, ' ':32, Home:36, End:35, ArrowLeft:37, ArrowRight:39, Delete:46};
  await cdp.call('Input.dispatchKeyEvent', {type:'keyDown', key:value,
    code:value === ' ' ? 'Space' : value, windowsVirtualKeyCode:codes[value], modifiers,
    ...(value === 'Enter' ? {text:'\r'} : value === ' ' ? {text:' '} : {})});
  await cdp.call('Input.dispatchKeyEvent', {type:'keyUp', key:value, modifiers});
}

const tab = id => `#first [role="tab"][data-id="${id}"]`;
const close = id => `#first [data-action="close"][data-id="${id}"]`;
const reopen = '#first [data-action="reopen"]';
const selected = () => cdp.evaluate(`document.querySelector('#first [aria-selected="true"]')?.dataset.id ?? null`);
const focused = () => cdp.evaluate(`[document.activeElement.dataset.action, document.activeElement.dataset.id]`);
const latest = () => cdp.evaluate('changes.at(-1)');
const order = (mount = '#first') => cdp.evaluate(`Array.from(
  document.querySelectorAll(${JSON.stringify(`${mount} [role="tab"]`)}), el => el.dataset.id)`);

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
