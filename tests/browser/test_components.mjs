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
const moduleURL = installedAssets ? '/components.js' : '/src/plaina/web/components.js';
const styleURL = installedAssets ? '/components.css' : '/src/plaina/web/components.css';
const delay = ms => new Promise(resolve => setTimeout(resolve, ms));
let server, browser, profile, cdp, origin;
let browserExited;
const browserErrors = [];
const browserRequests = [];

class CDP {
  constructor(socket) {
    this.socket = socket;
    this.sequence = 0;
    this.pending = new Map();
    socket.addEventListener('message', event => {
      const value = JSON.parse(event.data);
      if (value.method === 'Runtime.exceptionThrown') browserErrors.push(value.params.exceptionDetails.text);
      if (value.method === 'Network.requestWillBeSent') browserRequests.push(value.params.request.url);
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

before(async () => {
  const source = await readFile(join(assets, 'components.js'));
  const css = await readFile(join(assets, 'components.css'));
  const compatibility = installedAssets ? null : {
    js: await readFile(new URL('web/components.js', root)),
    css: await readFile(new URL('web/components.css', root)),
  };
  server = createServer((request, response) => {
    if (request.url === moduleURL) {
      response.writeHead(200, { 'Content-Type': 'text/javascript' });
      response.end(source);
    } else if (request.url === styleURL) {
      response.writeHead(200, { 'Content-Type': 'text/css' });
      response.end(css);
    } else if (compatibility && request.url === '/web/components.js') {
      response.writeHead(200, { 'Content-Type': 'text/javascript' });
      response.end(compatibility.js);
    } else if (compatibility && request.url === '/web/components.css') {
      response.writeHead(200, { 'Content-Type': 'text/css' });
      response.end(compatibility.css);
    } else if (request.url === '/') {
      response.writeHead(200, { 'Content-Type': 'text/html' });
      response.end(`<!doctype html><meta charset="utf-8"><link rel="stylesheet" href="${installedAssets ? './components.css' : styleURL}"><title>Text/Output fixture recipient</title><main></main>`);
    } else {
      response.writeHead(404).end();
    }
  });
  server.listen(0, '127.0.0.1');
  await once(server, 'listening');
  origin = `http://127.0.0.1:${server.address().port}`;
  profile = await mkdtemp(join(tmpdir(), 'plaina-view-browser-'));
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
    const { createTextView, createOutputView } = await import(${JSON.stringify(installedAssets ? './components.js' : moduleURL)});
    window.host = {
      draft: {text: 'Summarize the release notes.', revision: 'r1'},
      revision: 1, calls: [], clears: [], receipts: [], edits: [], reads: 0,
      editFails: false, clearFails: false, readFails: false,
      edit(text) { this.draft = {text, revision: 'r' + ++this.revision}; },
    };
    window.actions = [
      {id: 'send', label: 'Send now', supported: true},
      {id: 'queue', label: 'Queue', supported: true},
      {id: 'steer', label: 'Steer', supported: false, reason: 'Recipient does not support steering.'},
    ];
    window.makeView = (settings = {}) => createTextView({
      readDraft: () => {
        host.reads++;
        if (host.readFails) throw Error('Private read diagnostic <b>not for display</b>');
        return host.readOverride || host.draft;
      },
      editDraft: text => {
        host.edits.push(text);
        if (host.editFails) throw Error('Private edit diagnostic <b>not for display</b>');
        host.edit(text);
        host.afterEdit?.();
      },
      clearDraft: revision => {
        host.clears.push(revision);
        if (host.clearFails) throw Error('Clear failed');
        if (host.draft.revision !== revision) return false;
        host.edit(''); return true;
      },
      submit: attempt => {
        host.calls.push(attempt);
        if (host.throwSubmit) throw Error('Transport disconnected');
        return new Promise((resolve, reject) => host.receipts.push({resolve, reject}));
      }, actions, ...settings,
    });
    window.view = makeView();
    window.makeOutput = settings => createOutputView(settings);
    window.output = createOutputView({maxLength: 100});
    document.querySelector('main').append(view.element, output.element);
    window.outputPre = output.element.querySelector('pre');
    window.outputText = outputPre.firstChild;
    window.findNode = output.element.querySelector('input');
    window.findStatus = output.element.querySelector('[aria-label="Find matches"]');
    window.editorNode = view.element.querySelector('textarea');
    window.previewNode = view.element.querySelector('pre');
    window.playNode = view.element.querySelector('button');
    window.optionNode = view.element.querySelector('[aria-label="Play options"]');
    window.retryNode = [...view.element.querySelectorAll('button')].find(button => button.textContent === 'Retry draft edit');
    window.inputEvents = 0;
    editorNode.addEventListener('input', () => inputEvents++);
  })()`);
});

async function position(selector) {
  return cdp.evaluate(`(() => {
    const box = document.querySelector(${JSON.stringify(selector)}).getBoundingClientRect();
    return {x: box.x + box.width / 2, y: box.y + box.height / 2};
  })()`);
}

async function click(selector) {
  const point = await position(selector);
  await cdp.call('Input.dispatchMouseEvent', { type: 'mousePressed', ...point, button: 'left', clickCount: 1 });
  await cdp.call('Input.dispatchMouseEvent', { type: 'mouseReleased', ...point, button: 'left', clickCount: 1 });
}

async function clickOutputButton(label) {
  const point = await cdp.evaluate(`(() => {
    const control = [...output.element.querySelectorAll('button')].find(item => item.textContent === ${JSON.stringify(label)});
    const box = control.getBoundingClientRect();
    return {x:box.x + box.width / 2, y:box.y + box.height / 2};
  })()`);
  await cdp.call('Input.dispatchMouseEvent', {type:'mousePressed', ...point, button:'left', clickCount:1});
  await cdp.call('Input.dispatchMouseEvent', {type:'mouseReleased', ...point, button:'left', clickCount:1});
}

async function findOutput(query) {
  await click('.plaina-output-view input');
  await key('a', process.platform === 'darwin' ? 4 : 2);
  if (query) await cdp.call('Input.insertText', {text:query});
  else await key('Backspace');
}

async function assertOutputRange(start, end, literal) {
  assert.deepEqual(await cdp.evaluate(`(() => {
    const selection = document.getSelection();
    const range = selection.getRangeAt(0);
    return [selection.rangeCount, range.startContainer === outputText, range.endContainer === outputText,
      range.startOffset, range.endOffset, selection.toString(),
      outputPre === output.element.querySelector('pre'), outputText === outputPre.firstChild];
  })()`), [1, true, true, start, end, literal, true, true]);
}

async function assertNoOutputSelection() {
  assert.equal(await cdp.evaluate(`(() => {
    const selection = document.getSelection();
    return selection.rangeCount > 0 && !selection.isCollapsed
      && (selection.anchorNode === outputText || selection.focusNode === outputText);
  })()`), false);
}

async function assertNoProducerOperations() {
  assert.deepEqual(await cdp.evaluate('[host.edits.length, host.clears.length, host.calls.length]'), [0, 0, 0]);
}

async function key(key, modifiers = 0) {
  const codes = { Enter: 13, Tab: 9, Escape: 27, Backspace: 8, ArrowDown: 40, ArrowUp: 38, Home: 36, End: 35, a: 65, z: 90 };
  await cdp.call('Input.dispatchKeyEvent', { type: 'keyDown', key, code: key.length === 1 ? `Key${key.toUpperCase()}` : key,
    windowsVirtualKeyCode: codes[key], modifiers, ...(key === 'Enter' ? {text: '\r'} : {}) });
  await cdp.call('Input.dispatchKeyEvent', { type: 'keyUp', key, modifiers });
}

async function replaceDraft(text) {
  await click('textarea');
  await key('a', process.platform === 'darwin' ? 4 : 2);
  if (text === '') await key('Backspace');
  else await cdp.call('Input.insertText', { text });
}

async function settle(index, result) {
  await cdp.evaluate(`host.receipts[${index}].resolve(${JSON.stringify(result)})`);
  await until(() => cdp.evaluate(`!view.element.querySelector('[role="status"]').textContent.includes('Awaiting')`), 'Submission did not settle.');
}

// Observe cancellation at the host boundary, before the component sees each key.
// Wrapping this event's methods also detects redundant cancellation of consumed keys.
async function observeOptionKeys() {
  await cdp.evaluate(`
    window.sendChoice = view.element.querySelector('[data-action="send"]');
    window.queueChoice = view.element.querySelector('[data-action="queue"]');
    window.keyReports = [];
    window.cancelOptionKey = false;
    document.addEventListener('keydown', event => {
      if (cancelOptionKey) event.preventDefault();
      const report = {key:event.key, trusted:event.isTrusted, shift:event.shiftKey,
        control:event.ctrlKey, meta:event.metaKey, alt:event.altKey,
        composing:event.isComposing, code:event.keyCode, altGraph:event.getModifierState('AltGraph'),
        prevented:0, stopped:0, bubbled:false};
      keyReports.push(report);
      const prevent = event.preventDefault.bind(event);
      const stop = event.stopPropagation.bind(event);
      event.preventDefault = () => { report.prevented++; prevent(); };
      event.stopPropagation = () => { report.stopped++; stop(); };
    }, true);
    document.addEventListener('keydown', event => {
      const report = keyReports.at(-1);
      report.bubbled = true;
      report.defaultPrevented = event.defaultPrevented;
    });
    window.optionState = () => ({
      expanded:optionNode.getAttribute('aria-expanded'),
      hidden:view.element.querySelector('.plaina-view-options').hidden,
      pressed:[...view.element.querySelectorAll('.plaina-view-options button')].map(item => item.getAttribute('aria-pressed')),
      selected:playNode.textContent, draft:host.draft, text:editorNode.value,
      edits:host.edits.length, submits:host.calls.length, clears:host.clears.length,
    });
  `);
}

const optionCommands = [
  {target:'playNode', key:'ArrowDown', open:false, next:'sendChoice', expanded:'true'},
  {target:'optionNode', key:'ArrowDown', open:false, next:'sendChoice', expanded:'true'},
  {target:'sendChoice', key:'ArrowDown', open:true, next:'queueChoice', expanded:'true'},
  {target:'queueChoice', key:'ArrowUp', open:true, next:'sendChoice', expanded:'true'},
  {target:'queueChoice', key:'Home', open:true, next:'sendChoice', expanded:'true'},
  {target:'sendChoice', key:'End', open:true, next:'queueChoice', expanded:'true'},
  {target:'queueChoice', key:'Escape', open:true, next:'optionNode', expanded:'false'},
  {target:'editorNode', key:'Escape', open:true, next:'optionNode', expanded:'false'},
];

async function prepareOptionCommand(command) {
  await cdp.evaluate(`
    if (optionNode.getAttribute('aria-expanded') === 'true') optionNode.click();
    if (${command.open}) optionNode.click();
    ${command.target}.focus();
    window.beforeKeyFocus = document.activeElement;
    keyReports.length = 0;
  `);
  assert.equal(await cdp.evaluate(`document.activeElement === ${command.target}`), true);
  const state = await cdp.evaluate('optionState()');
  assert.deepEqual([state.pressed, state.selected, state.edits, state.submits, state.clears],
    [['true', 'false', 'false'], 'Play: Send now', 0, 0, 0]);
  return state;
}

async function assertRefusedOptionKey(before, {cancelled = false, trusted = true} = {}) {
  assert.equal(await cdp.evaluate('document.activeElement === beforeKeyFocus'), true, 'Refused key retains exact focused element.');
  assert.deepEqual(await cdp.evaluate('optionState()'), before);
  const reports = await cdp.evaluate('keyReports');
  assert.equal(reports.length, 1);
  assert.deepEqual([reports[0].trusted, reports[0].prevented, reports[0].stopped,
    reports[0].bubbled, reports[0].defaultPrevented], [trusted, 0, 0, true, cancelled]);
  return reports[0];
}

async function assertOrdinaryOptionCommand(command) {
  await cdp.evaluate('keyReports.length = 0');
  await key(command.key);
  assert.equal(await cdp.evaluate(`document.activeElement === ${command.next}`), true,
    `${command.key} on ${command.target} focuses ${command.next}.`);
  assert.equal(await cdp.evaluate("optionNode.getAttribute('aria-expanded')"), command.expanded);
  assert.deepEqual(await cdp.evaluate('[host.edits.length, host.calls.length, host.clears.length]'), [0, 0, 0]);
}

for (const command of optionCommands) {
  test(`host-consumed ${command.key} on ${command.target} retains options and the next ordinary command recovers`, async () => {
    await observeOptionKeys();
    const before = await prepareOptionCommand(command);
    await cdp.evaluate('cancelOptionKey = true');
    await key(command.key);
    await assertRefusedOptionKey(before, {cancelled:true});
    await cdp.evaluate('cancelOptionKey = false');
    await assertOrdinaryOptionCommand(command);
  });
}

for (const [modifier, mask] of [['shift', 8], ['control', 2], ['meta', 4], ['alt', 1]]) {
  test(`real ${modifier} modified options keys add no component cancellation or movement`, async () => {
    await observeOptionKeys();
    for (const command of optionCommands) {
      const before = await prepareOptionCommand(command);
      await key(command.key, mask);
      const report = await assertRefusedOptionKey(before);
      assert.equal(report[modifier], true, 'Chromium delivered the requested modifier.');
      await assertOrdinaryOptionCommand(command);
    }
  });
}

for (const [signal, init] of [
  ['isComposing', {isComposing:true}],
  ['legacy keyCode 229', {keyCode:229}],
  ['AltGraph', {modifierAltGraph:true}],
]) {
  test(`injected ${signal} refuses custom options keys without claiming OS IME conformance`, async () => {
    await observeOptionKeys();
    for (const command of optionCommands) {
      const before = await prepareOptionCommand(command);
      await cdp.evaluate(`${command.target}.dispatchEvent(new KeyboardEvent('keydown', {
        key:${JSON.stringify(command.key)}, bubbles:true, cancelable:true, ...${JSON.stringify(init)},
      }))`);
      const report = await assertRefusedOptionKey(before, {trusted:false});
      if (signal === 'isComposing') assert.equal(report.composing, true);
      if (signal === 'legacy keyCode 229') assert.equal(report.code, 229);
      if (signal === 'AltGraph') assert.equal(report.altGraph, true);
      await assertOrdinaryOptionCommand(command);
    }
  });
}

test('injected editor composition lifecycle owns real intervening keys until compositionend', async () => {
  await observeOptionKeys();
  await click('button[aria-label="Play options"]');
  await cdp.evaluate(`editorNode.focus(); editorNode.dispatchEvent(new CompositionEvent('compositionstart', {bubbles:true}));
    window.beforeKeyFocus = editorNode;`);
  const before = await cdp.evaluate('optionState()');
  await key('Escape');
  const report = await assertRefusedOptionKey(before);
  assert.equal(report.composing, false, 'The lifecycle guard must work without a per-key composing flag.');
  assert.notEqual(report.code, 229);
  assert.deepEqual(await cdp.evaluate('[playNode.disabled, view.refresh()]'), [true, false]);
  // Moving to another control in this view must not end the lifecycle.
  await cdp.evaluate('optionNode.focus(); window.beforeKeyFocus = optionNode; keyReports.length = 0');
  await key('ArrowDown');
  await assertRefusedOptionKey(before);
  assert.deepEqual(await cdp.evaluate('[playNode.disabled, view.refresh()]'), [true, false]);
  await cdp.evaluate(`editorNode.dispatchEvent(new CompositionEvent('compositionend', {bubbles:true}));`);
  assert.deepEqual(await cdp.evaluate('[playNode.disabled, view.refresh()]'), [false, true]);
  await assertOrdinaryOptionCommand(optionCommands[1]);
  await key('End');
  await key('Enter');
  assert.deepEqual(await cdp.evaluate('[host.calls.length, playNode.textContent, document.activeElement === playNode]'), [0, 'Play: Queue', true]);
  await key('Enter');
  assert.deepEqual(await cdp.evaluate('host.calls'), [{draft:{text:'Summarize the release notes.', revision:'r1'}, action:'queue'}]);
  await settle(0, {status:'rejected'});
});

async function addOutsideControl({containFocus = false} = {}) {
  await cdp.evaluate(`
    window.outsideNode = document.createElement('button');
    outsideNode.type = 'button'; outsideNode.id = 'outside'; outsideNode.textContent = 'Outside Text';
    document.querySelector('main').append(outsideNode);
    window.outsideFocus = {contained:${containFocus}, received:0, bubbled:0, departures:0};
    view.element.addEventListener('focusout', event => {
      if (event.relatedTarget === outsideNode) outsideFocus.departures++;
    });
    outsideNode.addEventListener('focusin', event => {
      outsideFocus.received++;
      if (outsideFocus.contained) event.stopPropagation();
    });
    document.addEventListener('focusin', event => {
      if (event.target === outsideNode) outsideFocus.bubbled++;
    });
  `);
}

async function leaveAndReturnToEditor() {
  await click('#outside');
  assert.equal(await cdp.evaluate('document.activeElement === outsideNode'), true);
  assert.deepEqual(await cdp.evaluate('[outsideFocus.received, outsideFocus.bubbled]'),
    [1, await cdp.evaluate('outsideFocus.contained ? 0 : 1')]);
  await click('.plaina-text-view textarea');
  assert.equal(await cdp.evaluate('document.activeElement === editorNode'), true);
}

for (const containFocus of [false, true]) {
  const focusBoundary = containFocus ? ' with host-contained focusin' : '';

  test(`missed compositionend recovers on departure without remounting or changing canonical draft bytes${focusBoundary}`, async () => {
    const text = 'Review café 📝\r\n第二行\rLast line\n';
    await cdp.evaluate(`
      host.edit(${JSON.stringify(text)}); view.refresh();
      actions.forEach(Object.freeze); Object.freeze(actions); view.setActions(actions);
      window.other = makeView(); document.querySelector('main').append(other.element);
      window.otherEditor = other.element.querySelector('textarea');
      window.otherPlay = other.element.querySelector('button');
      editorNode.focus(); editorNode.dispatchEvent(new CompositionEvent('compositionstart', {bubbles:true}));
    `);
    await addOutsideControl({containFocus});
    const requestsBefore = browserRequests.length;
    assert.deepEqual(await cdp.evaluate('[view.refresh(), other.refresh(), playNode.disabled, otherPlay.disabled]'), [false, true, true, false]);
    await key('Tab'); // Preview is still inside the same view.
    assert.equal(await cdp.evaluate("document.activeElement === view.element.querySelector('summary')"), true);
    assert.deepEqual(await cdp.evaluate('[view.refresh(), playNode.disabled]'), [false, true]);
    await leaveAndReturnToEditor();
    assert.equal(await cdp.evaluate('outsideFocus.departures'), 1, 'Text focusout confirms the actual outside destination.');
    assert.deepEqual(await cdp.evaluate(`[
      view.refresh(), other.refresh(), playNode.disabled, otherPlay.disabled,
      editorNode === view.element.querySelector('textarea'), host.draft, editorNode.value,
      host.edits, host.calls, host.clears,
    ]`), [true, true, false, false, true, {text, revision:'r2'}, text.replace(/\r\n?/g, '\n'), [], [], []]);
    await cdp.evaluate('optionNode.focus()');
    await key('ArrowDown');
    assert.equal(await cdp.evaluate("document.activeElement.dataset.action"), 'send');
    await key('End');
    assert.equal(await cdp.evaluate("document.activeElement.dataset.action"), 'queue');
    await key('Enter');
    assert.deepEqual(await cdp.evaluate(`[playNode.textContent, document.activeElement === playNode,
      [...view.element.querySelectorAll('.plaina-view-options button')].map(item => item.getAttribute('aria-pressed'))]`),
      ['Play: Queue', true, ['false', 'true', 'false']]);
    // Let the existing hold interval elapse: navigation/recovery must schedule no send.
    await delay(500);
    assert.deepEqual(await cdp.evaluate('[host.edits, host.calls, host.clears]'), [[], [], []]);
    assert.equal(browserRequests.length, requestsBefore, 'Navigation and recovery issue no browser network requests.');
    assert.deepEqual(await cdp.evaluate('actions'), [
      {id:'send', label:'Send now', supported:true}, {id:'queue', label:'Queue', supported:true},
      {id:'steer', label:'Steer', supported:false, reason:'Recipient does not support steering.'},
    ]);
    await key('Enter');
    assert.deepEqual(await cdp.evaluate('host.calls'), [{draft:{text, revision:'r2'}, action:'queue'}]);
    await settle(0, {status:'accepted'});
    assert.deepEqual(await cdp.evaluate('[host.clears, host.draft]'), [['r2'], {text:'', revision:'r3'}]);
  });

  test(`missed compositionend enables explicit Retry while retaining each failed Unicode multiline buffer${focusBoundary}`, async () => {
    const text = 'Retain café 📝\n第二行\n';
    const otherText = 'Other failed buffer 📝\n';
    await cdp.evaluate(`window.other = makeView(); other.element.id = 'other'; document.querySelector('main').append(other.element);
      window.otherEditor = other.element.querySelector('textarea'); host.editFails = true;`);
    await replaceDraft(text);
    await click('#other textarea');
    await key('a', process.platform === 'darwin' ? 4 : 2);
    await cdp.call('Input.insertText', {text:otherText});
    await click('.plaina-text-view textarea');
    await addOutsideControl({containFocus});
    const editsBefore = await cdp.evaluate('host.edits');
    assert.ok(editsBefore.includes(text) && editsBefore.includes(otherText));
    await cdp.evaluate(`editorNode.dispatchEvent(new CompositionEvent('compositionstart', {bubbles:true}));`);
    assert.deepEqual(await cdp.evaluate('[retryNode.disabled, playNode.disabled, view.refresh()]'), [true, true, false]);
    // A disabled Retry can blur to body. A later real outside focus still recovers.
    await click('.plaina-text-view .plaina-view-toolbar button:nth-child(3)');
    assert.deepEqual(await cdp.evaluate('[retryNode.disabled, host.edits]'), [true, editsBefore]);
    assert.equal(await cdp.evaluate('document.activeElement === document.body'), true,
      'A disabled Retry blurs to body without confirming an outside focus destination.');
    await leaveAndReturnToEditor();
    assert.equal(await cdp.evaluate('outsideFocus.departures'), 0, 'Outside focus after a null-target blur needs independent observation.');
    assert.deepEqual(await cdp.evaluate(`[retryNode.hidden, retryNode.disabled, playNode.disabled,
      view.refresh(), other.refresh(), editorNode.value, otherEditor.value, host.edits, host.draft, host.calls, host.clears]`),
      [false, false, true, false, false, text, otherText, editsBefore,
        {text:'Summarize the release notes.', revision:'r1'}, [], []]);
    await cdp.evaluate('host.editFails = false');
    await click('.plaina-text-view .plaina-view-toolbar button:nth-child(3)');
    assert.deepEqual(await cdp.evaluate('[host.draft, editorNode.value, otherEditor.value, host.edits, host.calls, host.clears, playNode.disabled]'),
      [{text, revision:'r2'}, text, otherText, [...editsBefore, text], [], [], false]);
    await click('.plaina-text-view .plaina-view-toolbar button');
    assert.deepEqual(await cdp.evaluate('host.calls'), [{draft:{text, revision:'r2'}, action:'send'}]);
    await settle(0, {status:'rejected'});
  });

  for (const outcome of ['pending', 'unknown']) {
    test(`composition departure preserves the ${outcome} submission fence and revision-checked clearing${focusBoundary}`, async () => {
      await click('.plaina-view-toolbar button');
      const text = 'Newer unsent café 📝\n第二行\n';
      await replaceDraft(text);
      if (outcome === 'unknown') await settle(0, {status:'unknown'});
      await addOutsideControl({containFocus});
      const editsBefore = await cdp.evaluate('host.edits');
      const draft = {text, revision:`r${1 + editsBefore.length}`};
      await cdp.evaluate(`editorNode.dispatchEvent(new CompositionEvent('compositionstart', {bubbles:true}));`);
      assert.equal(await cdp.evaluate('view.refresh()'), false);
      await leaveAndReturnToEditor();
      assert.deepEqual(await cdp.evaluate('[view.refresh(), playNode.disabled, host.edits, host.calls.length, host.clears, host.draft, editorNode.value]'),
        [true, true, editsBefore, 1, [], draft, text]);
      await click('.plaina-view-toolbar button');
      assert.deepEqual(await cdp.evaluate('[host.edits, host.calls.length, host.clears]'), [editsBefore, 1, []]);
      if (outcome === 'pending') await settle(0, {status:'accepted'});
      else {
        assert.equal(await cdp.evaluate(`view.resolveSubmission({...host.calls[0]}, {status:'accepted'})`), false);
        assert.equal(await cdp.evaluate('playNode.disabled'), true);
        assert.equal(await cdp.evaluate(`view.resolveSubmission(host.calls[0], {status:'accepted'})`), true);
      }
      assert.deepEqual(await cdp.evaluate('[host.calls.length, host.clears, host.draft, editorNode.value, playNode.disabled]'),
        [1, ['r1'], draft, text, false]);
      await click('.plaina-view-toolbar button');
      assert.deepEqual(await cdp.evaluate('host.calls'), [
        {draft:{text:'Summarize the release notes.', revision:'r1'}, action:'send'},
        {draft, action:'send'},
      ]);
      await settle(1, {status:'rejected'});
    });
  }
}

test('destroyed Text key and composition listeners stay inactive after retained DOM is reattached', async () => {
  await observeOptionKeys();
  await click('button[aria-label="Play options"]');
  await cdp.evaluate(`
    window.retainedRoot = view.element;
    view.destroy(); document.querySelector('main').prepend(retainedRoot);
    editorNode.focus(); editorNode.dispatchEvent(new CompositionEvent('compositionstart', {bubbles:true}));
    window.beforeKeyFocus = editorNode;
  `);
  const before = await cdp.evaluate('optionState()');
  await key('Escape');
  await assertRefusedOptionKey(before);
  await cdp.evaluate('optionNode.focus(); window.beforeKeyFocus = optionNode; keyReports.length = 0');
  await key('ArrowDown');
  await assertRefusedOptionKey(before);
  await click('.plaina-view-options button');
  await click('.plaina-view-toolbar button');
  await addOutsideControl();
  await leaveAndReturnToEditor();
  assert.deepEqual(await cdp.evaluate('[host.edits, host.calls, host.clears, playNode.disabled, view.refresh()]'), [[], [], [], false, false]);
});

test('asset entrypoints load scoped CSS and the same named factories without source fallback', async () => {
  assert.equal(await cdp.evaluate(`getComputedStyle(view.element).display`), 'grid');
  assert.equal(await cdp.evaluate(`getComputedStyle(document.querySelector('main')).display`), 'block');
  if (installedAssets) {
    for (const path of ['/web/components.js', '/web/components.css',
      '/src/plaina/web/components.js', '/src/plaina/web/components.css']) {
      assert.equal((await fetch(origin + path)).status, 404, 'Checkout paths are unavailable.');
    }
  } else {
    assert.deepEqual(await cdp.evaluate(`(async () => {
      const canonical = await import(${JSON.stringify(moduleURL)});
      const compatible = await import('/web/components.js');
      return ['createTextView', 'createOutputView'].map(name => canonical[name] === compatible[name]);
    })()`), [true, true]);
    await cdp.evaluate(`document.querySelector('link').href = '/web/components.css'`);
    await until(() => cdp.evaluate(`document.styleSheets[0]?.cssRules[0]?.styleSheet?.cssRules.length > 0`),
      'Compatibility stylesheet did not load its canonical import.');
    assert.equal(await cdp.evaluate('getComputedStyle(view.element).display'), 'grid');
  }
});

test('editing and holding Play send nothing before one explicit Play captures the fixture draft', async () => {
  await replaceDraft('Review the revised release notes.\nKeep the exact final newline.\n');
  const captured = await cdp.evaluate('host.draft');
  const point = await position('.plaina-view-toolbar button');
  await cdp.call('Input.dispatchMouseEvent', {type:'mousePressed', ...point, button:'left', clickCount:1});
  await until(() => cdp.evaluate(`optionNode.getAttribute('aria-expanded') === 'true'`), 'Held Play options did not open.');
  await cdp.call('Input.dispatchMouseEvent', {type:'mouseReleased', ...point, button:'left', clickCount:1});
  assert.equal(await cdp.evaluate('host.calls.length'), 0);
  await key('Escape');
  await click('.plaina-view-toolbar button');
  assert.deepEqual(await cdp.evaluate('host.calls'), [{draft:captured, action:'send'}]);
  await settle(0, {status:'accepted'});
});

test('mount, edit, preview, capability changes and reopen never submit; native selection and undo survive refresh', async () => {
  await replaceDraft('Review café notes 📝\nSecond line');
  await click('summary');
  assert.deepEqual(await cdp.evaluate(`({ calls: host.calls.length, text: host.draft.text, preview: previewNode.textContent })`), {
    calls: 0, text: 'Review café notes 📝\nSecond line', preview: 'Review café notes 📝\nSecond line',
  });
  await click('textarea');
  await cdp.evaluate(`editorNode.setSelectionRange(7, 11); view.refresh(); view.setActions(actions); output.setOutput({plain:'Available', raw:'{"available":true}'});`);
  assert.deepEqual(await cdp.evaluate(`[
    document.activeElement === editorNode, editorNode.selectionStart, editorNode.selectionEnd,
    editorNode === view.element.querySelector('textarea'), previewNode === view.element.querySelector('pre'), host.calls.length,
  ]`), [true, 7, 11, true, true, 0]);
  await key('z', process.platform === 'darwin' ? 4 : 2);
  assert.equal(await cdp.evaluate('host.draft.text'), 'Summarize the release notes.');
  await cdp.evaluate(`view.destroy(); view = makeView(); document.querySelector('main').append(view.element); view.refresh();`);
  assert.deepEqual(await cdp.evaluate(`[host.calls.length, view.element.querySelector('textarea').value]`), [0, 'Summarize the release notes.']);
});

test('triangle and held Play open options without sending; unsupported actions are explicit; keyboard chooses an action', async () => {
  await click('button[aria-label="Play options"]');
  assert.deepEqual(await cdp.evaluate(`[
    host.calls.length, document.activeElement.textContent,
    [...view.element.querySelectorAll('.plaina-view-options button')].at(-1).disabled,
    view.element.querySelector('.plaina-view-options').textContent.includes('Recipient does not support steering.'),
  ]`), [0, 'Send now', true, true]);
  await key('Escape');
  assert.equal(await cdp.evaluate('document.activeElement === optionNode'), true);
  const point = await position('.plaina-view-toolbar button');
  await cdp.call('Input.dispatchMouseEvent', { type: 'mousePressed', ...point, button: 'left', clickCount: 1 });
  await until(() => cdp.evaluate(`optionNode.getAttribute('aria-expanded') === 'true'`), 'Holding Play did not open options.');
  await cdp.call('Input.dispatchMouseEvent', { type: 'mouseReleased', ...point, button: 'left', clickCount: 1 });
  assert.equal(await cdp.evaluate('host.calls.length'), 0);
  await key('ArrowDown');
  assert.equal(await cdp.evaluate('document.activeElement.textContent'), 'Queue');
  await key('Enter');
  assert.equal(await cdp.evaluate('host.calls.length'), 0, 'Choosing an action does not send.');
  assert.equal(await cdp.evaluate('playNode.textContent'), 'Play: Queue');
  assert.equal(await cdp.evaluate('document.activeElement === playNode'), true);
  await key('Enter');
  assert.deepEqual(await cdp.evaluate(`host.calls.map(call => ({text: call.draft.text, revision: call.draft.revision, action: call.action}))`), [
    {text: 'Summarize the release notes.', revision: 'r1', action: 'queue'},
  ]);
  await settle(0, {status: 'rejected'});
  assert.equal(await cdp.evaluate('editorNode.value'), 'Summarize the release notes.');
  assert.equal(await cdp.evaluate('document.activeElement === editorNode'), true, 'Submission keeps keyboard users at the draft.');
});

test('Enter edits multiline text; ordinary Tab, Play keyboard activation and options navigation remain available', async () => {
  await click('textarea');
  await cdp.evaluate('editorNode.setSelectionRange(editorNode.value.length, editorNode.value.length)');
  await key('Enter');
  assert.equal(await cdp.evaluate('host.draft.text'), 'Summarize the release notes.\n');
  assert.equal(await cdp.evaluate('host.calls.length'), 0);
  await key('Tab');
  assert.equal(await cdp.evaluate('document.activeElement.tagName'), 'SUMMARY');
  await key('Tab');
  assert.equal(await cdp.evaluate('document.activeElement === playNode'), true);
  await key('ArrowDown');
  assert.equal(await cdp.evaluate('document.activeElement.textContent'), 'Send now');
  await key('Escape');
  await key('Tab', 8);
  assert.equal(await cdp.evaluate('document.activeElement === playNode'), true);
  await key('Enter');
  assert.equal(await cdp.evaluate('host.calls.length'), 1);
  await settle(0, {status:'accepted'});
});

test('unsupported primary action never silently selects another action; invalid capability and draft updates do not send', async () => {
  await cdp.evaluate(`view.setActions([actions[2], actions[1]])`);
  assert.equal(await cdp.evaluate('playNode.disabled'), true);
  await click('button[aria-label="Play options"]');
  assert.equal(await cdp.evaluate('document.activeElement.textContent'), 'Queue');
  await key('Enter');
  assert.equal(await cdp.evaluate('host.calls.length'), 0);
  await key('Enter');
  assert.equal(await cdp.evaluate('host.calls[0].action'), 'queue');
  await settle(0, {status:'rejected'});
  await assert.rejects(cdp.evaluate(`view.setActions([{id:'bad', label:'Missing reason', supported:false}])`), /unsupported reason/);
  await cdp.evaluate('view.setActions(actions); host.draft = {text:"invalid revision",revision:""}');
  await click('.plaina-view-toolbar button');
  assert.equal(await cdp.evaluate('host.calls.length'), 1);
  await cdp.evaluate(`host.edit('x'.repeat(200001)); view.refresh();`);
  await click('.plaina-view-toolbar button');
  assert.equal(await cdp.evaluate('host.calls.length'), 1);
  assert.match(await cdp.evaluate(`view.element.querySelector('[role="status"]').textContent`), /Draft unavailable/);
  await cdp.evaluate('view.setActions([])');
  await click('button[aria-label="Play options"]');
  assert.equal(await cdp.evaluate('playNode.disabled'), true);
  assert.match(await cdp.evaluate(`view.element.querySelector('.plaina-view-options').textContent`), /No recipient actions/);
});

test('accepted submission clears exactly its revision, disables duplicate sends and permits later edits while pending', async () => {
  await click('.plaina-view-toolbar button');
  assert.equal(await cdp.evaluate('playNode.disabled'), true);
  await key('Enter');
  assert.equal(await cdp.evaluate('host.calls.length'), 1);
  await replaceDraft('Follow-up draft');
  await settle(0, {status: 'accepted'});
  assert.deepEqual(await cdp.evaluate(`[editorNode.value, host.draft.text, host.clears, host.calls[0].draft.text]`), [
    'Follow-up draft', 'Follow-up draft', ['r1'], 'Summarize the release notes.',
  ]);
  await click('.plaina-view-toolbar button');
  await settle(1, {status: 'accepted'});
  assert.deepEqual(await cdp.evaluate(`[editorNode.value, host.draft.text, host.clears.length, host.calls.length]`), ['', '', 2, 2]);
  await click('.plaina-view-toolbar button');
  assert.equal(await cdp.evaluate('host.calls.length'), 2, 'Empty draft is not submitted.');
});

test('editing away and back to the submitted text creates a new revision that acceptance cannot clear', async () => {
  await click('.plaina-view-toolbar button');
  await replaceDraft('Temporary edit');
  await replaceDraft('Summarize the release notes.');
  await settle(0, {status: 'accepted'});
  assert.equal(await cdp.evaluate('host.draft.text'), 'Summarize the release notes.');
  assert.match(await cdp.evaluate(`view.element.querySelector('[role="status"]').textContent`), /newer draft was kept/);
});

test('reusable instruction text can keep its draft after acceptance with an explicit host policy', async () => {
  await cdp.evaluate(`view.destroy(); view = makeView({clearAfterAccept:false}); document.querySelector('main').append(view.element);`);
  await click('.plaina-text-view .plaina-view-toolbar button');
  await settle(0, {status:'accepted'});
  assert.deepEqual(await cdp.evaluate(`[host.draft.text, host.clears.length, host.calls.length]`), ['Summarize the release notes.', 0, 1]);
  assert.match(await cdp.evaluate(`view.element.querySelector('[role="status"]').textContent`), /Accepted. Draft kept/);
});

test('rejected and unknown results preserve drafts; only a correlated reconciliation releases the unknown fence', async () => {
  await click('.plaina-view-toolbar button');
  await settle(0, {status: 'rejected'});
  assert.equal(await cdp.evaluate('host.clears.length'), 0);
  await click('.plaina-view-toolbar button');
  await settle(1, {status: 'unknown'});
  assert.deepEqual(await cdp.evaluate(`[editorNode.value, playNode.disabled, host.clears.length,
    view.resolveSubmission(host.calls[0], {status:'accepted'})]`), ['Summarize the release notes.', true, 0, false]);
  await replaceDraft('Keep this later edit');
  assert.equal(await cdp.evaluate(`view.resolveSubmission(host.calls[1], {status:'accepted'})`), true);
  assert.deepEqual(await cdp.evaluate(`[editorNode.value, playNode.disabled, host.clears]`), ['Keep this later edit', false, ['r1']]);
  assert.equal(await cdp.evaluate(`view.resolveSubmission(host.calls[1], {status:'accepted'})`), false);
});

test('thrown, rejected-promise and malformed submission acknowledgements remain unknown and never retry automatically', async () => {
  for (const mode of ['throw', 'reject', 'malformed']) {
    await cdp.evaluate(`host.throwSubmit = ${mode === 'throw'};`);
    await click('.plaina-view-toolbar button');
    if (mode === 'reject') await cdp.evaluate(`host.receipts.at(-1).reject(Error('Connection lost'))`);
    if (mode === 'malformed') await cdp.evaluate(`host.receipts.at(-1).resolve({ok:true})`);
    await until(() => cdp.evaluate('playNode.disabled && view.element.querySelector(\'[role="status"]\').textContent.includes("unknown")'), 'Unknown outcome not shown.');
    assert.equal(await cdp.evaluate('host.clears.length'), 0);
    assert.equal(await cdp.evaluate(`view.resolveSubmission(host.calls.at(-1), {status:'rejected'})`), true);
  }
  assert.equal(await cdp.evaluate('host.calls.length'), 3);
  assert.equal(await cdp.evaluate('editorNode.value'), 'Summarize the release notes.');
});

test('read, edit and clear failures remain visible; failed edits are retained locally and cannot be sent', async () => {
  await cdp.evaluate('host.editFails = true');
  await replaceDraft('Unsaved local edit');
  assert.deepEqual(await cdp.evaluate(`[editorNode.value, host.draft.text, playNode.disabled, view.refresh(), host.calls.length]`), [
    'Unsaved local edit', 'Summarize the release notes.', true, false, 0,
  ]);
  assert.match(await cdp.evaluate(`view.element.querySelector('[role="status"]').textContent`), /Draft edit failed/);
  await cdp.evaluate('host.editFails = false');
  await cdp.call('Input.insertText', {text: '!'});
  await cdp.evaluate('host.readFails = true');
  await click('.plaina-view-toolbar button');
  assert.equal(await cdp.evaluate('host.calls.length'), 0);
  assert.match(await cdp.evaluate(`view.element.querySelector('[role="status"]').textContent`), /Draft unavailable/);
  await cdp.evaluate('host.readFails = false; host.clearFails = true;');
  await click('.plaina-view-toolbar button');
  await settle(0, {status: 'accepted'});
  assert.equal(await cdp.evaluate('editorNode.value'), 'Unsaved local edit!');
  assert.match(await cdp.evaluate(`view.element.querySelector('[role="status"]').textContent`), /Accepted, but draft clearing failed/);
});

test('external changes require review before Play and do not replace DOM or steal focus', async () => {
  await click('textarea');
  await cdp.evaluate(`editorNode.setSelectionRange(3, 7); host.edit('Changed by another view'); view.refresh();`);
  assert.deepEqual(await cdp.evaluate(`[editorNode.value, document.activeElement === editorNode, editorNode.selectionStart, editorNode.selectionEnd]`), [
    'Changed by another view', true, 3, 7,
  ]);
  await cdp.evaluate(`host.edit('Changed again before sending');`);
  await click('.plaina-view-toolbar button');
  assert.equal(await cdp.evaluate('host.calls.length'), 0);
  assert.equal(await cdp.evaluate('editorNode.value'), 'Changed again before sending');
  await click('.plaina-view-toolbar button');
  await settle(0, {status: 'accepted'});
  assert.equal(await cdp.evaluate('host.calls[0].draft.text'), 'Changed again before sending');
});

test('output find navigates exact Plain and Raw ranges with pointer and native Tab/Enter', async () => {
  await cdp.evaluate(`output.setOutput({plain:'alpha 🧭 alpha', raw:'{"alpha":"alpha"}'});`);
  assert.equal(await cdp.evaluate('findNode.labels[0].textContent'), 'Find in output');
  await findOutput('alpha');
  assert.equal(await cdp.evaluate('findStatus.textContent'), '1 / 2 matches');
  await assertNoOutputSelection();
  await key('Tab');
  assert.equal(await cdp.evaluate('document.activeElement.textContent'), 'Previous match');
  await key('Enter');
  await assertOutputRange(9, 14, 'alpha');
  await key('Tab');
  assert.equal(await cdp.evaluate('document.activeElement.textContent'), 'Next match');
  await key('Enter');
  await assertOutputRange(0, 5, 'alpha');
  assert.equal(await cdp.evaluate('findStatus.textContent'), '1 / 2 matches');
  await clickOutputButton('Next match');
  await assertOutputRange(9, 14, 'alpha');
  await clickOutputButton('Previous match');
  await assertOutputRange(0, 5, 'alpha');
  await clickOutputButton('Raw');
  assert.deepEqual(await cdp.evaluate('[findNode.value, findStatus.textContent, outputPre.textContent]'),
    ['alpha', '1 / 2 matches', '{"alpha":"alpha"}']);
  await assertNoOutputSelection();
  await clickOutputButton('Next match');
  await assertOutputRange(10, 15, 'alpha');
  await clickOutputButton('Next match');
  await assertOutputRange(2, 7, 'alpha');
  await clickOutputButton('Plain');
  assert.equal(await cdp.evaluate('findStatus.textContent'), '1 / 2 matches');
  await assertNoProducerOperations();
});

test('output find is literal, case sensitive and uses UTF-16 offsets without normalization or overlap', async () => {
  await cdp.evaluate(`output.setOutput({plain:'banana ana', raw:''});`);
  await findOutput('ana');
  assert.equal(await cdp.evaluate('findStatus.textContent'), '1 / 2 matches');
  await clickOutputButton('Next match');
  await assertOutputRange(7, 10, 'ana');
  await clickOutputButton('Next match');
  await assertOutputRange(1, 4, 'ana');
  await cdp.evaluate(`output.setOutput({plain:'🧭 e\u0301 é 🧭 e\u0301', raw:''});`);
  await findOutput('e\u0301');
  assert.equal(await cdp.evaluate('findStatus.textContent'), '1 / 2 matches');
  await clickOutputButton('Next match');
  await assertOutputRange(11, 13, 'e\u0301');
  await clickOutputButton('Next match');
  await assertOutputRange(3, 5, 'e\u0301');
  await findOutput('🧭');
  await clickOutputButton('Next match');
  await assertOutputRange(8, 10, '🧭');
  await clickOutputButton('Next match');
  await assertOutputRange(0, 2, '🧭');
  await findOutput('é');
  assert.equal(await cdp.evaluate('findStatus.textContent'), '1 / 1 matches');
  await clickOutputButton('Next match');
  await assertOutputRange(6, 7, 'é');
  const hostile = '<img src=x onerror="window.executed=true">.*[x]<script>bad()</script>';
  await cdp.evaluate(`output.setOutput({plain:${JSON.stringify(hostile)}, raw:''});`);
  await findOutput('<img src=x onerror="window.executed=true">');
  await clickOutputButton('Next match');
  await assertOutputRange(0, 42, '<img src=x onerror="window.executed=true">');
  await findOutput('.*[x]');
  await clickOutputButton('Next match');
  await assertOutputRange(42, 47, '.*[x]');
  assert.deepEqual(await cdp.evaluate('[outputPre.childNodes.length, document.querySelectorAll("img,script").length, Boolean(window.executed)]'),
    [1, 0, false]);
  await findOutput('.*[X]');
  assert.equal(await cdp.evaluate('findStatus.textContent'), '0 / 0 matches');
  await assertNoProducerOperations();
});

test('empty and missing output queries disable navigation and leave the search entry editable', async () => {
  await cdp.evaluate(`output.setOutput({plain:'alpha alpha', raw:''});`);
  for (const query of ['', 'ALPHA', '[', 'alpha alpha alpha']) {
    await findOutput(query);
    assert.deepEqual(await cdp.evaluate(`[findNode.value, findStatus.textContent,
      [...output.element.querySelectorAll('button')].filter(item => item.textContent.endsWith('match')).map(item => item.disabled)]`),
    [query, '0 / 0 matches', [true, true]]);
    await clickOutputButton('Next match');
    await clickOutputButton('Previous match');
    await assertNoOutputSelection();
  }
  await findOutput('alpha');
  await clickOutputButton('Next match');
  await assertOutputRange(6, 11, 'alpha');
  await findOutput('');
  await assertNoOutputSelection();
  await key('Enter');
  assert.equal(await cdp.evaluate('document.activeElement === findNode'), true);
  await cdp.call('Input.insertText', {text:'alpha'});
  assert.deepEqual(await cdp.evaluate('[findNode.value, findStatus.textContent]'), ['alpha', '1 / 2 matches']);
  await assertNoProducerOperations();
});

test('output updates preserve or reset local position at the active retained text boundary', async () => {
  await cdp.evaluate(`output.setOutput({plain:'a a a', raw:'a a'});`);
  await findOutput('a');
  await clickOutputButton('Next match');
  await assertOutputRange(2, 3, 'a');
  await cdp.evaluate(`output.setOutput({plain:'a a a', raw:'a a a a'});`);
  assert.equal(await cdp.evaluate('findStatus.textContent'), '2 / 3 matches');
  await assertOutputRange(2, 3, 'a');
  await clickOutputButton('Plain');
  assert.equal(await cdp.evaluate('findStatus.textContent'), '2 / 3 matches');
  await assert.rejects(cdp.evaluate(`output.setOutput({plain:'replace', raw:null})`), /plain and raw strings/);
  assert.deepEqual(await cdp.evaluate('[outputPre.textContent, findNode.value, findStatus.textContent]'), ['a a a', 'a', '2 / 3 matches']);
  await assertOutputRange(2, 3, 'a');
  await cdp.evaluate(`output.setOutput({plain:'a changed a', raw:'a a a a'});`);
  assert.equal(await cdp.evaluate('findStatus.textContent'), '1 / 3 matches');
  await assertNoOutputSelection();
  await clickOutputButton('Raw');
  assert.equal(await cdp.evaluate('findStatus.textContent'), '1 / 4 matches');
  await clickOutputButton('Next match');
  await assertOutputRange(2, 3, 'a');
  await cdp.evaluate(`output.setOutput({plain:'inactive', raw:'a a a a'});`);
  assert.equal(await cdp.evaluate('findStatus.textContent'), '2 / 4 matches');
  await assertOutputRange(2, 3, 'a');
  await cdp.evaluate(`output.setOutput({plain:'inactive', raw:'a a'});`);
  assert.equal(await cdp.evaluate('findStatus.textContent'), '1 / 2 matches');
  await clickOutputButton('Next match');
  await assertOutputRange(2, 3, 'a');
  await cdp.evaluate(`output.setOutput({plain:'a a', raw:'a a'});`);
  await clickOutputButton('Plain');
  assert.equal(await cdp.evaluate('findStatus.textContent'), '1 / 2 matches', 'Even identical mode text recomputes on a mode change.');
  await assertNoProducerOperations();
});

test('find scans only the capped prefix, keeps fixed DOM and scrolls the selected match into view', async () => {
  await cdp.evaluate(`output.setOutput({plain:'a'.repeat(100) + 'beyond', raw:'x'.repeat(98) + 'edge'});`);
  await findOutput('beyond');
  assert.equal(await cdp.evaluate('findStatus.textContent'), '0 / 0 matches');
  await clickOutputButton('Raw');
  await findOutput('edge');
  assert.equal(await cdp.evaluate('findStatus.textContent'), '0 / 0 matches', 'A partial match cut by the cap is absent.');
  await findOutput('ed');
  await clickOutputButton('Next match');
  await assertOutputRange(98, 100, 'ed');
  assert.deepEqual(await cdp.evaluate(`(() => {
    const notice = output.element.querySelector(':scope > [role="status"]');
    return [notice.textContent.includes('first 100 characters'), notice.getBoundingClientRect().height > 0,
      findStatus.getBoundingClientRect().height > 0];
  })()`), [true, true, true]);
  await clickOutputButton('Plain');
  await findOutput('a');
  assert.equal(await cdp.evaluate('findStatus.textContent'), '1 / 100 matches');
  assert.deepEqual(await cdp.evaluate(`(() => {
    const size = output.element.querySelectorAll('*').length;
    for (let i = 0; i < 200; i++) output.setOutput({plain:'a'.repeat(i + 1), raw:''});
    return [output.element.querySelectorAll('*').length === size, outputPre.childNodes.length,
      outputPre.firstChild === outputText, outputPre.textContent.length];
  })()`), [true, 1, true, 100]);
  // Make the real output scroll, then verify both ends are visible after wrapping.
  await cdp.evaluate(`outputPre.style.maxHeight = '40px'; output.setOutput({plain:'a\\n'.repeat(49), raw:''});`);
  await clickOutputButton('Previous match');
  await assertOutputRange(96, 97, 'a');
  assert.equal(await cdp.evaluate(`(() => {
    const box = outputPre.getBoundingClientRect();
    const match = document.getSelection().getRangeAt(0).getBoundingClientRect();
    return outputPre.scrollTop > 0 && match.top >= box.top && match.bottom <= box.bottom
      && match.top >= 0 && match.bottom <= innerHeight;
  })()`), true);
  await clickOutputButton('Next match');
  await assertOutputRange(0, 1, 'a');
  assert.equal(await cdp.evaluate('outputPre.scrollTop'), 0);
  await assertNoProducerOperations();
});

test('output find reveals the selected range through a short viewport and a clipping ancestor', async () => {
  await cdp.call('Emulation.setDeviceMetricsOverride', {width:600, height:240, deviceScaleFactor:1, mobile:false});
  try {
    await cdp.evaluate(`view.destroy(); output.setOutput({plain:'a\\n'.repeat(49), raw:''});`);
    await findOutput('a');
    await key('Tab');
    assert.equal(await cdp.evaluate('document.activeElement.textContent'), 'Previous match');
    await key('Enter');
    await assertOutputRange(96, 97, 'a');
    const viewportBounds = await cdp.evaluate(`(() => {
      const match = document.getSelection().getRangeAt(0).getBoundingClientRect();
      const box = outputPre.getBoundingClientRect();
      return {top:match.top, bottom:match.bottom, preTop:box.top, preBottom:box.bottom, height:innerHeight};
    })()`);
    assert.ok(viewportBounds.top >= 0 && viewportBounds.bottom <= viewportBounds.height
      && viewportBounds.top >= viewportBounds.preTop && viewportBounds.bottom <= viewportBounds.preBottom,
    `The range must be visible even when the output region is taller than the viewport: ${JSON.stringify(viewportBounds)}`);

    await cdp.evaluate(`window.scrollTo(0, 0);
      const main = document.querySelector('main');
      main.style.height = '180px'; main.style.overflow = 'auto'; main.style.border = '3px solid';
      main.scrollTop = 0;`);
    await findOutput('a');
    await key('Tab');
    await key('Enter');
    await assertOutputRange(96, 97, 'a');
    assert.equal(await cdp.evaluate(`(() => {
      const main = document.querySelector('main');
      const box = main.getBoundingClientRect();
      const top = box.top + main.clientTop;
      const match = document.getSelection().getRangeAt(0).getBoundingClientRect();
      return main.scrollTop > 0 && match.top >= top && match.bottom <= top + main.clientHeight
        && match.top >= 0 && match.bottom <= innerHeight;
    })()`), true, 'The range must also pass through the enclosing scrollport.');
    await key('Tab');
    assert.equal(await cdp.evaluate('document.activeElement.textContent'), 'Next match');
    await key('Enter');
    await assertOutputRange(0, 1, 'a');
    await assertNoProducerOperations();
  } finally {
    await cdp.call('Emulation.setDeviceMetricsOverride', {width:1000, height:1000, deviceScaleFactor:1, mobile:false});
  }
});

test('Enter in output Find stays local inside a form and leaves native editing and match buttons usable', async () => {
  await cdp.evaluate(`window.formSubmits = 0;
    const form = document.createElement('form');
    form.addEventListener('submit', event => {event.preventDefault(); formSubmits++;});
    const submit = document.createElement('button');
    submit.textContent = 'Host submit'; submit.id = 'host-submit'; submit.type = 'submit';
    document.querySelector('main').append(form); form.append(output.element, submit);
    output.setOutput({plain:'alpha alpha', raw:''});`);
  await findOutput('alpha');
  await key('Enter');
  assert.deepEqual(await cdp.evaluate('[formSubmits, document.activeElement === findNode, findNode.value, findStatus.textContent]'),
    [0, true, 'alpha', '1 / 2 matches']);
  await assertNoOutputSelection();
  await cdp.call('Input.insertText', {text:'x'});
  assert.equal(await cdp.evaluate('findStatus.textContent'), '0 / 0 matches');
  await key('Backspace');
  await key('Tab');
  await key('Enter');
  await assertOutputRange(6, 11, 'alpha');
  assert.equal(await cdp.evaluate('formSubmits'), 0);
  await assertNoProducerOperations();
  await click('#host-submit');
  assert.equal(await cdp.evaluate('formSubmits'), 1, 'The enclosing form still supports explicit native submission.');
  await assertNoProducerOperations();
});

test('output mounts own independent queries and positions and remain inert after destroy and reattachment', async () => {
  await cdp.evaluate(`output.setOutput({plain:'a b a b', raw:'raw'});
    window.otherOutput = makeOutput(); otherOutput.element.id = 'other-output';
    otherOutput.setOutput({plain:'a b a b', raw:'raw'});
    document.querySelector('main').append(otherOutput.element);`);
  await findOutput('a');
  await clickOutputButton('Next match');
  await assertOutputRange(4, 5, 'a');
  await click('#other-output input');
  await cdp.call('Input.insertText', {text:'b'});
  assert.deepEqual(await cdp.evaluate(`[findNode.value, findStatus.textContent,
    otherOutput.element.querySelector('input').value,
    otherOutput.element.querySelector('[aria-label="Find matches"]').textContent]`),
    ['a', '2 / 2 matches', 'b', '1 / 2 matches']);
  await cdp.evaluate(`window.retainedOutput = output.element; output.destroy();
    document.querySelector('main').append(retainedOutput); window.disposedDOM = retainedOutput.innerHTML;
    output.setOutput({plain:'replacement', raw:'replacement'}); output.setOutput(null);
    for (const control of retainedOutput.querySelectorAll('button')) control.click();
    findNode.dispatchEvent(new Event('input', {bubbles:true}));
    window.disposedKey = new KeyboardEvent('keydown', {key:'Enter', bubbles:true, cancelable:true});
    findNode.dispatchEvent(disposedKey);`);
  assert.deepEqual(await cdp.evaluate(`[retainedOutput.innerHTML === disposedDOM, outputPre.textContent,
    findNode.value, findStatus.textContent, outputText === outputPre.firstChild,
    [...retainedOutput.querySelectorAll('button,input')].every(item => item.disabled), disposedKey.defaultPrevented]`),
    [true, 'a b a b', 'a', '2 / 2 matches', true, true, false]);
  await assertNoOutputSelection();
  await cdp.evaluate('output.destroy()');
  await click('#other-output input');
  await key('a', process.platform === 'darwin' ? 4 : 2);
  await cdp.call('Input.insertText', {text:'a'});
  assert.equal(await cdp.evaluate(`otherOutput.element.querySelector('[aria-label="Find matches"]').textContent`), '1 / 2 matches');
  await assertNoProducerOperations();
});

test('plain/raw output and preview treat hostile markup literally, bound retained output and preserve stable elements', async () => {
  const hostile = '<img src=x onerror="window.executed=true">\n<script>window.executed=true</script>';
  await replaceDraft(hostile);
  await click('summary');
  await cdp.evaluate(`output.setOutput({plain: ${JSON.stringify(hostile)}, raw:'{"status":"partial"}'}); window.outputPre = output.element.querySelector('pre');`);
  assert.deepEqual(await cdp.evaluate(`[previewNode.textContent, outputPre.textContent, document.querySelectorAll('img,script').length, Boolean(window.executed), host.calls.length]`), [
    hostile, hostile, 0, false, 0,
  ]);
  await clickOutputButton('Raw');
  assert.equal(await cdp.evaluate('outputPre.textContent'), '{"status":"partial"}');
  await cdp.evaluate(`output.setOutput({plain:'Done', raw:'x'.repeat(1000)});`);
  assert.deepEqual(await cdp.evaluate(`[outputPre === output.element.querySelector('pre'), outputPre.textContent.length,
    output.element.querySelector(':scope > [role="status"]').textContent.includes('first 100 characters')]`), [true, 100, true]);
  await assert.rejects(cdp.evaluate(`output.setOutput({plain:'invalid', raw:{}})`), /plain and raw strings/);
  assert.equal(await cdp.evaluate('outputPre.textContent.length'), 100, 'Invalid update does not destroy previous output.');
  await clickOutputButton('Plain');
  assert.equal(await cdp.evaluate('outputPre.textContent'), 'Done');
  assert.deepEqual(await cdp.evaluate(`(() => {
    const count = output.element.querySelectorAll('*').length;
    for (let index = 0; index < 2000; index++) output.setOutput({plain:'Partial ' + index, raw:'x'.repeat(1000)});
    return [output.element.querySelectorAll('*').length === count, outputPre === output.element.querySelector('pre'), outputPre.textContent];
  })()`), [true, true, 'Partial 1999'], 'Repeated output updates keep fixed DOM size and the latest value.');
});

test('independent views share only host state; destroy removes interaction without cancelling an accepted operation', async () => {
  await cdp.evaluate(`window.other = makeView(); document.querySelector('main').append(other.element);`);
  await click('.plaina-view-toolbar button');
  await cdp.evaluate('view.destroy(); other.refresh();');
  await cdp.evaluate(`host.receipts[0].resolve({status:'accepted'})`);
  await until(() => cdp.evaluate('host.clears.length === 1'), 'Acceptance did not reach the draft owner after disposal.');
  await cdp.evaluate('other.refresh()');
  assert.deepEqual(await cdp.evaluate(`[host.calls.length, host.clears, other.element.querySelector('textarea').value]`), [1, ['r1'], '']);
  await cdp.evaluate(`playNode.click(); optionNode.click(); view.refresh(); output.destroy(); output.setOutput({plain:'ignored',raw:'ignored'});`);
  assert.equal(await cdp.evaluate('host.calls.length'), 1);
  assert.equal(await cdp.evaluate('output.element.isConnected'), false);
});

for (const [name, text] of [
  ['CRLF', 'Review release notes.\r\nPrepare a summary.'],
  ['CR', 'Review release notes.\rPrepare a summary.'],
  ['LF', 'Review release notes.\nPrepare a summary.'],
]) {
  for (const initial of [true, false]) {
    test(`${name} canonical draft submits unchanged after ${initial ? 'mount' : 'external refresh'}`, async () => {
      await cdp.evaluate(`host.edit(${JSON.stringify(text)});
        ${initial ? `view.destroy(); view = makeView(); document.querySelector('main').prepend(view.element);` : 'view.refresh();'}
        window.editorNode = view.element.querySelector('textarea');`);
      await click('textarea');
      await cdp.evaluate('editorNode.setSelectionRange(3, 7); view.refresh(); view.refresh();');
      assert.deepEqual(await cdp.evaluate(`[host.calls.length, host.draft, editorNode.value,
        editorNode.selectionStart, editorNode.selectionEnd, document.activeElement === editorNode]`), [
        0, {text, revision:'r2'}, 'Review release notes.\nPrepare a summary.', 3, 7, true,
      ]);
      await click('.plaina-text-view .plaina-view-toolbar button');
      await click('.plaina-text-view .plaina-view-toolbar button');
      assert.deepEqual(await cdp.evaluate('host.calls'), [{draft:{text, revision:'r2'}, action:'send'}]);
      await settle(0, {status:'accepted'});
      assert.deepEqual(await cdp.evaluate('[host.draft.text, host.clears]'), ['', ['r2']]);
    });
  }
}

test('equal display with a new canonical revision requires review; actual input submits the edited LF draft', async () => {
  await cdp.evaluate(`host.edit('Review\\r\\nnotes'); view.refresh(); host.edit('Review\\nnotes');`);
  await click('.plaina-view-toolbar button');
  assert.deepEqual(await cdp.evaluate('[host.calls.length, editorNode.value, host.draft.revision]'), [0, 'Review\nnotes', 'r3']);
  await cdp.evaluate('host.edit(host.draft.text)');
  await click('.plaina-view-toolbar button');
  assert.equal(await cdp.evaluate('host.calls.length'), 0, 'A revision-only change also needs review.');
  await click('.plaina-view-toolbar button');
  assert.deepEqual(await cdp.evaluate('host.calls[0]'), {draft:{text:'Review\nnotes', revision:'r4'}, action:'send'});
  await settle(0, {status:'rejected'});
  await cdp.evaluate(`host.edit('Review\\r\\nnotes'); view.refresh();`);
  await click('textarea');
  await cdp.evaluate('editorNode.setSelectionRange(editorNode.value.length, editorNode.value.length)');
  await cdp.call('Input.insertText', {text:'!'});
  assert.deepEqual(await cdp.evaluate('[host.calls.length, host.draft]'), [1, {text:'Review\nnotes!', revision:'r6'}]);
  await click('.plaina-view-toolbar button');
  assert.deepEqual(await cdp.evaluate('host.calls[1]'), {draft:{text:'Review\nnotes!', revision:'r6'}, action:'send'});
  await settle(1, {status:'accepted'});
});

for (const text of ['\n', '   ']) {
  test(`terminal recipient receives intentional ${text === '\n' ? 'newline' : 'spaces'} only on explicit Play`, async () => {
    await cdp.evaluate(`host.edit(''); view.refresh(); view.setActions([{id:'stdin',label:'Terminal input',supported:true}]);`);
    if (text === '\n') { await click('textarea'); await key('Enter'); }
    else await replaceDraft(text);
    assert.deepEqual(await cdp.evaluate('[host.calls.length, host.draft, editorNode.value]'), [0, {text, revision:'r3'}, text]);
    await click('.plaina-view-toolbar button');
    assert.deepEqual(await cdp.evaluate('host.calls'), [{draft:{text, revision:'r3'}, action:'stdin'}]);
    // Recipient validation still owns rejection; the view preserves the exact input.
    await settle(0, {status:'rejected'});
    assert.deepEqual(await cdp.evaluate('[host.draft.text, editorNode.value, host.clears]'), [text, text, []]);
    await click('.plaina-view-toolbar button');
    await settle(1, {status:'accepted'});
    assert.deepEqual(await cdp.evaluate('[host.calls.length, host.draft.text, host.clears]'), [2, '', ['r3']]);
  });
}

const retrySelector = '.plaina-text-view .plaina-view-toolbar button:nth-child(3)';

for (const retrying of [false, true]) {
  test(`synchronous host draft-change notifications preserve ${retrying ? 'retry recovery' : 'ordinary editing'}`, async () => {
    const text = 'Summarize the release notes.!';
    await cdp.evaluate(`
      host.editFails = ${retrying};
      host.refreshes = [];
      host.afterEdit = () => host.refreshes.push(view.refresh());
    `);
    await click('textarea');
    await key('End', process.platform === 'darwin' ? 4 : 2);
    await cdp.call('Input.insertText', {text:'!'});
    if (retrying) {
      assert.deepEqual(await cdp.evaluate('[host.draft.revision, playNode.disabled, retryNode.hidden]'), ['r1', true, false]);
      await cdp.evaluate('host.editFails = false');
      await click(retrySelector);
    }
    assert.deepEqual(await cdp.evaluate(`[
      host.draft, host.edits, host.refreshes, host.reads, host.calls.length, host.clears.length,
      editorNode.value, editorNode === view.element.querySelector('textarea'), playNode.disabled, retryNode.hidden,
    ]`), [{text, revision:'r2'}, Array(retrying ? 2 : 1).fill(text), [!retrying], retrying ? 2 : 3,
      0, 0, text, true, false, true]);
    const status = await cdp.evaluate(`view.element.querySelector('[role="status"]').textContent`);
    if (retrying) assert.match(status, /Draft edit recovered/);
    else assert.equal(status, '');
    await click('.plaina-text-view .plaina-view-toolbar button');
    assert.deepEqual(await cdp.evaluate('host.calls'), [{draft:{text, revision:'r2'}, action:'send'}]);
    await settle(0, {status:'rejected'});
  });
}

test('synchronous host notifications cannot validate an edit that reuses its revision', async () => {
  await cdp.evaluate(`
    host.refreshes = [];
    host.edit = text => { host.draft = {text, revision:'r1'}; };
    host.afterEdit = () => host.refreshes.push(view.refresh());
  `);
  await replaceDraft('Changed text without a fresh revision');
  assert.deepEqual(await cdp.evaluate(`[
    host.draft, host.edits, host.refreshes, host.reads, playNode.disabled, retryNode.hidden,
    editorNode.value, view.refresh(), host.calls.length, host.clears.length,
  ]`), [{text:'Changed text without a fresh revision', revision:'r1'}, ['Changed text without a fresh revision'],
    [true], 3, true, false, 'Changed text without a fresh revision', false, 0, 0]);
  assert.match(await cdp.evaluate(`view.element.querySelector('[role="status"]').textContent`), /Draft edit failed.*Retry draft edit/);
});

for (const activation of ['pointer', 'keyboard']) {
  for (const text of ['Revisão café 📝\n第二行\n', '']) {
    test(`${activation} retries the unchanged ${text === '' ? 'empty' : 'Unicode multiline'} failed buffer without form submission`, async () => {
      assert.deepEqual(await cdp.evaluate('[retryNode.type, retryNode.hidden, retryNode.disabled]'), ['button', true, true]);
      await cdp.evaluate(`
        window.formSubmissions = 0;
        const form = document.createElement('form');
        form.addEventListener('submit', event => { event.preventDefault(); formSubmissions++; });
        document.querySelector('main').append(form); form.append(view.element);
        host.editFails = true;
      `);
      await replaceDraft(text);
      const inputEvents = await cdp.evaluate('inputEvents');
      assert.ok(inputEvents > 0, 'Real browser input reached the textarea.');
      assert.deepEqual(await cdp.evaluate('[host.edits, host.reads, host.draft.revision, playNode.disabled, retryNode.hidden]'),
        [Array(inputEvents).fill(text), 1, 'r1', true, false]);
      await cdp.evaluate('host.editFails = false');
      if (activation === 'pointer') await click(retrySelector);
      else {
        // Play is disabled: normal Tab visits Preview, options, then Retry.
        await key('Tab'); await key('Tab'); await key('Tab');
        assert.equal(await cdp.evaluate('document.activeElement === retryNode'), true);
        await key('Enter');
      }
      assert.deepEqual(await cdp.evaluate(`[
        host.draft, host.edits, host.reads, host.calls.length, host.clears.length,
        editorNode.value, editorNode === view.element.querySelector('textarea'),
        playNode.disabled, retryNode.hidden, formSubmissions, inputEvents,
      ]`), [{text, revision:'r2'}, Array(inputEvents + 1).fill(text), 2, 0, 0, text, true, false, true, 0, inputEvents]);
      assert.match(await cdp.evaluate(`view.element.querySelector('[role="status"]').textContent`), /Draft edit recovered/);
      await click('.plaina-text-view .plaina-view-toolbar button');
      if (text === '') {
        assert.deepEqual(await cdp.evaluate('[host.calls.length, host.clears.length, formSubmissions]'), [0, 0, 0]);
      } else {
        assert.deepEqual(await cdp.evaluate('host.calls'), [{draft:{text, revision:'r2'}, action:'send'}]);
        await settle(0, {status:'rejected'});
      }
    });
  }
}

test('retry retains failed text across repeated edit errors, failed observation and invalid host adoption', async () => {
  const text = 'Unchanged café 📝\nKeep this exact line.\n';
  await cdp.evaluate('host.editFails = true');
  await replaceDraft(text);
  const inputEvents = await cdp.evaluate('inputEvents');
  await click(retrySelector);
  assert.deepEqual(await cdp.evaluate('[host.edits, host.reads, host.draft.revision]'), [Array(inputEvents + 1).fill(text), 1, 'r1']);
  const failures = [
    'host.readFails = true',
    `host.readFails = false; host.readOverride = {text:'Different text', revision:'other'}`,
    `host.readOverride = {text:editorNode.value, revision:''}`,
    `host.readOverride = {text:editorNode.value, revision:'r1'}`,
  ];
  await cdp.evaluate('host.editFails = false');
  for (const failure of failures) {
    await cdp.evaluate(failure);
    await click(retrySelector);
    assert.deepEqual(await cdp.evaluate(`[editorNode.value, host.draft.text, playNode.disabled,
      retryNode.hidden, view.refresh(), host.calls.length, host.clears.length]`), [text, text, true, false, false, 0, 0]);
    const status = await cdp.evaluate(`view.element.querySelector('[role="status"]').textContent`);
    assert.match(status, /Draft edit failed.*Retry draft edit/);
    assert.doesNotMatch(status, /Private|diagnostic|<b>|recovered/);
    await click('.plaina-view-toolbar button');
    assert.equal(await cdp.evaluate('host.calls.length'), 0);
  }
  await cdp.evaluate('host.readOverride = null');
  await click(retrySelector);
  assert.deepEqual(await cdp.evaluate('[host.draft, host.edits, host.reads, playNode.disabled, host.calls.length, host.clears.length]'),
    [{text, revision:'r6'}, Array(inputEvents + 6).fill(text), 6, false, 0, 0]);
});

test('retry preserves textarea identity, selection, scroll and the native undo history', async () => {
  const text = Array.from({length:60}, (_, i) => `Review café 📝 line ${i}: ${'detail '.repeat(40)}`).join('\n');
  await cdp.evaluate(`host.editFails = true; editorNode.wrap = 'off';`);
  await replaceDraft(text);
  const inputEvents = await cdp.evaluate('inputEvents');
  await cdp.evaluate(`editorNode.setSelectionRange(7, 14, 'backward'); editorNode.scrollTop = 180; editorNode.scrollLeft = 40;
    window.beforeRetry = [editorNode.selectionStart, editorNode.selectionEnd, editorNode.selectionDirection, editorNode.scrollTop, editorNode.scrollLeft];
    host.editFails = false;`);
  const beforeRetry = await cdp.evaluate('beforeRetry');
  assert.deepEqual(beforeRetry, [7, 14, 'backward', 180, 40]);
  await click(retrySelector);
  assert.deepEqual(await cdp.evaluate(`[editorNode.selectionStart, editorNode.selectionEnd, editorNode.selectionDirection,
    editorNode.scrollTop, editorNode.scrollLeft]`), beforeRetry);
  assert.deepEqual(await cdp.evaluate('[editorNode === view.element.querySelector("textarea"), editorNode.value, inputEvents, host.edits.length, host.draft.revision]'),
    [true, text, inputEvents, inputEvents + 1, 'r2']);
  assert.equal(await cdp.evaluate(`host.edits.every(text => text === ${JSON.stringify(text)})`), true);
  // Browser buttons can take focus. Returning to the unchanged textarea retains native Undo.
  await cdp.evaluate('editorNode.focus()');
  await key('z', process.platform === 'darwin' ? 4 : 2);
  assert.deepEqual(await cdp.evaluate('[editorNode.value, host.draft, inputEvents, host.calls.length, host.clears.length]'),
    ['Summarize the release notes.', {text:'Summarize the release notes.', revision:'r3'}, inputEvents + 1, 0, 0]);
});

test('IME composition disables retry without overwriting the failed buffer', async () => {
  await cdp.evaluate('host.editFails = true');
  await replaceDraft('編集中 📝\n');
  const inputEvents = await cdp.evaluate('inputEvents');
  // Lifecycle events exercise the fence; this does not claim native OS IME conformance.
  await cdp.evaluate(`host.editFails = false; editorNode.dispatchEvent(new CompositionEvent('compositionstart', {bubbles:true}));`);
  assert.deepEqual(await cdp.evaluate('[retryNode.disabled, playNode.disabled, view.refresh()]'), [true, true, false]);
  await click(retrySelector);
  assert.deepEqual(await cdp.evaluate('[host.edits.length, host.draft.revision]'), [inputEvents, 'r1']);
  await cdp.evaluate(`editorNode.dispatchEvent(new CompositionEvent('compositionend', {bubbles:true}));`);
  assert.equal(await cdp.evaluate('retryNode.disabled'), false);
  await click(retrySelector);
  assert.deepEqual(await cdp.evaluate('[host.draft, host.calls.length, host.clears.length]'), [{text:'編集中 📝\n', revision:'r2'}, 0, 0]);
});

for (const timing of ['before retry', 'after retry']) {
  test(`earlier acceptance ${timing} preserves the newer exact retry and its distinct receipt`, async () => {
    await click('.plaina-view-toolbar button');
    await cdp.evaluate('host.editFails = true');
    await replaceDraft('Newer unsent café 📝\n');
    const inputEvents = await cdp.evaluate('inputEvents');
    if (timing === 'before retry') await settle(0, {status:'accepted'});
    await cdp.evaluate('host.editFails = false');
    const clearsBefore = await cdp.evaluate('host.clears');
    await click(retrySelector);
    assert.deepEqual(await cdp.evaluate('[host.draft, editorNode.value, host.calls.length, host.clears, playNode.disabled]'),
      [{text:'Newer unsent café 📝\n', revision:timing === 'before retry' ? 'r3' : 'r2'},
        'Newer unsent café 📝\n', 1, clearsBefore, timing === 'after retry']);
    if (timing === 'after retry') {
      assert.match(await cdp.evaluate(`view.element.querySelector('[role="status"]').textContent`), /Draft edit recovered.*Awaiting acceptance/);
      await click('.plaina-view-toolbar button');
      assert.equal(await cdp.evaluate('host.calls.length'), 1, 'Successful retry does not release pending submission.');
      await settle(0, {status:'accepted'});
    }
    assert.deepEqual(await cdp.evaluate('[host.draft.text, editorNode.value, host.clears, playNode.disabled, host.edits]'),
      ['Newer unsent café 📝\n', 'Newer unsent café 📝\n', ['r1'], false, Array(inputEvents + 1).fill('Newer unsent café 📝\n')]);
    const status = await cdp.evaluate(`view.element.querySelector('[role="status"]').textContent`);
    assert.match(status, /Accepted/);
    if (timing === 'before retry') assert.match(status, /Draft edit recovered.*Accepted/);
    assert.doesNotMatch(status, /Draft edit failed/);
  });
}

test('successful draft retry leaves an unknown submission fenced until correlated reconciliation', async () => {
  await click('.plaina-view-toolbar button');
  await cdp.evaluate('host.editFails = true');
  await replaceDraft('Retain this follow-up\n');
  await settle(0, {status:'unknown'});
  await cdp.evaluate('host.editFails = false');
  await click(retrySelector);
  assert.deepEqual(await cdp.evaluate('[host.draft, playNode.disabled, host.calls.length, host.clears.length]'),
    [{text:'Retain this follow-up\n', revision:'r2'}, true, 1, 0]);
  assert.match(await cdp.evaluate(`view.element.querySelector('[role="status"]').textContent`), /Draft edit recovered.*Submission outcome unknown/);
  await click('.plaina-view-toolbar button');
  assert.equal(await cdp.evaluate(`view.resolveSubmission({...host.calls[0]}, {status:'accepted'})`), false);
  assert.equal(await cdp.evaluate('playNode.disabled'), true);
  assert.equal(await cdp.evaluate(`view.resolveSubmission(host.calls[0], {status:'accepted'})`), true);
  assert.deepEqual(await cdp.evaluate('[host.draft, editorNode.value, host.calls.length, host.clears, playNode.disabled]'),
    [{text:'Retain this follow-up\n', revision:'r2'}, 'Retain this follow-up\n', 1, ['r1'], false]);
  assert.match(await cdp.evaluate(`view.element.querySelector('[role="status"]').textContent`), /Accepted.*newer draft was kept/);
});

test('two views retain independent failed buffers and retry explicitly adopts over a changed host draft', async () => {
  await cdp.evaluate(`window.other = makeView(); other.element.id = 'other'; document.querySelector('main').append(other.element);
    window.otherEditor = other.element.querySelector('textarea'); host.editFails = true;`);
  await replaceDraft('First failed buffer 📝\n');
  await click('#other textarea');
  await key('a', process.platform === 'darwin' ? 4 : 2);
  await cdp.call('Input.insertText', {text:'Second failed buffer 📝\n'});
  const failedEdits = await cdp.evaluate('host.edits');
  assert.ok(failedEdits.includes('First failed buffer 📝\n'));
  assert.ok(failedEdits.includes('Second failed buffer 📝\n'));
  await cdp.evaluate(`host.edit('External host change'); host.editFails = false;`);
  assert.deepEqual(await cdp.evaluate('[view.refresh(), other.refresh(), editorNode.value, otherEditor.value]'),
    [false, false, 'First failed buffer 📝\n', 'Second failed buffer 📝\n']);
  await click(retrySelector);
  assert.deepEqual(await cdp.evaluate('[host.draft, otherEditor.value, other.refresh()]'),
    [{text:'First failed buffer 📝\n', revision:'r3'}, 'Second failed buffer 📝\n', false]);
  await click('#other .plaina-view-toolbar button:nth-child(3)');
  assert.deepEqual(await cdp.evaluate('[host.draft, editorNode.value, otherEditor.value, host.edits, host.calls.length, host.clears.length]'),
    [{text:'Second failed buffer 📝\n', revision:'r4'}, 'First failed buffer 📝\n', 'Second failed buffer 📝\n',
      [...failedEdits, 'First failed buffer 📝\n', 'Second failed buffer 📝\n'], 0, 0]);
  // The ordinary current-draft review fence still applies to the superseded view.
  await click('.plaina-view-toolbar button');
  assert.deepEqual(await cdp.evaluate('[host.calls.length, editorNode.value]'), [0, 'Second failed buffer 📝\n']);
});

test('destroy removes retry interaction even when the detached enabled button is retained', async () => {
  await cdp.evaluate('host.editFails = true');
  await replaceDraft('Keep detached failed text');
  await cdp.evaluate('host.editFails = false; view.destroy(); retryNode.click();');
  assert.deepEqual(await cdp.evaluate('[retryNode.isConnected, retryNode.disabled, host.edits, host.reads, host.calls.length, host.clears.length, host.draft.revision]'),
    [false, false, ['Keep detached failed text'], 1, 0, 0, 'r1']);
});

for (const mode of ['accepted', 'kept', 'clear failure', 'rejected', 'unknown']) {
  test(`older ${mode} receipt preserves a newer unsaved edit and its actionable failure`, async () => {
    if (mode === 'kept') await cdp.evaluate(`view.destroy(); view = makeView({clearAfterAccept:false}); document.querySelector('main').prepend(view.element);`);
    await click('.plaina-text-view .plaina-view-toolbar button');
    await cdp.evaluate(`host.editFails = true; host.clearFails = ${mode === 'clear failure'};`);
    await replaceDraft('Unsent recovery question.');
    const failure = await cdp.evaluate(`view.element.querySelector('[role="status"]').textContent`);
    assert.match(failure, /Draft edit failed.*retry editing/);
    await settle(0, {status: ['kept', 'clear failure'].includes(mode) ? 'accepted' : mode});
    assert.deepEqual(await cdp.evaluate(`[view.element.querySelector('textarea').value, host.calls,
      view.element.querySelector('button').disabled, view.refresh(), host.draft.text]`), [
      'Unsent recovery question.', [{draft:{text:'Summarize the release notes.',revision:'r1'},action:'send'}],
      true, false, mode === 'accepted' ? '' : 'Summarize the release notes.',
    ]);
    assert.match(await cdp.evaluate(`view.element.querySelector('[role="status"]').textContent`), /Draft edit failed.*retry editing/);
    assert.equal(await cdp.evaluate(`(() => {
      const status = view.element.querySelector('[role="status"]');
      return status.getBoundingClientRect().height > 0 && getComputedStyle(status).visibility === 'visible';
    })()`), true, 'The recovery explanation is visible.');
    if (mode === 'unknown') {
      await cdp.evaluate(`view.resolveSubmission(host.calls[0], {status:'accepted'})`);
      assert.match(await cdp.evaluate(`view.element.querySelector('[role="status"]').textContent`), /Draft edit failed/);
    }
    await cdp.evaluate('host.editFails = false');
    await click('textarea');
    await cdp.call('Input.insertText', {text:'!'});
    assert.deepEqual(await cdp.evaluate(`[view.element.querySelector('textarea').value, host.draft.text,
      view.element.querySelector('button').disabled, host.calls.length]`), [
      'Unsent recovery question.!', 'Unsent recovery question.!', false, 1,
    ]);
    assert.doesNotMatch(await cdp.evaluate(`view.element.querySelector('[role="status"]').textContent`), /Draft edit failed/);
  });
}
