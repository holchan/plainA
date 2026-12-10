import assert from 'node:assert/strict';
import { after, before, beforeEach, test } from 'node:test';
import { createServer } from 'node:http';
import { spawn } from 'node:child_process';
import { access, mkdir, mkdtemp, readFile, rm } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { dirname, join, resolve } from 'node:path';
import { once } from 'node:events';
import { fileURLToPath } from 'node:url';

// A private loopback page and Chromium profile let the checks send real input.
// An explicit installed asset directory is authoritative; never fall back to source.
const assets = process.env.PLAINA_COMPONENT_ASSETS
  || fileURLToPath(new URL('../../src/plaina/web/', import.meta.url));
const scratchRoot = resolve(process.env.PLAINA_TEST_TMPDIR
  || (process.platform === 'win32' ? 'C:/tmp' : tmpdir()));
const delay = ms => new Promise(resolve => setTimeout(resolve, ms));
let server, browser, profile, cdp, origin, browserExited;
const browserErrors = [];
const unexpectedRequests = [];

class CDP {
  constructor(socket) {
    this.socket = socket;
    this.sequence = 0;
    this.pending = new Map();
    socket.addEventListener('message', event => {
      const message = JSON.parse(event.data);
      if (message.method === 'Runtime.exceptionThrown') browserErrors.push(message.params.exceptionDetails.text);
      if (!message.id) return;
      const request = this.pending.get(message.id);
      if (!request) return;
      this.pending.delete(message.id);
      clearTimeout(request.timer);
      if (message.error) request.reject(new Error(JSON.stringify(message.error)));
      else request.resolve(message.result);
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
    const result = await this.call('Runtime.evaluate', {
      expression, awaitPromise: true, returnByValue: true,
    });
    if (result.exceptionDetails) {
      throw new Error(result.result?.description || result.exceptionDetails.text);
    }
    return result.result.value;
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
    try { await access(candidate); return candidate; } catch { /* Check the next known browser path. */ }
  }
  throw new Error('Headless browser prerequisite missing. Set PLAINA_BROWSER to a Chromium executable.');
}

before(async () => {
  const source = await readFile(join(assets, 'palette.js'));
  const css = await readFile(join(assets, 'palette.css'));
  await mkdir(scratchRoot, { recursive: true });
  server = createServer((request, response) => {
    if (request.url === '/palette.js') {
      response.writeHead(200, { 'Content-Type': 'text/javascript' });
      response.end(source);
    } else if (request.url === '/palette.css') {
      response.writeHead(200, { 'Content-Type': 'text/css' });
      response.end(css);
    } else if (request.url === '/') {
      response.writeHead(200, { 'Content-Type': 'text/html' });
      response.end('<!doctype html><meta charset="utf-8"><link rel="stylesheet" href="/palette.css"><title>Palette fixture</title><main id="one"><p>Host content one</p></main><main id="two"><p>Host content two</p></main>');
    } else {
      if (request.url !== '/favicon.ico') unexpectedRequests.push(request.url);
      response.writeHead(404).end();
    }
  });
  server.listen(0, '127.0.0.1');
  await once(server, 'listening');
  origin = `http://127.0.0.1:${server.address().port}`;
  profile = await mkdtemp(join(scratchRoot, 'plaina-palette-browser-'));
  browser = spawn(await executable(), [
    '--headless=new', '--no-first-run', '--no-default-browser-check',
    '--disable-background-networking', '--remote-debugging-address=127.0.0.1',
    '--remote-debugging-port=0', `--user-data-dir=${profile}`, 'about:blank',
  ], { windowsHide: true, stdio: 'ignore' });
  browserExited = new Promise((resolve, reject) => {
    browser.once('exit', resolve);
    browser.once('error', reject);
  });
  browserExited.catch(() => {});
  const port = await until(async () => {
    try {
      const value = (await readFile(join(profile, 'DevToolsActivePort'), 'utf8')).split('\n')[0];
      return /^\d+$/.test(value) ? value : false;
    } catch (error) {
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
  await cdp.call('Emulation.setDeviceMetricsOverride', {
    width: 1000, height: 1000, deviceScaleFactor: 1, mobile: false,
  });
});

after(async () => {
  try {
    if (cdp) {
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
    // A failed graceful shutdown must still release the owned process before
    // removing its profile. The original shutdown error continues to fail the hook.
    if (browser && !hasExited(browser)) {
      browser.kill();
      await until(() => hasExited(browser), 'Owned headless browser did not stop.');
      await browserExited;
    }
    if (server) await new Promise(resolve => server.close(resolve));
    if (profile) {
      assert.equal(dirname(profile), scratchRoot, 'Only remove the owned temporary browser profile.');
      await rm(profile, { recursive: true, force: true, maxRetries: 10, retryDelay: 100 });
    }
  }
  assert.deepEqual(browserErrors, [], 'No uncaught browser exceptions');
  assert.deepEqual(unexpectedRequests, [], 'Palette interactions request only the fixture and declared assets');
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
      if (termination === 'signal') {
        assert.equal(child.kill('SIGTERM'), true);
      } else {
        // Closing stdin lets the child choose an ordinary exit, independently of
        // the signal path. Its handler is installed before EOF is delivered.
        child.stdin.end();
      }
      await until(() => child.exitCode !== null || child.signalCode !== null,
        'Native child did not exit.');
      await exited;
      assert.equal(hasExited(child), true, 'An observed exit must satisfy shutdown');
      assert.equal(child.exitCode, termination === 'normal' ? 0 : null);
      assert.equal(child.signalCode, termination === 'signal' ? 'SIGTERM' : null);
    } finally {
      if (child.exitCode === null && child.signalCode === null) child.kill();
      await exited;
    }
  });
}

beforeEach(async () => {
  await cdp.call('Page.navigate', { url: `${origin}/` });
  await until(() => cdp.evaluate(`location.origin === ${JSON.stringify(origin)} && document.readyState === 'complete'`),
    'Palette fixture failed to load.');
  await cdp.evaluate(`(async () => {
    const { mountPalette } = await import('/palette.js');
    window.host = { calls: [], otherCalls: [] };
    window.definitions = [
      {id:'compose', title:'Compose message', ports:[
        {id:'subject', label:'Subject', direction:'in'},
        {id:'message', label:'Message', direction:'out'},
      ], implementation:{kind:'template', body:'${'${subject}'} ${'${body}'}'}},
      {id:'source', title:'Read content', ports:[{id:'text', label:'Text', direction:'out'}]},
      {id:'transform', title:'Transform text', ports:[
        {id:'source', label:'Source text', direction:'in'},
        {id:'result', label:'Formatted text', direction:'out'},
      ]},
      {id:'publish', title:'Write result', ports:[{id:'text', label:'Text', direction:'in'}]},
      {id:'hostile', title:'<img src=x onerror="window.host.pwned=true">', ports:[
        {id:'markup', label:'<svg onload="window.host.pwned=true">', direction:'out'},
      ]},
    ];
    window.definitionBytes = JSON.stringify(definitions);
    window.originalState = {definitions, query:''};
    window.deepFreeze = value => {
      if (value && typeof value==='object') {
        Object.values(value).forEach(deepFreeze);
        Object.freeze(value);
      }
      return value;
    };
    deepFreeze(originalState);
    window.view = mountPalette({
      container: document.querySelector('#one'), state: originalState,
      onSelect: definition => host.calls.push(definition),
    });
    window.otherDefinitions = [{id:'asset-store', title:'Asset library', ports:[
      {id:'stored', label:'Stored content', direction:'out'},
    ]}];
    window.other = mountPalette({
      container: document.querySelector('#two'), state:{definitions:otherDefinitions, query:''},
      onSelect: definition => host.otherCalls.push(definition),
    });
  })()`);
});

async function position(selector) {
  return cdp.evaluate(`(() => {
    const bounds = document.querySelector(${JSON.stringify(selector)}).getBoundingClientRect();
    return {x:bounds.x + bounds.width / 2, y:bounds.y + bounds.height / 2};
  })()`);
}

async function click(selector) {
  const point = await position(selector);
  await cdp.call('Input.dispatchMouseEvent', {
    type: 'mousePressed', ...point, button: 'left', clickCount: 1,
  });
  await cdp.call('Input.dispatchMouseEvent', {
    type: 'mouseReleased', ...point, button: 'left', clickCount: 1,
  });
}

async function key(value, modifiers = 0) {
  const codes = { Enter: 13, Escape: 27, ArrowDown: 40, ArrowUp: 38, Home: 36, End: 35, a:65, Tab:9 };
  await cdp.call('Input.dispatchKeyEvent', {
    type: 'keyDown', key: value, code: value.length === 1 ? `Key${value.toUpperCase()}` : value,
    windowsVirtualKeyCode: codes[value], modifiers,
    ...(value === 'Enter' ? { text: '\r' } : {}),
  });
  await cdp.call('Input.dispatchKeyEvent', { type: 'keyUp', key: value, modifiers });
}

async function type(selector, value) {
  await click(selector);
  await key('a', process.platform === 'darwin' ? 4 : 2);
  await cdp.call('Input.insertText', { text: value });
}

async function activeTitle() {
  return cdp.evaluate(`(() => {
    const input = document.querySelector('#one input');
    const active = document.getElementById(input.getAttribute('aria-activedescendant'));
    return active?.querySelector('span').textContent;
  })()`);
}

async function paletteState() {
  return cdp.evaluate(`({
    active:document.querySelector('#one input').getAttribute('aria-activedescendant'),
    expanded:document.querySelector('#one input').getAttribute('aria-expanded'),
    hidden:document.querySelector('#one [role="listbox"]').hidden,
    selected:host.calls.map(item=>item.id),
    otherCalls:host.otherCalls.length,
    unchanged:JSON.stringify(definitions)===definitionBytes,
  })`);
}

async function encloseInForm() {
  await cdp.evaluate(`window.form=document.createElement('form');
    document.body.prepend(form); form.append(document.querySelector('#one'));
    host.submits=0; form.addEventListener('submit', event=>{event.preventDefault();host.submits++;})`);
}

async function composition(type, selector = '#one input') {
  await cdp.evaluate(`document.querySelector(${JSON.stringify(selector)}).dispatchEvent(
    new CompositionEvent(${JSON.stringify(type)}, {bubbles:true,data:'text'}))`);
}

async function observePaletteKeys(consumeEscape = false) {
  await cdp.evaluate(`(() => { host.keys=[];
    const container=document.querySelector('#one');
    if(host.observeKey) container.removeEventListener('keydown',host.observeKey);
    host.observeKey=event=>{
      host.keys.push({key:event.key,prevented:event.defaultPrevented,trusted:event.isTrusted,
        composing:event.isComposing,keyCode:event.keyCode});
      // Injected lifecycle events do not engage a native IME. Model the editor
      // consuming Escape after observing palette propagation/cancellation, so
      // Chromium's ordinary search-clear default does not replace the query.
      if(${consumeEscape} && event.key==='Escape') event.preventDefault();
    }; container.addEventListener('keydown',host.observeKey); })()`);
}

async function assertCompositionKeys() {
  const before = await paletteState();
  const query = await cdp.evaluate(`document.querySelector('#one input').value`);
  await observePaletteKeys(true);
  const codes = {ArrowUp:38,ArrowDown:40,Home:36,End:35,Escape:27,Enter:13};
  for (const [value, code] of Object.entries(codes)) {
    await key(value);
    assert.deepEqual(await paletteState(), before, `Composition must preserve palette state for ${value}`);
    assert.deepEqual(await cdp.evaluate(`({
      query:document.querySelector('#one input').value,
      focused:document.activeElement===document.querySelector('#one input'),
      last:host.keys.at(-1), count:host.keys.length,
    })`), {
      query, focused:true,
      last:{key:value,prevented:false,trusted:true,composing:false,keyCode:code},
      count:Object.keys(codes).indexOf(value)+1,
    }, 'Unflagged real keys must bubble without palette cancellation.');
  }
  await cdp.evaluate(`document.querySelector('#one').removeEventListener('keydown',host.observeKey)`);
}

test('search filters titles and port labels without changing state or selecting a node', async () => {
  await type('#one input[role="combobox"]', ' tExT ');
  assert.deepEqual(await cdp.evaluate(`({
    value:document.querySelector('#one input').value,
    role:document.querySelector('#one input').getAttribute('role'),
    expanded:document.querySelector('#one input').getAttribute('aria-expanded'),
    linked:document.querySelector('#one input').getAttribute('aria-controls')===document.querySelector('#one [role="listbox"]').id,
    names:[...document.querySelectorAll('#one [role="option"] > span:first-child')].map(x=>x.textContent),
    callbacks:host.calls.length, unchanged:JSON.stringify(definitions)===definitionBytes,
    originalQuery:originalState.query,
  })`), {
    value:' tExT ', role:'combobox', expanded:'true', linked:true,
    names:['Read content','Transform text','Write result'], callbacks:0, unchanged:true, originalQuery:'',
  });
  await type('#one input', ' cOmPoSe ');
  assert.deepEqual(await cdp.evaluate(`[...document.querySelectorAll('#one [role="option"] > span:first-child')].map(x=>x.textContent)`),
    ['Compose message']);
  await type('#one input', 'SUBJECT');
  assert.equal(await cdp.evaluate('host.calls.length'), 0, 'Port-label searches are only previews.');
  await key('Enter');
  assert.deepEqual(await cdp.evaluate(`({
    selected:host.calls.map(item=>item.id), sameObject:host.calls[0]===definitions[0],
    hidden:document.querySelector('#one [role="listbox"]').hidden,
    unchanged:JSON.stringify(definitions)===definitionBytes,
  })`), {
    selected:['compose'], sameObject:true, hidden:true, unchanged:true,
  });
});

test('keyboard navigation, Enter selection and Escape dismissal use real focused input', async () => {
  await type('#one input[role="combobox"]', 'text');
  await key('ArrowDown');
  await key('ArrowDown');
  assert.equal(await activeTitle(), 'Transform text');
  await key('End');
  assert.equal(await activeTitle(), 'Write result');
  await key('ArrowDown');
  assert.equal(await activeTitle(), 'Read content');
  await key('ArrowUp');
  assert.equal(await activeTitle(), 'Write result');
  await key('Home');
  await key('ArrowDown');
  assert.equal(await cdp.evaluate('document.activeElement === document.querySelector("#one input")'), true);
  await key('Enter');
  await key('Enter');
  assert.deepEqual(await cdp.evaluate(`({
    selected:host.calls.map(item=>item.id),
    sameObject:host.calls[0]===definitions[2],
    callbacks:host.calls.length,
  })`), { selected:['transform'], sameObject:true, callbacks:1 });

  await cdp.evaluate(`view.setState({definitions, query:'text'})`);
  await click('#one input');
  await key('ArrowDown');
  await key('Escape');
  assert.deepEqual(await cdp.evaluate(`({
    query:document.querySelector('#one input').value,
    hidden:document.querySelector('#one [role="listbox"]').hidden,
    expanded:document.querySelector('#one input').getAttribute('aria-expanded'),
    focused:document.activeElement===document.querySelector('#one input'),
    callbacks:host.calls.length,
  })`), { query:'text', hidden:true, expanded:'false', focused:true, callbacks:1 });
  await key('Enter');
  assert.equal(await cdp.evaluate('host.calls.length'), 1, 'Enter cannot select a dismissed result.');
  await key('ArrowDown');
  await key('Enter');
  assert.deepEqual(await cdp.evaluate('host.calls.map(item=>item.id)'), ['transform', 'source']);
});

test('Shift+Home/End preserve native search text selection and palette navigation state', async () => {
  await type('#one input', 'text');
  await key('ArrowDown');
  await key('ArrowDown');
  assert.equal(await activeTitle(), 'Transform text');
  for (const dismissed of [false, true]) {
    if (dismissed) await key('Escape');
    const before = await paletteState();
    for (const [value, caret, expected] of [['Home', 3, [0, 3]], ['End', 1, [1, 4]]]) {
      await cdp.evaluate(`document.querySelector('#one input').setSelectionRange(${caret},${caret})`);
      await key(value, 8);
      assert.deepEqual(await cdp.evaluate(`(() => {
        const input=document.querySelector('#one input');
        return [input.selectionStart,input.selectionEnd];
      })()`), expected, `Native Shift+${value}, dismissed=${dismissed}`);
      assert.deepEqual(await paletteState(), before);
    }
  }
  await key('ArrowDown');
  await key('ArrowDown');
  await key('Enter');
  assert.deepEqual(await cdp.evaluate(`({ids:host.calls.map(item=>item.id),original:host.calls[0]===definitions[2]})`),
    { ids:['transform'], original:true });
});

test('real modified navigation and Enter preserve active or dismissed results without form submission', async () => {
  await encloseInForm();
  await cdp.evaluate(`form.addEventListener('keydown',event=>{
    host.lastKey={key:event.key,prevented:event.defaultPrevented,trusted:event.isTrusted,
      alt:event.altKey,control:event.ctrlKey,meta:event.metaKey,shift:event.shiftKey};
  })`);
  await type('#one input', 'text');
  await key('ArrowDown');
  await key('ArrowDown');
  assert.equal(await activeTitle(), 'Transform text');
  // CDP modifier bits: Alt=1, Control=2, Meta=4, Shift=8.
  const modifiers = [1, 2, 4, 8, 3, 10, 12, 15];
  for (const dismissed of [false, true]) {
    if (dismissed) await key('Escape');
    const before = await paletteState();
    for (const modifier of modifiers) {
      for (const value of ['ArrowUp', 'ArrowDown', 'Home', 'End', 'Enter']) {
        await key(value, modifier);
        assert.deepEqual(await cdp.evaluate('host.lastKey'), {
          key:value, prevented:value==='Enter', trusted:true,
          alt:Boolean(modifier & 1), control:Boolean(modifier & 2),
          meta:Boolean(modifier & 4), shift:Boolean(modifier & 8),
        }, 'Only modified Enter is prevented; navigation retains native defaults.');
        assert.deepEqual(await paletteState(), before, `${value}, modifiers=${modifier}, dismissed=${dismissed}`);
        assert.equal(await cdp.evaluate('host.submits'), 0);
      }
    }
  }
  await key('ArrowDown');
  await key('ArrowDown');
  await key('Enter');
  await key('Enter');
  assert.deepEqual(await cdp.evaluate(`({
    selected:host.calls.map(item=>item.id), original:host.calls[0]===definitions[2], submits:host.submits,
  })`), { selected:['transform'], original:true, submits:0 });
});

test('a capturing host cancellation prevents palette navigation, dismissal and selection', async () => {
  await encloseInForm();
  await type('#one input', 'text');
  await key('ArrowDown');
  await key('ArrowDown');
  assert.equal(await activeTitle(), 'Transform text');
  await cdp.evaluate(`host.cancelled=[]; host.cancelKey=event=>{
    if(event.target===document.querySelector('#one input')) {
      host.cancelled.push(event.key); event.preventDefault();
    }
  }; form.addEventListener('keydown',host.cancelKey,true)`);
  for (const dismissed of [false, true]) {
    if (dismissed) {
      await cdp.evaluate(`form.removeEventListener('keydown',host.cancelKey,true)`);
      await key('Escape');
      await cdp.evaluate(`form.addEventListener('keydown',host.cancelKey,true)`);
    }
    const before = await paletteState();
    for (const value of ['ArrowUp', 'ArrowDown', 'Home', 'End', 'Escape', 'Enter']) {
      await key(value);
      assert.deepEqual(await paletteState(), before, `Host-cancelled ${value}, dismissed=${dismissed}`);
    }
  }
  assert.deepEqual(await cdp.evaluate('[host.cancelled.length,host.submits]'), [12,0]);
  await cdp.evaluate(`form.removeEventListener('keydown',host.cancelKey,true)`);
  await key('ArrowDown');
  await key('ArrowDown');
  await key('Enter');
  assert.deepEqual(await cdp.evaluate(`({ids:host.calls.map(item=>item.id),original:host.calls[0]===definitions[2],submits:host.submits})`),
    { ids:['transform'], original:true, submits:0 });
});

test('injected AltGraph, composition and repeat flags respect the real browser event boundary', async t => {
  t.diagnostic('AltGraph, isComposing, keyCode=229 and repeat are injected flags, not native IME or physical AltGraph evidence.');
  await type('#one input', 'text');
  await key('ArrowDown');
  await key('ArrowDown');
  assert.equal(await activeTitle(), 'Transform text');
  const before = await paletteState();
  const observed = await cdp.evaluate(`(() => {
    const input=document.querySelector('#one input');
    const observations=[];
    for(const flags of [{modifierAltGraph:true},{isComposing:true},{keyCode:229}]) {
      for(const key of ['ArrowUp','ArrowDown','Home','End','Escape','Enter']) {
        const event=new KeyboardEvent('keydown',{key,bubbles:true,cancelable:true,...flags});
        input.dispatchEvent(event);
        observations.push({prevented:event.defaultPrevented,altGraph:event.getModifierState('AltGraph'),
          composing:event.isComposing,keyCode:event.keyCode,trusted:event.isTrusted});
      }
    }
    const repeat=new KeyboardEvent('keydown',{key:'Enter',repeat:true,bubbles:true,cancelable:true});
    input.dispatchEvent(repeat);
    return {observations,repeatPrevented:repeat.defaultPrevented};
  })()`);
  assert.deepEqual(observed, {
    observations:[
      ...Array.from({length:6}, (_,index)=>({prevented:index===5,altGraph:true,composing:false,keyCode:0,trusted:false})),
      ...Array.from({length:6}, ()=>({prevented:false,altGraph:false,composing:true,keyCode:0,trusted:false})),
      ...Array.from({length:6}, ()=>({prevented:false,altGraph:false,composing:false,keyCode:229,trusted:false})),
    ], repeatPrevented:true,
  });
  assert.deepEqual(await paletteState(), before);
  await key('Enter');
  // Simulate holding Enter after the real initial selection; no second callback.
  await cdp.evaluate(`document.querySelector('#one input').dispatchEvent(new KeyboardEvent('keydown',
    {key:'Enter',repeat:true,bubbles:true,cancelable:true}))`);
  assert.deepEqual(await cdp.evaluate(`({ids:host.calls.map(item=>item.id),original:host.calls[0]===definitions[2]})`),
    { ids:['transform'], original:true });
});

test('composition lifecycle leaves unflagged CDP keys to the editor until compositionend', async t => {
  t.diagnostic('Composition lifecycle events are injected; subsequent CDP keys are real browser input. This is not native OS IME or hardware IME form conformance.');
  t.diagnostic('A fixture editor consumes Escape after recording the uncancelled bubbling event, avoiding the non-IME search-clear default.');
  await type('#one input', 'text');
  await key('ArrowDown');
  await key('ArrowDown');
  assert.equal(await activeTitle(), 'Transform text');
  for (const dismissed of [false, true]) {
    if (dismissed) await key('Escape');
    await composition('compositionstart');
    await assertCompositionKeys();
    await composition('compositionend');
  }
  await key('Home');
  assert.equal(await activeTitle(), 'Read content');
  await key('ArrowDown');
  assert.equal(await activeTitle(), 'Transform text');
  await key('Enter');
  await key('Enter');
  assert.deepEqual(await cdp.evaluate(`({
    ids:host.calls.map(item=>item.id),original:host.calls[0]===definitions[2],
    unchanged:JSON.stringify(definitions)===definitionBytes,
  })`), {ids:['transform'],original:true,unchanged:true});
});

test('setState during composition uses the latest frozen catalogue only after composition ends', async () => {
  await type('#one input', 'text');
  await key('End');
  await composition('compositionstart');
  await cdp.evaluate(`window.replacement=deepFreeze({definitions:[definitions[3],definitions[0],definitions[1]],query:' tExT '});
    window.replacementBytes=JSON.stringify(replacement); view.setState(replacement)`);
  assert.deepEqual(await cdp.evaluate(`({
    names:[...document.querySelectorAll('#one [role="option"] > span:first-child')].map(x=>x.textContent),
    active:document.querySelector('#one input').getAttribute('aria-activedescendant'),
  })`), {names:['Write result','Read content'],active:null});
  await assertCompositionKeys();
  await composition('compositionend');
  await key('End');
  assert.equal(await activeTitle(), 'Read content');
  await key('Enter');
  await key('Enter');
  assert.deepEqual(await cdp.evaluate(`({
    ids:host.calls.map(item=>item.id),original:host.calls[0]===replacement.definitions[2],
    unchanged:JSON.stringify(replacement)===replacementBytes&&JSON.stringify(definitions)===definitionBytes,
  })`), {ids:['source'],original:true,unchanged:true});
});

test('empty and unmatched results retain the composition lifecycle across catalogue updates', async () => {
  await click('#one input');
  await composition('compositionstart');
  for (const [catalogue, query, status] of [
    ['[]', '', 'No node definitions are available.'],
    ['definitions', 'no matching node', 'No nodes match your search.'],
  ]) {
    await cdp.evaluate(`view.setState({definitions:${catalogue},query:${JSON.stringify(query)}})`);
    assert.equal(await cdp.evaluate(`document.querySelector('#one [role="status"]').textContent`), status);
    await assertCompositionKeys();
  }
  await cdp.evaluate(`view.setState({definitions,query:'subject'})`);
  await assertCompositionKeys();
  await composition('compositionend');
  await key('ArrowDown');
  assert.equal(await activeTitle(), 'Compose message');
  await key('Enter');
  assert.deepEqual(await cdp.evaluate(`({ids:host.calls.map(item=>item.id),original:host.calls[0]===definitions[0]})`),
    {ids:['compose'],original:true});
});

test('focus departure clears composition without an end event and does not suppress another mount', async () => {
  await type('#one input', 'text');
  await composition('compositionstart');
  await key('ArrowDown');
  assert.equal(await activeTitle(), undefined);
  await key('Tab');
  assert.equal(await cdp.evaluate(`document.activeElement===document.querySelector('#two input')`), true);
  await key('ArrowDown');
  await key('Enter');
  assert.deepEqual(await cdp.evaluate(`({
    calls:host.calls.length,other:host.otherCalls.map(item=>item.id),original:host.otherCalls[0]===otherDefinitions[0],
  })`), {calls:0,other:['asset-store'],original:true});
  await click('#one input');
  await key('End');
  assert.equal(await activeTitle(), 'Write result');
  await key('Enter');
  await key('Enter');
  assert.deepEqual(await cdp.evaluate(`({ids:host.calls.map(item=>item.id),original:host.calls[0]===definitions[3]})`),
    {ids:['publish'],original:true});
});

test('a late compositionend from one mount cannot release another composing input', async () => {
  await type('#one input', 'text');
  await composition('compositionstart');
  await type('#two input', 'asset');
  await composition('compositionstart', '#two input');
  await composition('compositionend');
  await cdp.evaluate(`host.otherKeys=[];
    document.querySelector('#two').addEventListener('keydown',event=>host.otherKeys.push({
      key:event.key,prevented:event.defaultPrevented,composing:event.isComposing,
    }))`);
  await key('End');
  await key('Enter');
  assert.deepEqual(await cdp.evaluate(`({
    active:document.querySelector('#two input').getAttribute('aria-activedescendant'),
    hidden:document.querySelector('#two [role="listbox"]').hidden,
    focused:document.activeElement===document.querySelector('#two input'),
    query:document.querySelector('#two input').value,
    calls:host.otherCalls.length,keys:host.otherKeys,
  })`), {active:null,hidden:false,focused:true,query:'asset',calls:0,keys:[
    {key:'End',prevented:false,composing:false},{key:'Enter',prevented:false,composing:false},
  ]});
  await composition('compositionend', '#two input');
  await key('Home');
  await key('Enter');
  await key('Enter');
  assert.deepEqual(await cdp.evaluate(`({
    calls:host.calls.length,other:host.otherCalls.map(item=>item.id),original:host.otherCalls[0]===otherDefinitions[0],
  })`), {calls:0,other:['asset-store'],original:true});
});

test('pointer selection remains explicit during composition and destroy releases retained input DOM', async () => {
  await type('#one input', 'text');
  await composition('compositionstart');
  await click('#one [role="option"] > span');
  assert.deepEqual(await cdp.evaluate(`({ids:host.calls.map(item=>item.id),original:host.calls[0]===definitions[1]})`),
    {ids:['source'],original:true});
  await cdp.evaluate(`view.setState({definitions,query:'text'})`);
  await composition('compositionstart');
  await cdp.evaluate(`window.retainedInput=document.querySelector('#one input');
    window.retainedOption=document.querySelector('#one [role="option"]');
    view.destroy(); document.querySelector('#one').append(retainedInput); retainedInput.focus()`);
  await observePaletteKeys();
  await composition('compositionend');
  await key('ArrowDown');
  await key('Enter');
  await cdp.evaluate(`retainedOption.click(); view.destroy()`);
  assert.deepEqual(await cdp.evaluate(`({
    keys:host.keys.map(event=>({key:event.key,prevented:event.prevented})),
    ids:host.calls.map(item=>item.id),unchanged:JSON.stringify(definitions)===definitionBytes,
    palette:document.querySelector('#one .plaina-node-palette'),
  })`), {keys:[{key:'ArrowDown',prevented:false},{key:'Enter',prevented:false}],ids:['source'],unchanged:true,palette:null});
  await click('#two input');
  await key('ArrowDown');
  await key('Enter');
  assert.deepEqual(await cdp.evaluate('host.otherCalls.map(item=>item.id)'), ['asset-store']);
});

test('hostile definition and port labels remain literal text', async () => {
  await cdp.evaluate(`view.setState({definitions:[definitions[4]], query:''})`);
  assert.deepEqual(await cdp.evaluate(`({
    text:document.querySelector('#one [role="option"]').textContent,
    images:document.querySelectorAll('#one img').length,
    svgs:document.querySelectorAll('#one svg').length,
    executed:Boolean(host.pwned),
  })`), {
    text:'<img src=x onerror="window.host.pwned=true">Output: <svg onload="window.host.pwned=true">',
    images:0, svgs:0, executed:false,
  });
  await click('#one [role="option"] > span');
  assert.deepEqual(await cdp.evaluate(`({
    selected:host.calls.map(item=>item.id), original:host.calls[0]===definitions[4],
    changed:JSON.stringify(definitions)!==definitionBytes,
    focused:document.activeElement===document.querySelector('#one input'),
  })`), { selected:['hostile'], original:true, changed:false, focused:true });
});

test('empty definitions and no matches expose visible accessible status; setState preserves prior view on invalid input', async () => {
  await cdp.evaluate(`view.setState({definitions:[], query:''})`);
  assert.deepEqual(await cdp.evaluate(`({
    text:document.querySelector('#one [role="status"]').textContent,
    hidden:document.querySelector('#one [role="status"]').hidden,
    visible:document.querySelector('#one [role="status"]').getBoundingClientRect().height > 0,
  })`), { text:'No node definitions are available.', hidden:false, visible:true });
  await cdp.evaluate(`view.setState({definitions, query:'not found'})`);
  assert.equal(await cdp.evaluate(`document.querySelector('#one [role="status"]').textContent`),
    'No nodes match your search.');
  await click('#one input');
  await key('ArrowDown');
  await key('Enter');
  assert.equal(await cdp.evaluate('host.calls.length'), 0);
  assert.equal(await cdp.evaluate(`(() => {
    try { view.setState({definitions:[{id:'broken',title:'Invalid',ports:[{id:'x',label:'X',direction:'sideways'}]}],query:'changed'}); }
    catch (error) { return error instanceof TypeError; }
    return false;
  })()`), true);
  assert.deepEqual(await cdp.evaluate(`({
    query:document.querySelector('#one input').value,
    status:document.querySelector('#one [role="status"]').textContent,
    callbacks:host.calls.length,
  })`), { query:'not found', status:'No nodes match your search.', callbacks:0 });
});

test('mounted palettes and destroy own their DOM, search and selection independently', async () => {
  assert.equal(await cdp.evaluate(`document.querySelector('#one input').getAttribute('aria-controls')
    !== document.querySelector('#two input').getAttribute('aria-controls')`), true);
  await type('#one input', 'text');
  await type('#two input', 'asset');
  await key('ArrowDown');
  await key('Enter');
  assert.deepEqual(await cdp.evaluate(`({
    primary:document.querySelector('#one input').value,
    secondary:document.querySelector('#two input').value,
    primaryCalls:host.calls.length,
    secondaryCalls:host.otherCalls.map(item=>item.id),
    sameObject:host.otherCalls[0]===otherDefinitions[0],
  })`), {
    primary:'text', secondary:'asset', primaryCalls:0,
    secondaryCalls:['asset-store'], sameObject:true,
  });
  await cdp.evaluate(`window.detachedOption=document.querySelector('#one [role="option"]');
    window.detachedInput=document.querySelector('#one input'); view.destroy(); view.destroy();
    detachedOption.click(); detachedInput.dispatchEvent(new KeyboardEvent('keydown', {key:'Enter',bubbles:true}));`);
  assert.deepEqual(await cdp.evaluate(`({
    palette:document.querySelector('#one .plaina-node-palette'),
    hostContent:document.querySelector('#one > p').textContent,
    otherExists:Boolean(document.querySelector('#two .plaina-node-palette')),
    primaryCalls:host.calls.length,
  })`), { palette:null, hostContent:'Host content one', otherExists:true, primaryCalls:0 });
  assert.equal(await cdp.evaluate(`(() => {
    try { view.setState({definitions,query:''}); } catch (error) { return /destroyed/.test(error.message); }
    return false;
  })()`), true);
  await cdp.evaluate(`other.setState({definitions:otherDefinitions, query:'stored'})`);
  await click('#two input');
  await key('ArrowDown');
  await key('Enter');
  assert.deepEqual(await cdp.evaluate('host.otherCalls.map(item=>item.id)'), ['asset-store', 'asset-store']);
});

test('setState adopts a new catalogue and query atomically without selecting stale definitions', async () => {
  await click('#one input');
  await key('End');
  const nextDefinition = {id:'write-archive', title:'Archive notes', ports:[
    {id:'file', label:'UTF-8 content', direction:'in'},
  ], metadata:{extension:'.txt'}};
  await cdp.evaluate(`window.nextState=deepFreeze({definitions:[${JSON.stringify(nextDefinition)}],query:'utf-8'});
    view.setState(nextState)`);
  assert.deepEqual(await cdp.evaluate(`({
    query:document.querySelector('#one input').value,
    focused:document.activeElement===document.querySelector('#one input'),
    active:document.querySelector('#one input').getAttribute('aria-activedescendant'),
    names:[...document.querySelectorAll('#one [role="option"] > span:first-child')].map(x=>x.textContent),
    calls:host.calls.length,
  })`), { query:'utf-8', focused:true, active:null, names:['Archive notes'], calls:0 });
  await key('Enter');
  assert.deepEqual(await cdp.evaluate(`({
    selected:host.calls, original:host.calls[0]===nextState.definitions[0],
    query:nextState.query, firstStateUntouched:JSON.stringify(definitions)===definitionBytes,
  })`), { selected:[nextDefinition], original:true, query:'utf-8', firstStateUntouched:true });
  await cdp.evaluate(`view.setState({definitions, query:''})`);
  assert.deepEqual(await cdp.evaluate(`[
    document.querySelector('#one input').getAttribute('aria-expanded'),
    document.querySelector('#one [role="status"]').hidden,
    host.calls.length,
  ]`), ['true',true,1]);
});

test('Enter inside a host form never submits while searching, empty, dismissed or selecting', async () => {
  await encloseInForm();
  await type('#one input', 'no matching node');
  await key('Enter');
  await cdp.evaluate(`view.setState({definitions:[],query:''})`);
  await key('Enter');
  await cdp.evaluate(`view.setState({definitions,query:'compose'})`);
  await key('Escape');
  await key('Enter');
  assert.deepEqual(await cdp.evaluate('[host.calls.length,host.submits]'), [0,0]);
  await type('#one input', 'subject');
  await key('Enter');
  await key('Enter');
  assert.deepEqual(await cdp.evaluate('[host.calls.map(item=>item.id),host.submits]'), [['compose'],0]);
});

test('keyboard navigation keeps the active option visible in a long result list and Tab moves normally', async () => {
  await cdp.evaluate(`window.longDefinitions=Array.from({length:40}, (_,index)=>({
    id:'field-'+index, title:'Text field '+index, ports:[],
  })); view.setState({definitions:longDefinitions,query:''})`);
  await click('#one input');
  await key('End');
  assert.equal(await activeTitle(), 'Text field 39');
  assert.deepEqual(await cdp.evaluate(`(() => {
    const search=document.querySelector('#one input');
    const list=document.querySelector('#one [role="listbox"]');
    const active=document.getElementById(search.getAttribute('aria-activedescendant'));
    const bounds=active.getBoundingClientRect(), viewport=list.getBoundingClientRect();
    return {scrolled:list.scrollTop>0, visible:bounds.top>=viewport.top&&bounds.bottom<=viewport.bottom,
      selected:active.getAttribute('aria-selected'), focused:document.activeElement===search};
  })()`), { scrolled:true, visible:true, selected:'true', focused:true });
  await key('Enter');
  assert.deepEqual(await cdp.evaluate('host.calls.map(item=>item.id)'), ['field-39']);
  await key('Tab');
  assert.equal(await cdp.evaluate(`document.activeElement===document.querySelector('#two input')`), true);
});

test('invalid mounts and malformed updates fail without disturbing the caller or a working view', async () => {
  assert.deepEqual(await cdp.evaluate(`(async () => {
    const {mountPalette}=await import('/palette.js');
    const container=document.querySelector('#one');
    const before=container.innerHTML;
    const errors=[
      {container:null,state:originalState,onSelect:()=>{}},
      {container,state:originalState,onSelect:null},
      {container,state:{definitions,query:12},onSelect:()=>{}},
      {container,state:{definitions:[definitions[0],definitions[0]],query:''},onSelect:()=>{}},
    ].map(options=>{try{mountPalette(options);return false;}catch(error){return error instanceof TypeError;}});
    return {errors,unchanged:before===container.innerHTML,calls:host.calls.length};
  })()`), { errors:[true,true,true,true], unchanged:true, calls:0 });
});
