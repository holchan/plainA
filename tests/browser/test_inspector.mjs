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
      if (value.method === 'Runtime.exceptionThrown') browserErrors.push(value.params.exceptionDetails.text);
      if (value.method === 'Network.requestWillBeSent') networkRequests.push(value.params.request.url);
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
  profile = await mkdtemp(join(process.platform === 'win32' ? 'C:/tmp' : tmpdir(), 'plaina-inspector-browser-'));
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

async function click(selector) {
  const point = await cdp.evaluate(`(() => {
    const element = document.querySelector(${JSON.stringify(selector)});
    element.scrollIntoView({block: 'center'});
    const box = element.getBoundingClientRect();
    return {x: box.x + box.width / 2, y: box.y + box.height / 2};
  })()`);
  await cdp.call('Input.dispatchMouseEvent', {type: 'mousePressed', ...point, button: 'left', clickCount: 1});
  await cdp.call('Input.dispatchMouseEvent', {type: 'mouseReleased', ...point, button: 'left', clickCount: 1});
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
