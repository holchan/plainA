import assert from 'node:assert/strict';
import { after, afterEach, before, beforeEach, test } from 'node:test';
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

before(async t => {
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
  const version = await cdp.call('Browser.getVersion');
  t.diagnostic(`Node ${process.version}; ${version.product}; actual assets: ${assets}`);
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
    window.host = { calls: [], otherCalls: [], fetches: [] };
    const fetch = window.fetch;
    window.fetch = (...args) => { host.fetches.push(String(args[0])); return fetch(...args); };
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

afterEach(async () => {
  assert.deepEqual(await cdp.evaluate('host.fetches'), [], 'Palette interactions never fetch catalogue or workspace data');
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

async function visibleTitles(selector = '#one') {
  return cdp.evaluate(`[...document.querySelectorAll(${JSON.stringify(`${selector} [role="option"]`)})]
    .filter(option=>option.getBoundingClientRect().height>0)
    .map(option=>option.querySelector('span').textContent)`);
}

test('identifier search matches literal definition and port IDs with local direction filtering', async () => {
  await cdp.evaluate(`window.identifierDefinitions=deepFreeze([
    {id:'http-request',title:'Send',ports:[{id:'authorization',label:'Credential',direction:'in'}]},
    {id:'literal',title:'Literal',ports:[]},
    {id:'urn:part.[x]+?🧩',title:'Utility',ports:[{id:'token/(🛰️).*',label:'Result',direction:'out'}]},
  ]); view.setState({definitions:identifierDefinitions,query:''});
  window.resourcesBefore=performance.getEntriesByType('resource').map(entry=>entry.name);`);
  assert.deepEqual(await visibleTitles(), ['Send','Literal','Utility'], 'Keep supplied order');
  for (const query of [' HTTP-REQ ', 'AUTHORIZ', 'Credential']) {
    await type('#one input', query);
    assert.deepEqual(await visibleTitles(), ['Send'], query);
    await chooseDirection('out');
    assert.deepEqual(await visibleTitles(), [], 'Direction and any search field combine with AND');
    await chooseDirection('all');
    assert.deepEqual(await visibleTitles(), ['Send']);
  }
  for (const query of ['[x]+?🧩', 'token/(🛰️).*']) {
    await type('#one input', query);
    assert.deepEqual(await visibleTitles(), ['Utility'], 'Punctuation and supplementary Unicode are literal');
  }
  await type('#one input', '^http.*');
  assert.deepEqual(await visibleTitles(), [], 'IDs are never interpreted as patterns');
  assert.deepEqual(await cdp.evaluate('[host.calls.length,host.otherCalls.length]'), [0,0]);
  assert.equal(await cdp.evaluate(`JSON.stringify(resourcesBefore)===JSON.stringify(
    performance.getEntriesByType('resource').map(entry=>entry.name))`), true,
  'Search and direction changes make no network requests');
  await type('#one input', 'AUTHORIZ');
  await key('Enter');
  assert.equal(await cdp.evaluate('host.calls.length===1 && host.calls[0]===identifierDefinitions[0]'), true);
  await type('#one input', '[x]+?🧩');
  await click('#one [role="option"] > span');
  assert.equal(await cdp.evaluate('host.calls.length===2 && host.calls[1]===identifierDefinitions[2]'), true);
});

test('identifier search keeps accepted snapshots until a valid replacement is adopted', async () => {
  await cdp.evaluate(`window.mutableDefinitions=[
    {id:'http-request',title:'Send',ports:[{id:'authorization',label:'Credential',direction:'in'}]},
    {id:'http-other',title:'Deliver',ports:[]},
  ]; view.setState({definitions:mutableDefinitions,query:''});
  mutableDefinitions[0].id='smtp-request'; mutableDefinitions[0].ports[0].id='bearer';
  mutableDefinitions[1].id='smtp-other';`);
  for (const [query, expected] of [
    ['HTTP-REQ',['Send']], ['AUTHORIZ',['Send']], ['smtp',[]], ['bearer',[]],
  ]) {
    await type('#one input', query);
    assert.deepEqual(await visibleTitles(), expected, 'Caller edits cannot change accepted searchable IDs');
  }
  await type('#one input', 'http-');
  await key('End');
  assert.equal(await activeTitle(), 'Deliver');
  await cdp.evaluate(`document.querySelector('#one input').setSelectionRange(1,4,'backward');
    window.acceptedOption=document.querySelector('#one [aria-selected="true"]');`);
  const before = await cdp.evaluate(`({html:document.querySelector('#one').innerHTML,
    query:document.querySelector('#one input').value,
    caret:[document.querySelector('#one input').selectionStart,document.querySelector('#one input').selectionEnd]})`);
  for (const invalid of [
    "[{id:42,title:'Broken',ports:[]}]",
    "[{id:'replacement',title:'Broken',ports:[{id:null,label:'Port',direction:'in'}]}]",
  ]) {
    assert.equal(await cdp.evaluate(`(() => {try {
      view.setState({definitions:${invalid},query:'changed'},{preserveNavigation:true});
    } catch(error) {return error instanceof TypeError;} return false;})()`), true);
    assert.deepEqual(await cdp.evaluate(`({html:document.querySelector('#one').innerHTML,
      query:document.querySelector('#one input').value,
      caret:[document.querySelector('#one input').selectionStart,document.querySelector('#one input').selectionEnd]})`), before);
    assert.equal(await cdp.evaluate('acceptedOption===document.querySelector(\'#one [aria-selected="true"]\')'), true);
  }
  assert.equal(await cdp.evaluate('host.calls.length'), 0);
  await key('Enter');
  assert.equal(await cdp.evaluate('host.calls.length===1 && host.calls[0]===mutableDefinitions[1]'), true);
  await cdp.evaluate(`view.setState({definitions:mutableDefinitions,query:'http-'})`);
  assert.deepEqual(await visibleTitles(), [], 'Accepted replacement IDs remove old matches');
  await type('#one input', 'smtp-');
  assert.deepEqual(await visibleTitles(), ['Send','Deliver']);
  await type('#one input', 'AUTHORIZ');
  assert.deepEqual(await visibleTitles(), []);
  await type('#one input', 'bearer');
  assert.deepEqual(await visibleTitles(), ['Send']);
  await click('#one [role="option"] > span');
  assert.equal(await cdp.evaluate('host.calls.length===2 && host.calls[1]===mutableDefinitions[0]'), true);
});

test('identifier search refresh preserves navigation by accepted ID and clears disappeared matches', async () => {
  await cdp.evaluate(`window.first={id:'http-first',title:'Send',ports:[]};
    window.second={id:'http-second',title:'Deliver',ports:[]};
    view.setState({definitions:[first,second],query:''});`);
  await type('#one input', ' HTTP- ');
  await key('End');
  await cdp.evaluate(`window.current={id:'http-second',title:'Updated',ports:[]};
    document.querySelector('#one input').setSelectionRange(1,5,'backward');
    view.setState({definitions:[current,first],query:' HTTP- '},{preserveNavigation:true});`);
  assert.equal(await activeTitle(), 'Updated');
  assert.deepEqual(await cdp.evaluate(`({value:document.querySelector('#one input').value,
    caret:[document.querySelector('#one input').selectionStart,document.querySelector('#one input').selectionEnd]})`),
  {value:' HTTP- ',caret:[1,5]});
  await cdp.evaluate(`view.setState({definitions:[first],query:' HTTP- '},{preserveNavigation:true})`);
  assert.equal(await activeTitle(), undefined);
  await cdp.evaluate(`view.setState({definitions:[current,first],query:' HTTP- '},{preserveNavigation:true})`);
  assert.equal(await activeTitle(), undefined, 'Reappearance must not resurrect an active choice');
  await key('End');
  await key('Escape');
  await cdp.evaluate(`view.setState({definitions:[first,current],query:' HTTP- '},{preserveNavigation:true})`);
  assert.deepEqual(await visibleTitles(), [], 'Refresh keeps dismissed results hidden');
  await key('ArrowDown');
  assert.equal(await activeTitle(), 'Send');
  await key('End');
  assert.equal(await cdp.evaluate('host.calls.length'), 0);
  await key('Enter');
  assert.equal(await cdp.evaluate('host.calls.length===1 && host.calls[0]===current'), true);
});

test('identifier search and replacement IDs stay independent across two mounts', async () => {
  await cdp.evaluate(`window.shared={id:'http-request',title:'Send',ports:[
    {id:'authorization',label:'Credential',direction:'in'}]};
    view.setState({definitions:[shared],query:''});
    other.setState({definitions:[shared],query:''});`);
  await type('#one input', 'HTTP-REQ');
  await type('#two input', 'AUTHORIZ');
  assert.deepEqual(await visibleTitles(), ['Send']);
  assert.deepEqual(await visibleTitles('#two'), ['Send']);
  await chooseDirection('out');
  assert.deepEqual(await visibleTitles(), []);
  assert.deepEqual(await visibleTitles('#two'), ['Send']);
  await cdp.evaluate(`window.replacement={id:'smtp-request',title:'Send',ports:[
    {id:'bearer',label:'Credential',direction:'out'}]};
    view.setState({definitions:[replacement],query:'smtp-'},{preserveNavigation:true});`);
  assert.deepEqual(await visibleTitles(), ['Send']);
  assert.deepEqual(await visibleTitles('#two'), ['Send']);
  assert.equal(await cdp.evaluate('document.querySelector(\'#two input\').value'), 'AUTHORIZ');
  assert.deepEqual(await cdp.evaluate('[host.calls.length,host.otherCalls.length]'), [0,0]);
  await click('#two [role="option"] > span');
  await click('#one [role="option"] > span');
  assert.deepEqual(await cdp.evaluate(`({first:host.calls.length===1 && host.calls[0]===replacement,
    second:host.otherCalls.length===1 && host.otherCalls[0]===shared})`), {first:true,second:true});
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
  assert.equal(await cdp.evaluate(`document.activeElement===document.querySelector('#one select')`), true);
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

test('same-query refresh retains a nonfirst ID through insertion, reordering and replacement with current object identity', async () => {
  await type('#one input', ' tExT ');
  await key('ArrowDown');
  await key('ArrowDown');
  assert.equal(await activeTitle(), 'Transform text');
  await cdp.evaluate(`window.savedInput=document.querySelector('#one input'); savedInput.setSelectionRange(3,3)`);
  await key('Home', 8);
  await cdp.evaluate(`window.replacement=deepFreeze({id:'transform',title:'Reformat document',ports:[
      {id:'payload',label:'Text payload',direction:'in'},
      {id:'report',label:'Report',direction:'out'},
    ],implementation:{revision:2}});
    window.refresh=deepFreeze({definitions:[
      ...Array.from({length:24},(_,i)=>({id:'prefix-'+i,title:'Text prefix '+i,ports:[]})),
      definitions[3],definitions[1],replacement,
      ...Array.from({length:20},(_,i)=>({id:'suffix-'+i,title:'Text suffix '+i,ports:[]})),
    ],query:' tExT '});
    window.refreshBytes=JSON.stringify(refresh);
    window.refreshOptions=Object.freeze({preserveNavigation:true});
    view.setState(refresh,refreshOptions)`);
  assert.equal(await activeTitle(), 'Reformat document', 'Refresh must retain the chosen ID with its latest title');
  assert.deepEqual(await cdp.evaluate(`(() => {
    const input=document.querySelector('#one input'),list=document.querySelector('#one [role="listbox"]');
    const active=document.getElementById(input.getAttribute('aria-activedescendant'));
    const bounds=active.getBoundingClientRect(),viewport=list.getBoundingClientRect();
    return {sameInput:input===savedInput,focused:document.activeElement===input,
      query:input.value,selection:[input.selectionStart,input.selectionEnd,input.selectionDirection],
      activeId:active.id===list.id+'-option-26',title:active.querySelector('span').textContent,
      ports:active.querySelector('.plaina-palette-ports').textContent,
      selected:[...list.querySelectorAll('[aria-selected="true"]')].map(x=>x.dataset.paletteIndex),
      scrolled:list.scrollTop>0,
      visible:bounds.top>=viewport.top&&bounds.bottom<=viewport.bottom,calls:host.calls.length};
  })()`), {
    sameInput:true,focused:true,query:' tExT ',selection:[0,3,'backward'],
    activeId:true,title:'Reformat document',ports:'Input: Text payloadOutput: Report',
    selected:['26'],scrolled:true,visible:true,calls:0,
  });
  const scrollTop = await cdp.evaluate(`document.querySelector('#one [role="listbox"]').scrollTop`);
  await cdp.evaluate('view.setState(refresh,refreshOptions)');
  assert.equal(await cdp.evaluate(`document.querySelector('#one [role="listbox"]').scrollTop`), scrollTop,
    'An already visible retained option must not move the list');
  await cdp.evaluate(`view.setState({definitions:[{id:'ahead',title:'Text ahead',ports:[]},replacement,
    ...refresh.definitions.filter(x=>x.id!=='transform')],query:' tExT '},{preserveNavigation:true})`);
  assert.deepEqual(await cdp.evaluate(`(() => {
    const list=document.querySelector('#one [role="listbox"]');
    const active=document.getElementById(savedInput.getAttribute('aria-activedescendant'));
    const bounds=active.getBoundingClientRect(),viewport=list.getBoundingClientRect();
    return {index:active.dataset.paletteIndex,title:active.querySelector('span').textContent,
      visible:bounds.top>=viewport.top&&bounds.bottom<=viewport.bottom,
      scrollDecreased:list.scrollTop<${scrollTop},pageScroll:window.scrollY};
  })()`), {index:'1',title:'Reformat document',visible:true,scrollDecreased:true,pageScroll:0});
  await key('Enter');
  await key('Enter');
  assert.deepEqual(await cdp.evaluate(`({ids:host.calls.map(x=>x.id),original:host.calls[0]===replacement,
    frozen:JSON.stringify(refresh)===refreshBytes&&JSON.stringify(definitions)===definitionBytes,
    options:refreshOptions.preserveNavigation})`), {ids:['transform'],original:true,frozen:true,options:true});
});

test('repeated preserving refreshes keep the viewport stable inside an oversized active option', async t => {
  await cdp.evaluate(`window.oversized=deepFreeze({id:'text-channels',title:'Text channels',ports:
    Array.from({length:60},(_,i)=>({id:'channel-'+i,
      label:'Text channel '+i+' with a detailed description of the accepted content',direction:'in'}))});
    window.tallState=deepFreeze({definitions:[
      ...Array.from({length:5},(_,i)=>({id:'before-'+i,title:'Text before '+i,ports:[]})),
      oversized,
      ...Array.from({length:6},(_,i)=>({id:'after-'+i,title:'Text after '+i,ports:[]})),
    ],query:'text'});
    view.setState(tallState)`);
  await type('#one input', 'text');
  for (let i=0;i<6;i++) await key('ArrowDown');
  assert.equal(await activeTitle(), 'Text channels');
  const geometry = () => cdp.evaluate(`(() => {
    const input=document.querySelector('#one input'),list=document.querySelector('#one [role="listbox"]');
    const active=document.getElementById(input.getAttribute('aria-activedescendant'));
    const bounds=active.getBoundingClientRect(),top=list.getBoundingClientRect().top+list.clientTop;
    return {scroll:list.scrollTop,optionHeight:bounds.height,listHeight:list.clientHeight,
      top:bounds.top-top,bottom:bounds.bottom-top-list.clientHeight,
      index:active.dataset.paletteIndex,title:active.querySelector('span').textContent,
      selected:active.getAttribute('aria-selected'),focused:document.activeElement===input,
      pageScroll:window.scrollY,calls:host.calls.length};
  })()`);
  const navigated = await geometry();
  assert.ok(navigated.optionHeight>navigated.listHeight+100, 'The actual option must exceed the scrollport');
  const point = await position('#one [role="listbox"]');
  await cdp.call('Input.dispatchMouseEvent', {type:'mouseMoved',...point});
  await cdp.call('Input.dispatchMouseEvent', {type:'mouseWheel',...point,deltaX:0,deltaY:100});
  await until(async () => (await geometry()).scroll>=navigated.scroll+100,
    'Pointer wheel did not scroll inside the oversized option');
  const before = await geometry();
  assert.ok(before.top<0&&before.bottom>0, 'The viewport must start strictly inside the active option');
  assert.equal(before.index, '5');
  assert.equal(before.title, 'Text channels');
  assert.equal(before.selected, 'true');
  assert.equal(before.focused, true);
  assert.equal(before.calls, 0);
  t.diagnostic(`Oversized option/list heights: ${before.optionHeight}/${before.listHeight}; scrollTop: ${before.scroll}`);
  for (let i=0;i<4;i++) {
    await cdp.evaluate('view.setState(tallState,{preserveNavigation:true})');
    assert.deepEqual(await geometry(), before, 'Identical refresh must preserve the intra-option viewport');
  }
  await key('Enter');
  await key('Enter');
  assert.deepEqual(await cdp.evaluate(`({ids:host.calls.map(x=>x.id),original:host.calls[0]===oversized})`),
    {ids:['text-channels'],original:true});
});

test('pointer selection after preserving refresh returns the refreshed original object', async () => {
  await type('#one input', 'text');
  await key('ArrowDown');
  await key('ArrowDown');
  await cdp.evaluate(`window.current=deepFreeze({id:'transform',title:'Current text conversion',ports:[]});
    view.setState({definitions:[definitions[3],definitions[1],current],query:'text'},{preserveNavigation:true})`);
  assert.equal(await activeTitle(), 'Current text conversion');
  assert.equal(await cdp.evaluate('host.calls.length'), 0);
  await click('#one [aria-selected="true"] > span');
  await key('Enter');
  assert.deepEqual(await cdp.evaluate(`({ids:host.calls.map(x=>x.id),original:host.calls[0]===current,
    focused:document.activeElement===document.querySelector('#one input')})`),
    {ids:['transform'],original:true,focused:true});
});

test('preserving refresh clears vanished or filtered choices and never resurrects them', async () => {
  for (const [definitionsExpression, message] of [
    ['[definitions[1],definitions[3]]', ''],
    [`[definitions[1],{id:'transform',title:'Numeric operation',ports:[{id:'n',label:'Number',direction:'in'}]}]`, ''],
    ['[]', 'No node definitions are available.'],
    [`[{id:'transform',title:'Numeric operation',ports:[]}]`, 'No nodes match your search.'],
  ]) {
    await cdp.evaluate(`view.setState({definitions,query:'text'})`);
    await click('#one input');
    await key('ArrowDown');
    await key('ArrowDown');
    assert.equal(await activeTitle(), 'Transform text');
    await cdp.evaluate(`view.setState({definitions:${definitionsExpression},query:'text'},{preserveNavigation:true})`);
    assert.deepEqual(await cdp.evaluate(`({
      active:document.querySelector('#one input').getAttribute('aria-activedescendant'),
      selected:document.querySelectorAll('#one [aria-selected="true"]').length,
      status:document.querySelector('#one [role="status"]').textContent,calls:host.calls.length,
    })`), {active:null,selected:0,status:message,calls:0});
    await cdp.evaluate(`view.setState({definitions,query:'text'},{preserveNavigation:true})`);
    assert.equal(await activeTitle(), undefined, 'Reappearance must not restore a lost choice');
    await key('ArrowDown');
    assert.equal(await activeTitle(), 'Read content', 'Ordinary navigation starts fresh after a lost choice');
  }
});

test('changed query and default or false replacement reset navigation and dismissal', async () => {
  for (const [query, options] of [
    ['text', ''], ['text', ',{}'], ['text', ',{preserveNavigation:false}'],
    [' text ', ',{preserveNavigation:true}'], ['TEXT', ',{preserveNavigation:true}'],
  ]) {
    for (const dismissed of [false, true]) {
      await type('#one input', 'text');
      await key('ArrowDown');
      await key('ArrowDown');
      assert.equal(await activeTitle(), 'Transform text');
      if (dismissed) await key('Escape');
      await cdp.evaluate(`view.setState({definitions,query:${JSON.stringify(query)}}${options})`);
      assert.deepEqual(await cdp.evaluate(`({
        query:document.querySelector('#one input').value,
        active:document.querySelector('#one input').getAttribute('aria-activedescendant'),
        expanded:document.querySelector('#one input').getAttribute('aria-expanded'),
        hidden:document.querySelector('#one [role="listbox"]').hidden,calls:host.calls.length,
      })`), {query,active:null,expanded:'true',hidden:false,calls:0});
    }
  }
  await key('Enter');
  assert.deepEqual(await cdp.evaluate('host.calls.map(x=>x.id)'), ['source'], 'Reset retains the existing first-match Enter behavior');
});

test('same-query refresh preserves dismissal, external focus and mount isolation until explicit typing or navigation', async () => {
  await type('#one input', 'text');
  await key('End');
  await key('Escape');
  await cdp.evaluate(`window.savedInput=document.querySelector('#one input'); savedInput.setSelectionRange(1,3,'backward')`);
  await type('#two input', 'asset');
  await key('ArrowDown');
  const otherBefore = await cdp.evaluate(`document.querySelector('#two').innerHTML`);
  await cdp.evaluate(`view.setState({definitions:[definitions[3],definitions[2]],query:'text'},{preserveNavigation:true})`);
  assert.deepEqual(await cdp.evaluate(`({
    sameInput:document.querySelector('#one input')===savedInput,
    focused:document.activeElement===document.querySelector('#two input'),
    selection:[savedInput.selectionStart,savedInput.selectionEnd,savedInput.selectionDirection],
    active:savedInput.getAttribute('aria-activedescendant'),expanded:savedInput.getAttribute('aria-expanded'),
    hidden:document.querySelector('#one [role="listbox"]').hidden,calls:host.calls.length,
  })`), {sameInput:true,focused:true,selection:[1,3,'backward'],active:null,expanded:'false',hidden:true,calls:0});
  assert.equal(await cdp.evaluate(`document.querySelector('#two').innerHTML`), otherBefore);
  await key('Enter');
  assert.deepEqual(await cdp.evaluate('host.otherCalls.map(x=>x.id)'), ['asset-store']);
  await click('#one input');
  await key('Enter');
  assert.equal(await cdp.evaluate('host.calls.length'), 0);
  await key('ArrowDown');
  assert.equal(await activeTitle(), 'Write result');
  await key('Escape');
  await cdp.evaluate(`view.setState({definitions,query:'text'},{preserveNavigation:true})`);
  await type('#one input', 'subject');
  await key('Enter');
  assert.deepEqual(await cdp.evaluate('host.calls.map(x=>x.id)'), ['compose']);
});

test('open preserving refresh never steals external focus or scrolls an already visible list', async () => {
  await type('#one input', 'text');
  await key('End');
  await click('#two input');
  await cdp.evaluate(`view.setState({definitions:[definitions[2],definitions[3],definitions[1]],query:'text'},
    {preserveNavigation:true})`);
  assert.equal(await activeTitle(), 'Write result');
  assert.equal(await cdp.evaluate(`document.activeElement===document.querySelector('#two input')`), true);
  assert.equal(await cdp.evaluate('host.calls.length'), 0);
});

test('preserving refresh keeps composition guard across open and dismissed views before real unflagged keys', async t => {
  t.diagnostic('Composition lifecycle is injected; navigation and Enter after refresh are real unflagged CDP keys, not native OS IME evidence.');
  for (const dismissed of [false, true]) {
    await type('#one input', 'text');
    await key('ArrowDown');
    await key('ArrowDown');
    if (dismissed) await key('Escape');
    await composition('compositionstart');
    await cdp.evaluate(`window.current=deepFreeze({id:'transform',title:'Updated text operation',ports:[]});
      view.setState({definitions:[definitions[3],definitions[1],current],query:'text'},{preserveNavigation:true})`);
    assert.equal(await activeTitle(), dismissed ? undefined : 'Updated text operation');
    await assertCompositionKeys();
    await composition('compositionend');
    if (dismissed) await key('End');
    await key('Enter');
    await key('Enter');
    assert.deepEqual(await cdp.evaluate(`({ids:host.calls.map(x=>x.id),latest:host.calls.at(-1)===current})`),
      {ids:dismissed ? ['transform','transform'] : ['transform'],latest:true});
  }
});

test('preserving refresh respects host cancellation, modifiers, held Enter, forms and destroyed listeners', async () => {
  await encloseInForm();
  await type('#one input', 'text');
  await key('ArrowDown');
  await key('ArrowDown');
  await cdp.evaluate(`view.setState({definitions:[definitions[3],definitions[2],definitions[1]],query:'text'},
    {preserveNavigation:true});
    host.cancelKey=event=>event.preventDefault(); form.addEventListener('keydown',host.cancelKey,true)`);
  const before = await paletteState();
  for (const value of ['Home','End','ArrowDown','Escape','Enter']) {
    await key(value);
    assert.deepEqual(await paletteState(), before);
  }
  await cdp.evaluate(`form.removeEventListener('keydown',host.cancelKey,true)`);
  for (const modifier of [1,2,4,8,15]) {
    for (const value of ['Home','End','ArrowDown','Enter']) {
      await key(value,modifier);
      assert.deepEqual(await paletteState(), before);
    }
  }
  await cdp.call('Input.dispatchKeyEvent', {type:'keyDown',key:'Enter',code:'Enter',
    windowsVirtualKeyCode:13,text:'\r',autoRepeat:true});
  await cdp.call('Input.dispatchKeyEvent', {type:'keyUp',key:'Enter'});
  assert.deepEqual(await paletteState(), before);
  assert.equal(await cdp.evaluate('host.submits'), 0);
  await key('Enter');
  await cdp.evaluate(`view.setState({definitions,query:'text'},{preserveNavigation:true})`);
  await key('Enter');
  assert.deepEqual(await cdp.evaluate('[host.calls.map(x=>x.id),host.submits]'), [['transform'],0]);
  await key('ArrowDown');
  await cdp.evaluate(`window.retainedInput=document.querySelector('#one input');
    window.retainedOption=document.querySelector('#one [role="option"]');
    view.destroy(); document.querySelector('#one').append(retainedInput); retainedInput.focus()`);
  await observePaletteKeys();
  await key('ArrowDown');
  await key('Enter');
  await cdp.evaluate('retainedOption.click()');
  assert.deepEqual(await cdp.evaluate(`({ids:host.calls.map(x=>x.id),keys:host.keys.map(x=>({key:x.key,prevented:x.prevented}))})`),
    {ids:['transform'],keys:[{key:'ArrowDown',prevented:false},{key:'Enter',prevented:false}]});
});

test('invalid refresh options or state preserve exact usable navigation and allow a corrected frozen refresh', async () => {
  await type('#one input', 'text');
  await key('ArrowDown');
  await key('ArrowDown');
  await cdp.evaluate(`window.savedInput=document.querySelector('#one input');
    window.savedOption=document.querySelector('#one [aria-selected="true"]'); savedInput.setSelectionRange(1,3,'backward');
    window.corrected=deepFreeze({definitions:[definitions[3],definitions[2],definitions[1]],query:'text'});
    window.correctedBytes=JSON.stringify(corrected)`);
  const readView = () => cdp.evaluate(`({html:document.querySelector('#one').innerHTML,query:savedInput.value,
    selection:[savedInput.selectionStart,savedInput.selectionEnd,savedInput.selectionDirection],
    scroll:document.querySelector('#one [role="listbox"]').scrollTop,focused:document.activeElement===savedInput,
    input:savedInput===document.querySelector('#one input'),option:savedOption===document.querySelector('#one [aria-selected="true"]'),
    calls:host.calls.length})`);
  const before = await readView();
  for (const options of ['null','true','[]',"'true'",'new Date()',
    '{preserveNavigation:1}','{preserveNavigation:undefined}','{preserveNavigation:null}',
    '{preserveNavigation:true,unknown:false}',"{[Symbol('unknown')]:true}",
    'Object.create({preserveNavigation:true})']) {
    assert.equal(await cdp.evaluate(`(() => {try {view.setState(corrected,${options});}
      catch(error){return error instanceof TypeError;} return false;})()`), true, options);
    assert.deepEqual(await readView(), before, options);
  }
  for (const state of ['null',"{definitions,query:12}",
    "{definitions:[definitions[3],definitions[3]],query:'changed'}",
    "{definitions:[definitions[3],{id:'bad',title:'Bad',ports:[{id:'x',label:'X',direction:'sideways'}]}],query:'changed'}"]) {
    assert.equal(await cdp.evaluate(`(() => {try {view.setState(${state},{preserveNavigation:true});}
      catch(error){return error instanceof TypeError;} return false;})()`), true);
    assert.deepEqual(await readView(), before);
  }
  await cdp.evaluate('view.setState(corrected,Object.freeze({preserveNavigation:true}))');
  assert.equal(await activeTitle(), 'Transform text');
  await key('Enter');
  await key('Enter');
  assert.deepEqual(await cdp.evaluate(`({ids:host.calls.map(x=>x.id),original:host.calls[0]===definitions[2],
    unchanged:JSON.stringify(corrected)===correctedBytes&&JSON.stringify(definitions)===definitionBytes})`),
    {ids:['transform'],original:true,unchanged:true});
});

for (const field of ['definitions', 'ports']) {
  test(`sparse ${field} slots are refused atomically and leave accepted selection usable`, async () => {
    const sparseArrays = field === 'definitions'
      ? ['Array(1)', '[definitions[1],,]']
      : ['Array(1)', "[{id:'source',label:'Text source',direction:'in'},,]"];
    for (const sparse of sparseArrays) {
      for (const options of ['', ',{preserveNavigation:true}', ',{preserveNavigation:false}']) {
        await cdp.evaluate(`host.calls=[]; view.setState({definitions,query:''})`);
        await type('#one input', 'text');
        await key('ArrowDown');
        await key('ArrowDown');
        assert.equal(await activeTitle(), 'Transform text');
        await cdp.evaluate(`window.savedInput=document.querySelector('#one input');
          window.savedOption=document.querySelector('#one [aria-selected="true"]');
          savedInput.setSelectionRange(1,3,'backward');
          window.rejected=deepFreeze({definitions:${field === 'definitions' ? sparse :
            `[{id:'broken',title:'Text from rejected refresh',ports:${sparse}}]`},query:'text'});
          window.rejectedBytes=JSON.stringify(rejected)`);
        const readView = () => cdp.evaluate(`({html:document.querySelector('#one').innerHTML,
          query:savedInput.value,selection:[savedInput.selectionStart,savedInput.selectionEnd,savedInput.selectionDirection],
          focused:document.activeElement===savedInput,input:savedInput===document.querySelector('#one input'),
          option:savedOption===document.querySelector('#one [aria-selected="true"]'),
          scroll:document.querySelector('#one [role="listbox"]').scrollTop,calls:host.calls.length})`);
        const before = await readView();
        assert.equal(await cdp.evaluate(`(() => {
          try {view.setState(rejected${options});} catch(error) {return error instanceof TypeError;}
          return false;
        })()`), true, `Reject ${field}: ${sparse}, options: ${options || 'omitted'}`);
        assert.deepEqual(await readView(), before, 'Refusal must retain the exact option, view, focus and selection');
        await key('Enter');
        await key('Enter');
        assert.deepEqual(await cdp.evaluate(`({ids:host.calls.map(x=>x.id),original:host.calls[0]===definitions[2],
          unchanged:JSON.stringify(rejected)===rejectedBytes&&JSON.stringify(definitions)===definitionBytes})`),
          {ids:['transform'],original:true,unchanged:true}, 'A refused definition must never become selectable');

        await key('ArrowDown');
        await key('ArrowDown');
        await cdp.evaluate(`window.correctedDefinition=deepFreeze({id:'transform',title:'Revised text operation',ports:[]});
          view.setState(deepFreeze({definitions:[definitions[1],correctedDefinition],query:'text'}),
            Object.freeze({preserveNavigation:true}))`);
        assert.equal(await activeTitle(), 'Revised text operation');
        await key('Enter');
        await key('Enter');
        assert.deepEqual(await cdp.evaluate(`({ids:host.calls.map(x=>x.id),latest:host.calls[1]===correctedDefinition})`),
          {ids:['transform','transform'],latest:true}, 'A corrected refresh must remain usable after refusal');
      }
    }
  });
}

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
  assert.equal(await cdp.evaluate(`document.activeElement===document.querySelector('#one select')`), true);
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
      {container,state:{definitions:Array(1),query:''},onSelect:()=>{}},
      {container,state:{definitions:[{id:'bad',title:'Bad',ports:Array(1)}],query:''},onSelect:()=>{}},
    ].map(options=>{try{mountPalette(options);return false;}catch(error){return error instanceof TypeError;}});
    return {errors,unchanged:before===container.innerHTML,calls:host.calls.length};
  })()`), { errors:[true,true,true,true,true,true], unchanged:true, calls:0 });
});

// Independently authored direction cases; expected lists below are literal oracles.
async function directionFixture() {
  await cdp.evaluate(`window.directionDefinitions=deepFreeze([
    {id:'notes',title:'Needle 🗒️ <img src=x onerror="window.host.pwned=true">',ports:[]},
    {id:'receive',title:'Receive Ω',ports:[{id:'value',label:'Shared',direction:'in',type:'anything',mode:'out'}]},
    {id:'emit',title:'Emit 中',ports:[{id:'value',label:'Shared',direction:'out',cardinality:'many'}]},
    {id:'relay',title:'Relay 🧩',ports:[
      {id:'incoming',label:'Inbound',direction:'in'},
      {id:'outgoing',label:'Opposite needle',direction:'out'},
    ]},
  ]); window.directionBytes=JSON.stringify(directionDefinitions);
  view.setState({definitions:directionDefinitions,query:''});
  window.savedSearch=document.querySelector('#one input');
  window.savedDirection=document.querySelector('#one select');
  window.fixtureIds=Object.fromEntries(directionDefinitions.map(item=>[item.title,item.id]));`);
}

async function visibleDirectionIds() {
  return cdp.evaluate(`[...document.querySelectorAll('#one [role="option"]')]
    .filter(option=>option.getBoundingClientRect().height>0)
    .map(option=>fixtureIds[option.querySelector('span').textContent])`);
}

// Open the actual native popup with a pointer, then activate its option with
// native keys. No value assignment or synthetic change event drives this helper.
async function chooseDirection(value, selector = '#one select') {
  const before = await cdp.evaluate('[host.calls.length,host.otherCalls.length]');
  await click(selector);
  await key('Home');
  for (let i = 0; i < ['all', 'in', 'out'].indexOf(value); i++) await key('ArrowDown');
  await key('Enter');
  assert.equal(await cdp.evaluate(`document.querySelector(${JSON.stringify(selector)}).value`), value);
  assert.deepEqual(await cdp.evaluate('[host.calls.length,host.otherCalls.length]'), before,
    'Changing direction alone must never select a definition');
}

async function directionState() {
  return cdp.evaluate(`({
    query:savedSearch.value,selection:[savedSearch.selectionStart,savedSearch.selectionEnd,savedSearch.selectionDirection],
    sameInput:savedSearch===document.querySelector('#one input'),
    sameSelect:savedDirection===document.querySelector('#one select'),direction:savedDirection.value,
    focused:document.activeElement===savedDirection,
    active:document.getElementById(savedSearch.getAttribute('aria-activedescendant'))?.querySelector('span').textContent??null,
    hidden:document.querySelector('#one [role="listbox"]').hidden,
    expanded:savedSearch.getAttribute('aria-expanded'),calls:host.calls.length,
  })`);
}

test('direction narrowing and widening reveal the retained active result without scrolling the host', async () => {
  await cdp.evaluate(`window.longDefinitions=deepFreeze([
    ...Array.from({length:40},(_,i)=>({id:'output-'+i,title:'Output '+i,
      ports:[{id:'value',label:'Value',direction:'out'}]})),
    ...Array.from({length:40},(_,i)=>({id:'input-'+i,title:'Input '+i,
      ports:[{id:'value',label:'Value',direction:'in'}]})),
  ]); view.setState({definitions:longDefinitions,query:''});
    window.savedSearch=document.querySelector('#one input');
    window.savedDirection=document.querySelector('#one select');
    document.body.style.minHeight='2000px';`);
  await encloseInForm();
  await type('#one input', '');
  for (let i=0;i<41;i++) await key('ArrowDown');
  assert.equal(await activeTitle(), 'Input 0');
  await cdp.evaluate(`savedSearch.setSelectionRange(0,0);
    window.hostScroll=[window.scrollX,window.scrollY];`);
  for (const direction of ['in','all']) {
    await chooseDirection(direction);
    assert.deepEqual(await cdp.evaluate(`(() => {
      const list=document.querySelector('#one [role="listbox"]');
      const active=document.getElementById(savedSearch.getAttribute('aria-activedescendant'));
      const bounds=active.getBoundingClientRect(),top=list.getBoundingClientRect().top+list.clientTop;
      return {title:active.querySelector('span').textContent,selected:active.getAttribute('aria-selected'),
        visible:bounds.height>0&&bounds.top>=top&&bounds.bottom<=top+list.clientHeight,
        focus:document.activeElement===savedDirection,sameSelect:savedDirection===document.querySelector('#one select'),
        sameInput:savedSearch===document.querySelector('#one input'),
        caret:[savedSearch.selectionStart,savedSearch.selectionEnd],query:savedSearch.value,
        hostStill:[window.scrollX,window.scrollY].every((value,i)=>value===hostScroll[i]),submits:host.submits};
    })()`), {title:'Input 0',selected:'true',visible:true,focus:true,sameSelect:true,sameInput:true,
      caret:[0,0],query:'',hostStill:true,submits:0}, direction);
  }
  await click('#one input');
  await key('Enter');
  assert.deepEqual(await cdp.evaluate(`({ids:host.calls.map(item=>item.id),original:host.calls[0]===longDefinitions[40],
    submits:host.submits})`), {ids:['input-0'],original:true,submits:0});
});

test('direction changes keep the visible portion of an oversized retained option', async () => {
  await cdp.evaluate(`window.tallDefinition=deepFreeze({id:'channels',title:'Channels',ports:
    Array.from({length:60},(_,i)=>({id:'channel-'+i,
      label:'Text channel '+i+' with a detailed description of the accepted content',
      direction:i%2?'out':'in'}))});
    view.setState({definitions:[tallDefinition,{id:'notes',title:'Notes',ports:[]}],query:''})`);
  await click('#one input');
  await key('Home');
  const geometry = () => cdp.evaluate(`(() => {
    const input=document.querySelector('#one input'),list=document.querySelector('#one [role="listbox"]');
    const active=document.getElementById(input.getAttribute('aria-activedescendant'));
    const bounds=active.getBoundingClientRect(),top=list.getBoundingClientRect().top+list.clientTop;
    return {scroll:list.scrollTop,top:bounds.top-top,bottom:bounds.bottom-top-list.clientHeight,
      title:active.querySelector('span').textContent,selected:active.getAttribute('aria-selected'),page:window.scrollY};
  })()`);
  const point = await position('#one [role="listbox"]');
  const navigated = await geometry();
  await cdp.call('Input.dispatchMouseEvent', {type:'mouseMoved',...point});
  await cdp.call('Input.dispatchMouseEvent', {type:'mouseWheel',...point,deltaX:0,deltaY:100});
  await until(async () => (await geometry()).scroll>=navigated.scroll+100,
    'Pointer wheel did not scroll inside the oversized direction result');
  const before = await geometry();
  assert.ok(before.top<0&&before.bottom>0, `The option must span the actual list viewport: ${JSON.stringify(before)}`);
  assert.equal(before.title, 'Channels');
  assert.equal(before.selected, 'true');
  for (const direction of ['in','out','all']) {
    await chooseDirection(direction);
    assert.deepEqual(await geometry(), before, 'Changing direction must preserve the visible intra-option portion');
    assert.equal(await cdp.evaluate(`document.activeElement===document.querySelector('#one select')`), true);
  }
});

test('native direction select ANDs complete definitions with title or any-port-label text matches', async () => {
  await directionFixture();
  await encloseInForm();
  assert.deepEqual(await cdp.evaluate(`({tag:savedDirection.tagName,
    labels:[...savedDirection.labels].map(label=>label.firstChild.textContent.trim()),
    choices:[...savedDirection.options].map(option=>option.textContent),value:savedDirection.value})`),
  {tag:'SELECT',labels:['Port direction'],choices:['All directions','Has input','Has output'],value:'all'});
  for (const [query, lists] of [
    ['', [['notes','receive','emit','relay'],['receive','relay'],['emit','relay']]],
    [' sHaReD ', [['receive','emit'],['receive'],['emit']]],
    [' NeEdLe ', [['notes','relay'],['relay'],['relay']]],
    ['Receive Ω', [['receive'],['receive'],[]]],
    ['<img', [['notes'],[],[]]],
  ]) {
    await type('#one input', query);
    await cdp.evaluate(`savedSearch.setSelectionRange(0,Math.min(3,savedSearch.value.length),'backward')`);
    const selection = await cdp.evaluate('[savedSearch.selectionStart,savedSearch.selectionEnd,savedSearch.selectionDirection]');
    for (const [index, value] of ['all','in','out'].entries()) {
      await chooseDirection(value);
      assert.deepEqual(await visibleDirectionIds(), lists[index], `${query}, ${value}`);
      const state = await directionState();
      assert.equal(state.query, query);
      assert.deepEqual(state.selection.slice(0, 2), selection.slice(0, 2));
      // Chromium may change collapsed selection direction when focus leaves.
      if (selection[0] !== selection[1]) assert.equal(state.selection[2], selection[2]);
      assert.equal(state.sameInput && state.sameSelect && state.focused, true);
      assert.equal(await cdp.evaluate('host.submits'), 0);
    }
  }
  assert.deepEqual(await cdp.evaluate(`({unchanged:JSON.stringify(directionDefinitions)===directionBytes,
    images:document.querySelectorAll('#one img').length,pwned:Boolean(host.pwned),calls:host.calls.length})`),
  {unchanged:true,images:0,pwned:false,calls:0});
  await type('#one input', 'needle');
  await chooseDirection('in');
  await click('#one input');
  await key('Enter');
  assert.equal(await cdp.evaluate('host.calls[0]===directionDefinitions[3]'), true,
    'An input definition can match text on its output port');
  await type('#one input', 'shared');
  await chooseDirection('out');
  assert.deepEqual(await visibleDirectionIds(), ['emit']);
  await click('#one [role="option"] > span');
  assert.deepEqual(await cdp.evaluate(`({ids:host.calls.map(item=>item.id),original:host.calls[1]===directionDefinitions[2],submits:host.submits})`),
    {ids:['relay','emit'],original:true,submits:0});
});

test('keyboard direction changes retain included active IDs, clear excluded IDs and preserve dismissal', async () => {
  await directionFixture();
  await encloseInForm();
  await type('#one input', ' NeEdLe ');
  await key('End');
  await cdp.evaluate(`savedSearch.setSelectionRange(1,4,'backward')`);
  await key('Tab');
  assert.equal(await cdp.evaluate('document.activeElement===savedDirection'), true);
  // A focused closed native select accepts ordinary navigation directly.
  await key('ArrowDown');
  assert.deepEqual(await visibleDirectionIds(), ['relay']);
  assert.deepEqual(await directionState(), {query:' NeEdLe ',selection:[1,4,'backward'],sameInput:true,
    sameSelect:true,direction:'in',focused:true,active:'Relay 🧩',hidden:false,expanded:'true',calls:0});
  await key('ArrowDown');
  assert.deepEqual(await visibleDirectionIds(), ['relay']);
  assert.equal((await directionState()).active, 'Relay 🧩');
  await click('#one input');
  await key('Escape');
  await chooseDirection('all');
  assert.deepEqual(await visibleDirectionIds(), []);
  assert.equal((await directionState()).hidden, true);
  await cdp.evaluate(`view.setState({definitions:directionDefinitions,query:' NeEdLe '},{preserveNavigation:true})`);
  assert.equal((await directionState()).hidden, true);
  await click('#one input');
  await key('Enter');
  assert.equal(await cdp.evaluate('host.calls.length'), 0);
  await key('Home');
  assert.deepEqual(await visibleDirectionIds(), ['notes','relay']);
  assert.equal(await activeTitle(), 'Needle 🗒️ <img src=x onerror="window.host.pwned=true">');
  await chooseDirection('in');
  assert.equal((await directionState()).active, null, 'Excluding the active portless ID clears it');
  await chooseDirection('all');
  assert.equal((await directionState()).active, null, 'Reappearing IDs do not become active');
  await click('#one input');
  await key('Escape');
  await chooseDirection('out');
  await type('#one input', 'shared');
  assert.deepEqual(await visibleDirectionIds(), ['emit'], 'Deliberate typing reopens dismissed matches');
  assert.equal(await cdp.evaluate('host.submits'), 0);
  assert.equal(await cdp.evaluate('host.calls.length'), 0);
});

test('direction survives refresh modes with select focus and current replacement identity', async () => {
  await directionFixture();
  await chooseDirection('in');
  await type('#one input', '');
  await key('End');
  await cdp.evaluate(`savedSearch.setSelectionRange(0,0); window.revisedRelay=deepFreeze({
    id:'relay',title:'Revised relay',ports:[{id:'x',label:'Shared',direction:'in'}]});
    window.reordered=deepFreeze([revisedRelay,directionDefinitions[2],directionDefinitions[0],directionDefinitions[1]]);
    fixtureIds[revisedRelay.title]='relay';`);
  await key('Tab');
  await cdp.evaluate(`view.setState({definitions:reordered,query:''},{preserveNavigation:true})`);
  assert.deepEqual(await visibleDirectionIds(), ['relay','receive']);
  assert.equal((await directionState()).active, 'Revised relay');
  assert.equal((await directionState()).focused, true);
  assert.equal((await directionState()).sameSelect, true);
  assert.equal(await cdp.evaluate(`(() => {const list=document.querySelector('#one [role="listbox"]');
    const active=document.getElementById(savedSearch.getAttribute('aria-activedescendant'));
    const a=active.getBoundingClientRect(),b=list.getBoundingClientRect();
    return a.height>0&&a.top>=b.top&&a.bottom<=b.bottom&&window.scrollY===0;})()`), true);
  await click('#one input');
  await key('Enter');
  assert.equal(await cdp.evaluate('host.calls[0]===revisedRelay'), true);
  for (const options of ['', ',{preserveNavigation:false}', ',{preserveNavigation:true}']) {
    await click('#one input');
    await key('End');
    await key('Escape');
    await key('Tab');
    await cdp.evaluate(`view.setState({definitions:reordered,query:'Shared'}${options})`);
    const state = await directionState();
    assert.equal(state.direction, 'in');
    assert.equal(state.sameSelect && state.sameInput && state.focused, true);
    assert.equal(state.active, null);
    // Last iteration uses an unchanged query and preserves dismissal.
    assert.equal(state.hidden, options.includes('true'));
  }
  await cdp.evaluate(`view.setState({definitions:[directionDefinitions[2]],query:'Shared'},{preserveNavigation:true})`);
  assert.deepEqual(await visibleDirectionIds(), []);
  await cdp.evaluate(`view.setState({definitions:reordered,query:'Shared'})`);
  assert.deepEqual(await visibleDirectionIds(), ['relay','receive']);
  await click('#one [role="option"] > span');
  assert.equal(await cdp.evaluate('host.calls[1]===revisedRelay'), true);
});

test('direction empty/no-match recovery and rejected updates retain exact accepted navigation', async () => {
  await directionFixture();
  await chooseDirection('in');
  for (const [definitions, query, message] of [
    ['[]','','No node definitions are available.'],
    ['[directionDefinitions[2]]','','No nodes match your search.'],
    ['directionDefinitions','missing','No nodes match your search.'],
  ]) {
    await cdp.evaluate(`view.setState({definitions:${definitions},query:${JSON.stringify(query)}})`);
    assert.deepEqual(await visibleDirectionIds(), []);
    assert.equal(await cdp.evaluate(`document.querySelector('#one [role="status"]').textContent`), message);
    await click('#one input');
    await key('Enter');
    assert.equal(await cdp.evaluate('host.calls.length'), 0);
    await cdp.evaluate(`view.setState({definitions:directionDefinitions,query:''},{preserveNavigation:true})`);
    assert.deepEqual(await visibleDirectionIds(), ['receive','relay']);
  }
  await click('#one input');
  await key('End');
  await cdp.evaluate(`savedSearch.setSelectionRange(0,0); window.savedOption=document.querySelector('#one [aria-selected="true"]')`);
  await key('Tab');
  const before = await directionState();
  const html = await cdp.evaluate(`document.querySelector('#one').innerHTML`);
  for (const [state, options] of [
    ["{definitions:[directionDefinitions[0],,],query:'changed'}", '{}'],
    ["{definitions:[{id:'bad',title:'Bad',ports:[,]}],query:'changed'}", '{preserveNavigation:true}'],
    ["{definitions:[directionDefinitions[0],directionDefinitions[0]],query:'changed'}", '{}'],
    ["{definitions:directionDefinitions,query:''}", '{preserveNavigation:1}'],
    ["{definitions:directionDefinitions,query:''}", '{direction:"all"}'],
  ]) {
    assert.equal(await cdp.evaluate(`(() => {try {view.setState(${state},${options});}
      catch(error){return error instanceof TypeError;} return false;})()`), true);
    assert.deepEqual(await directionState(), before);
    assert.equal(await cdp.evaluate(`document.querySelector('#one').innerHTML`), html);
    assert.equal(await cdp.evaluate(`savedOption===document.querySelector('#one [aria-selected="true"]')`), true);
  }
  await click('#one input');
  await key('Enter');
  assert.equal(await cdp.evaluate('host.calls[0]===directionDefinitions[3]'), true);
});

test('direction filtering uses accepted snapshots despite later caller mutations', async () => {
  await directionFixture();
  await cdp.evaluate(`window.mutable=JSON.parse(directionBytes); view.setState({definitions:mutable,query:'needle'});
    mutable[0].ports.push({id:'added',label:'Added',direction:'in'});
    mutable[3].title='Changed externally'; mutable[3].ports[0].direction='out';
    mutable[3].ports[1].label='Removed externally'; mutable.reverse();`);
  await chooseDirection('in');
  assert.deepEqual(await visibleDirectionIds(), ['relay']);
  await chooseDirection('out');
  assert.deepEqual(await visibleDirectionIds(), ['relay']);
  await chooseDirection('all');
  assert.deepEqual(await visibleDirectionIds(), ['notes','relay']);
  await click('#one input');
  await key('End');
  await key('Enter');
  assert.equal(await cdp.evaluate('host.calls[0]===mutable[0]'), true);
  await cdp.evaluate(`view.setState({definitions:mutable,query:'needle'},{preserveNavigation:true})`);
  await chooseDirection('in');
  await type('#one input', 'needle');
  assert.deepEqual(await visibleDirectionIds(), ['notes'], 'Only a new acceptance adopts caller edits');
});

test('two mounts own independent direction and destroyed reinserted controls stay inert', async () => {
  await directionFixture();
  await chooseDirection('in');
  await chooseDirection('out', '#two select');
  assert.deepEqual(await visibleDirectionIds(), ['receive','relay']);
  assert.equal(await cdp.evaluate(`document.querySelectorAll('#two [role="option"]').length`), 1);
  await chooseDirection('in', '#two select');
  assert.equal(await cdp.evaluate(`document.querySelector('#two [role="status"]').hidden`), false);
  assert.deepEqual(await visibleDirectionIds(), ['receive','relay']);
  await cdp.evaluate(`window.retainedRoot=document.querySelector('#one .plaina-node-palette');
    view.destroy(); document.querySelector('#one').append(retainedRoot);`);
  const html = await cdp.evaluate(`document.querySelector('#one [role="listbox"]').innerHTML`);
  await chooseDirection('out');
  await type('#one input', 'missing');
  await key('ArrowDown');
  await key('Enter');
  await click('#one [role="option"] > span');
  assert.equal(await cdp.evaluate(`document.querySelector('#one [role="listbox"]').innerHTML`), html);
  assert.equal(await cdp.evaluate('host.calls.length'), 0);
  await chooseDirection('out', '#two select');
  await click('#two [role="option"] > span');
  assert.equal(await cdp.evaluate('host.otherCalls[0]===otherDefinitions[0]'), true);
});
