import assert from 'node:assert/strict';
import { after, before, beforeEach, test } from 'node:test';
import { spawn } from 'node:child_process';
import { once } from 'node:events';
import { access, mkdir, mkdtemp, readFile, rm } from 'node:fs/promises';
import { createServer } from 'node:http';
import { tmpdir } from 'node:os';
import { join } from 'node:path';

// Use the existing product suite's driver-free Chromium boundary. Each run owns
// its server, browser and profile; no installed workspace or user data is read.
let server, browser, profile, cdp, origin, browserExited;
const browserErrors = [];
const networkRequests = [];

class CDP {
  sequence = 0;
  pending = new Map();

  constructor(socket) {
    this.socket = socket;
    socket.addEventListener('message', event => {
      const value = JSON.parse(event.data);
      if (value.method === 'Runtime.exceptionThrown') browserErrors.push(value.params.exceptionDetails.text);
      if (value.method === 'Network.requestWillBeSent') {
        networkRequests.push([value.params.request.method, value.params.request.url]);
      }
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
    const value = await this.call('Runtime.evaluate', { expression, awaitPromise: true, returnByValue: true });
    if (value.exceptionDetails) {
      throw new Error(value.exceptionDetails.exception?.description || value.exceptionDetails.text);
    }
    return value.result.value;
  }
}

async function until(check, message) {
  const deadline = Date.now() + 10_000;
  while (Date.now() < deadline) {
    const value = await check();
    if (value) return value;
    await new Promise(resolve => setTimeout(resolve, 20));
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
    try { await access(candidate); return candidate; } catch { /* Probe installed browsers. */ }
  }
  throw new Error('Headless browser prerequisite missing. Set PLAINA_BROWSER to a Chromium executable.');
}

before(async () => {
  const binary = await executable();
  const source = await readFile(new URL('../../src/plaina/web/shortcuts.js', import.meta.url));
  server = createServer((request, response) => {
    if (request.url === '/shortcuts.js') {
      response.writeHead(200, { 'Content-Type': 'text/javascript' }).end(source);
    } else if (request.url === '/') {
      response.writeHead(200, { 'Content-Type': 'text/html; charset=utf-8' }).end(`<!doctype html>
        <title>Scoped workspace shortcut fixture</title>
        <link rel="icon" href="data:,">
        <input id="outsideInput" value="Outside draft">
        <div id="outside" tabindex="0">Outside workspace</div>
        <section id="workspace" tabindex="0">
          <div id="canvas" tabindex="0">Canvas selection</div>
          <form><button id="control" type="button">Workspace control</button></form>
          <input id="input" value="Input draft">
          <textarea id="textarea">Text draft</textarea>
          <select id="select"><option>First</option><option>Second</option></select>
          <div id="editable" contenteditable="true">Editable <span id="editableChild">draft</span></div>
          <div id="plainEditor" contenteditable="plaintext-only">Plain draft</div>
          <div id="customEditor" role="textbox" tabindex="0">Custom editor</div>
          <div id="shadow"></div>
        </section>
        <section id="other" tabindex="0">Another workspace</section>`);
    } else response.writeHead(404).end();
  });
  server.listen(0, '127.0.0.1');
  await once(server, 'listening');
  origin = `http://127.0.0.1:${server.address().port}`;
  const scratch = process.platform === 'win32' ? 'C:/tmp' : tmpdir();
  await mkdir(scratch, { recursive: true });
  profile = await mkdtemp(join(scratch, 'plaina-shortcuts-browser-'));
  browser = spawn(binary, [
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
    if (hasExited(browser)) throw new Error(`Browser exited early: ${browser.exitCode ?? browser.signalCode}`);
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
  await cdp.call('Network.enable');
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
  assert.deepEqual(browserErrors, [], 'No uncaught browser failures');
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
  await cdp.call('Page.navigate', { url: origin });
  await until(() => cdp.evaluate(`location.origin === ${JSON.stringify(origin)} && document.readyState === 'complete'`),
    'Fixture did not load.');
  await cdp.evaluate(`(async () => {
    window.bindShortcuts = (await import('/shortcuts.js')).bindShortcuts;
    window.workspace = document.querySelector('#workspace');
    window.calls = [];
    window.events = [];
    window.submits = 0;
    window.activations = [];
    window.focusouts = [];
    document.addEventListener('submit', () => { submits++; });
    document.addEventListener('click', event => activations.push(event.composedPath()[0].id));
    workspace.addEventListener('focusout', event => focusouts.push({
      target: event.target.id, related: event.relatedTarget?.id ?? null, trusted: event.isTrusted,
    }));
    window.commands = {
      delete: event => calls.push(['delete', event.defaultPrevented]),
      selectAll: event => calls.push(['selectAll', event.defaultPrevented]),
      undo: event => calls.push(['undo', event.defaultPrevented]),
      redo: event => calls.push(['redo', event.defaultPrevented]),
      openSearch: event => calls.push(['openSearch', event.defaultPrevented]),
      run: event => calls.push(['run', event.defaultPrevented]),
    };
    window.binding = bindShortcuts({container: workspace, commands});
    document.addEventListener('keydown', event => events.push({
      key: event.key, prevented: event.defaultPrevented, repeat: event.repeat, trusted: event.isTrusted,
      composing: event.isComposing, keyCode: event.keyCode,
    }));
    document.querySelector('#shadow').attachShadow({mode: 'open'}).innerHTML =
      '<input value="Shadow draft"><button id="shadowControl" type="button">Shadow control</button>'
      + '<button id="shadowPeer" type="button">Another shadow control</button>';
  })()`);
  await cdp.call('Page.bringToFront');
  await until(() => cdp.evaluate('document.hasFocus()'), 'The fixture page did not acquire browser focus.');
});

async function focus(selector, shadowHost) {
  const root = shadowHost ? `document.querySelector(${JSON.stringify(shadowHost)}).shadowRoot` : 'document';
  await cdp.evaluate(`${root}.querySelector(${JSON.stringify(selector)}).focus()`);
  assert.equal(await cdp.evaluate(`${root}.activeElement === ${root}.querySelector(${JSON.stringify(selector)})`),
    true, `${selector} owns focus`);
  if (shadowHost) {
    assert.equal(await cdp.evaluate(`document.activeElement === document.querySelector(${JSON.stringify(shadowHost)})`), true);
  }
}

async function down(key, modifiers = 0, autoRepeat = false) {
  const codes = { Enter: 13, Delete: 46, Backspace: 8, Escape: 27 };
  await cdp.call('Input.dispatchKeyEvent', {
    type: 'keyDown', key, modifiers, autoRepeat,
    code: key.length === 1 ? `Key${key.toUpperCase()}` : key,
    windowsVirtualKeyCode: codes[key] || key.toUpperCase().charCodeAt(0),
    ...(key === 'Enter' ? { text: '\r' } : {}),
  });
}

async function key(key, modifiers = 0) {
  await down(key, modifiers);
  await cdp.call('Input.dispatchKeyEvent', { type: 'keyUp', key, modifiers });
}

const names = () => cdp.evaluate('calls.map(call => call[0])');
const nativeMod = process.platform === 'darwin' ? 4 : 2;

// Lifecycle injection fences otherwise eligible, real keys with no IME flags.
const compositionKeys = [['Delete', 0], ['Backspace', 0]];
for (const modifier of [2, 4]) {
  compositionKeys.push(['Enter', modifier], ['z', modifier], ['k', modifier],
    ['a', modifier], ['Z', modifier | 8], ['y', modifier]);
}

async function assertCompositionFence() {
  const offset = await cdp.evaluate('events.length');
  const focused = await cdp.evaluate('[document.activeElement.id, document.activeElement.shadowRoot?.activeElement?.id ?? null]');
  for (const [value, modifiers] of compositionKeys) await key(value, modifiers);
  assert.deepEqual(await names(), [], 'No supplied workspace handler runs during composition.');
  assert.deepEqual(await cdp.evaluate(`events.slice(${offset}).map(event =>
    [event.key, event.trusted, event.prevented, event.composing, event.keyCode === 229])`),
  compositionKeys.map(([value]) => [value, true, false, false, false]),
  'Every real key reaches the document observer uncanceled and without a per-event IME flag.');
  assert.deepEqual(await cdp.evaluate('[document.activeElement.id, document.activeElement.shadowRoot?.activeElement?.id ?? null]'),
    focused, 'The nonediting control retains focus.');
}

async function assertNoShortcutEffects(networkBefore, expectedCalls = []) {
  assert.deepEqual(await names(), expectedCalls);
  assert.equal(await cdp.evaluate('submits'), 0, 'Focus/lifecycle recovery submits no form.');
  assert.deepEqual(networkRequests, networkBefore, 'No fetch, save or submission request is issued.');
}

// Non-native editors deliberately leave defaults untouched. Their own Delete /
// Backspace handling changes a draft; the document observer checks cancellation
// after the workspace binding has had its opportunity to handle the same keys.
async function mountRoleEditors(kind = 'self') {
  await cdp.evaluate(`(() => {
    binding.destroy();
    window.roleCounts = {};
    window.roleEditors = {};
    window.roleTargets = {};
    window.roleBindings = {};
    window.editorKeys = [];
    for (const mount of ['workspace', 'other']) {
      const container = document.getElementById(mount);
      const counts = roleCounts[mount] = {delete: 0, run: 0, other: 0};
      const other = () => { counts.other++; };
      roleBindings[mount] = bindShortcuts({container, commands: {
        delete: () => { counts.delete++; }, run: () => { counts.run++; },
        selectAll: other, undo: other, redo: other, openSearch: other,
      }});
      let parent = container;
      if (${JSON.stringify(kind)} === 'shadow') {
        const host = document.createElement('div');
        container.append(host);
        parent = host.attachShadow({mode: 'open'});
      }
      const editor = roleEditors[mount] = document.createElement('div');
      editor.tabIndex = 0;
      editor.setAttribute('role', ' textbox ');
      editor.dataset.draft = 'Custom draft';
      editor.textContent = 'Custom role editor';
      parent.append(editor);
      let target = editor;
      if (${JSON.stringify(kind)} !== 'self') {
        target = document.createElement('span');
        target.tabIndex = 0;
        target.textContent = 'Focusable descendant';
        editor.append(target);
      }
      roleTargets[mount] = target;
      editor.addEventListener('keydown', event => {
        editorKeys.push({mount, key: event.key, trusted: event.isTrusted});
        if (event.key === 'Delete' || event.key === 'Backspace') {
          editor.dataset.draft = editor.dataset.draft.slice(0, -1);
        }
      });
    }
  })()`);
}

async function focusRoleEditor(mount) {
  assert.equal(await cdp.evaluate(`(() => {
    const target = roleTargets[${JSON.stringify(mount)}];
    target.focus();
    return target.getRootNode().activeElement === target;
  })()`), true, `${mount} custom editor has focus`);
}

for (const kind of ['self', 'descendant', 'shadow']) {
  test(`tokenized editing roles retain real keys on ${kind} paths in two mounts`, async () => {
    await mountRoleEditors(kind);
    const roles = [
      ' textbox ', 'unknown-role textbox', '\ttextbox\n',
      'unknown-role\tsearchbox\nbutton', '\rcombobox\f', ' spinbutton ',
      'button textbox',
    ];
    const keys = [['Delete', 0], ['Backspace', 0]];
    for (const modifier of [2, 4]) {
      keys.push(['a', modifier], ['z', modifier], ['Z', modifier | 8],
        ['y', modifier], ['k', modifier], ['Enter', modifier]);
    }
    for (const mount of ['workspace', 'other']) {
      for (const role of roles) {
        await cdp.evaluate(`roleEditors[${JSON.stringify(mount)}].setAttribute('role', ${JSON.stringify(role)});
          roleEditors[${JSON.stringify(mount)}].dataset.draft = 'Custom draft';
          events.length = 0; editorKeys.length = 0;`);
        await focusRoleEditor(mount);
        for (const [value, modifiers] of keys) await key(value, modifiers);
        const context = `${mount}, ${kind}, role ${JSON.stringify(role)}`;
        assert.deepEqual(await cdp.evaluate('roleCounts'), {
          workspace: {delete: 0, run: 0, other: 0}, other: {delete: 0, run: 0, other: 0},
        }, context);
        assert.deepEqual(await cdp.evaluate('events.map(event => [event.key, event.trusted, event.prevented])'),
          keys.map(([value]) => [value, true, false]), context);
        assert.deepEqual(await cdp.evaluate('editorKeys'),
          keys.map(([value]) => ({mount, key: value, trusted: true})), context);
        assert.equal(await cdp.evaluate(`roleEditors[${JSON.stringify(mount)}].dataset.draft`),
          'Custom dra', `The custom editor handles deletion: ${context}`);
      }
    }
  });
}

test('current roles permit commands after editing tokens are replaced or removed', async () => {
  await mountRoleEditors('descendant');
  for (const mount of ['workspace', 'other']) {
    await focusRoleEditor(mount);
    await key('Delete');
    assert.deepEqual(await cdp.evaluate(`roleCounts[${JSON.stringify(mount)}]`), {delete: 0, run: 0, other: 0});
    // Include non-ASCII whitespace to distinguish ASCII token boundaries.
    for (const role of ['button', null, 'textbox-extra', 'searchboxish',
      'combobox-extra spinbuttonish', 'unknown-role', 'textbox\u00a0button']) {
      await cdp.evaluate(`(() => {
        const editor = roleEditors[${JSON.stringify(mount)}];
        ${role === null ? "editor.removeAttribute('role')" : `editor.setAttribute('role', ${JSON.stringify(role)})`};
        events.length = 0;
      })()`);
      const previous = await cdp.evaluate(`({...roleCounts[${JSON.stringify(mount)}]})`);
      await key('Delete');
      await key('Enter', nativeMod);
      await key('a', nativeMod);
      assert.deepEqual(await cdp.evaluate(`roleCounts[${JSON.stringify(mount)}]`), {
        delete: previous.delete + 1, run: previous.run + 1, other: previous.other + 1,
      }, `Exactly one dispatch per command for role ${JSON.stringify(role)}`);
      assert.deepEqual(await cdp.evaluate('events.map(event => event.prevented)'), [true, true, true]);
    }
  }
  assert.deepEqual(await cdp.evaluate('roleCounts'), {
    workspace: {delete: 7, run: 7, other: 7}, other: {delete: 7, run: 7, other: 7},
  }, 'Each mount dispatches only its own commands.');
});

test('tokenized editor protection survives repeats, teardown and reattachment', async () => {
  await mountRoleEditors('shadow');
  await focusRoleEditor('workspace');
  await down('Delete');
  await down('Delete', 0, true);
  await cdp.call('Input.dispatchKeyEvent', {type: 'keyUp', key: 'Delete'});
  await key('Enter', nativeMod);
  assert.deepEqual(await cdp.evaluate('events.map(event => [event.repeat, event.prevented])'),
    [[false, false], [true, false], [false, false]]);
  assert.equal(await cdp.evaluate('roleEditors.workspace.dataset.draft'), 'Custom dra');
  await cdp.evaluate('workspace.remove(); document.body.append(workspace); events.length = 0;');
  await focusRoleEditor('workspace');
  await key('Delete');
  await key('Enter', nativeMod);
  assert.deepEqual(await cdp.evaluate('events.map(event => event.prevented)'), [false, false]);
  assert.deepEqual(await cdp.evaluate('roleCounts.workspace'), {delete: 0, run: 0, other: 0});
  await cdp.evaluate(`roleBindings.workspace.destroy(); roleBindings.workspace.destroy();
    roleEditors.workspace.removeAttribute('role'); events.length = 0;`);
  await key('Delete');
  await key('Enter', nativeMod);
  assert.deepEqual(await cdp.evaluate('roleCounts.workspace'), {delete: 0, run: 0, other: 0});
  assert.deepEqual(await cdp.evaluate('events.map(event => event.prevented)'), [false, false]);
  await cdp.evaluate(`roleBindings.workspace = bindShortcuts({container: workspace, commands});`);
  await key('Delete');
  await key('Enter', nativeMod);
  assert.deepEqual(await names(), ['delete', 'run'], 'Rebinding dispatches each eligible command once.');
  await focusRoleEditor('other');
  await key('Delete');
  await key('Enter', nativeMod);
  assert.deepEqual(await cdp.evaluate('roleCounts.other'), {delete: 0, run: 0, other: 0});
});

test('real focused key events dispatch the documented commands for Control and Meta', async () => {
  await focus('#canvas');
  await key('Delete');
  await key('Backspace');
  for (const modifier of [2, 4]) {
    await key('a', modifier);
    await key('z', modifier);
    await key('Z', modifier | 8);
    await key('y', modifier);
    await key('k', modifier);
    await key('Enter', modifier);
  }
  assert.deepEqual(await names(), [
    'delete', 'delete',
    'selectAll', 'undo', 'redo', 'redo', 'openSearch', 'run',
    'selectAll', 'undo', 'redo', 'redo', 'openSearch', 'run',
  ]);
  assert.equal(await cdp.evaluate('calls.every(call => call[1])'), true, 'Defaults are canceled before handlers run.');
  assert.equal(await cdp.evaluate('events.every(event => event.trusted && event.prevented)'), true);
  await focus('#workspace');
  await key('Delete');
  assert.equal((await names()).at(-1), 'delete', 'The container itself can own focus.');
});

test('native text edits, selection and undo remain native and never Run', async () => {
  for (const selector of ['#input', '#textarea']) {
    await focus(selector);
    const original = await cdp.evaluate(`document.querySelector('${selector}').value`);
    await key('a', nativeMod);
    assert.deepEqual(await cdp.evaluate(`(() => {
      const field = document.querySelector('${selector}');
      return [field.selectionStart, field.selectionEnd];
    })()`), [0, original.length]);
    await cdp.call('Input.insertText', { text: 'Revised draft' });
    await key('z', nativeMod);
    assert.equal(await cdp.evaluate(`document.querySelector('${selector}').value`), original);
    await key('a', nativeMod);
    await key('Backspace');
    assert.equal(await cdp.evaluate(`document.querySelector('${selector}').value`), '');
    await key('Enter', nativeMod);
    await key('Enter');
  }
  assert.deepEqual(await names(), []);
  assert.equal(await cdp.evaluate('events.every(event => event.trusted && !event.prevented)'), true);
});

test('editable elements, inherited editable content, roles and open shadow editors keep shortcuts', async () => {
  for (const selector of ['#input', '#textarea', '#select', '#editable', '#plainEditor', '#customEditor', '#shadow']) {
    if (selector === '#shadow') {
      await cdp.evaluate(`document.querySelector('#shadow').shadowRoot.querySelector('input').focus()`);
    } else await focus(selector);
    for (const [value, modifiers] of [['Delete', 0], ['a', nativeMod], ['z', nativeMod],
      ['Z', nativeMod | 8], ['k', nativeMod], ['Enter', nativeMod]]) {
      await key(value, modifiers);
    }
  }
  // A nested target must not bypass the contenteditable ancestor's protection.
  assert.equal(await cdp.evaluate(`(() => {
    const child = document.querySelector('#editableChild');
    const event = new KeyboardEvent('keydown', {key: 'Enter', ctrlKey: true, bubbles: true, cancelable: true});
    child.dispatchEvent(event);
    return event.defaultPrevented;
  })()`), false);
  assert.deepEqual(await names(), []);
  assert.equal(await cdp.evaluate('events.every(event => !event.prevented)'), true);
});

test('outside focus and another mounted workspace do not dispatch to this workspace', async () => {
  await cdp.evaluate(`window.otherCalls = [];
    window.otherBinding = bindShortcuts({container: document.querySelector('#other'),
      commands: {run: () => otherCalls.push('run')}});`);
  for (const selector of ['#outside', '#outsideInput']) {
    await focus(selector);
    await key('Delete');
    await key('a', nativeMod);
    await key('z', nativeMod);
    await key('k', nativeMod);
    await key('Enter', nativeMod);
  }
  assert.deepEqual(await names(), []);
  assert.equal(await cdp.evaluate('events.every(event => !event.prevented)'), true);
  await focus('#other');
  await key('Enter', nativeMod);
  assert.deepEqual(await cdp.evaluate('otherCalls'), ['run']);
  assert.deepEqual(await names(), []);
});

test('omitted handlers, ordinary Enter and extra modifiers are not consumed', async () => {
  await cdp.evaluate(`binding.destroy(); binding = bindShortcuts({container: workspace, commands: {run: commands.run}});`);
  await focus('#canvas');
  for (const [value, modifiers] of [
    ['Delete', 0], ['Backspace', 0], ['a', nativeMod], ['z', nativeMod],
    ['y', nativeMod], ['k', nativeMod], ['f', nativeMod], ['Escape', 0],
    ['Enter', 0], ['Enter', 8], ['Enter', nativeMod | 8],
    ['Enter', nativeMod | 1], ['Enter', 6],
  ]) await key(value, modifiers);
  assert.deepEqual(await names(), []);
  assert.equal(await cdp.evaluate('events.every(event => !event.prevented)'), true);
  await key('Enter', nativeMod);
  assert.deepEqual(await names(), ['run']);
});

test('held command keys are consumed once per press, including Run and Delete', async () => {
  await focus('#canvas');
  for (const [value, modifiers] of [
    ['Delete', 0], ['a', nativeMod], ['z', nativeMod],
    ['Z', nativeMod | 8], ['k', nativeMod], ['Enter', nativeMod],
  ]) {
    await down(value, modifiers);
    await down(value, modifiers, true);
    await down(value, modifiers, true);
    await cdp.call('Input.dispatchKeyEvent', {type: 'keyUp', key: value, modifiers});
  }
  assert.deepEqual(await names(), ['delete', 'selectAll', 'undo', 'redo', 'openSearch', 'run']);
  assert.equal(await cdp.evaluate('events.filter(event => event.repeat).length'), 12);
  assert.equal(await cdp.evaluate('events.every(event => event.trusted && event.prevented)'), true);
  await key('Enter', nativeMod);
  assert.deepEqual(await names(), ['delete', 'selectAll', 'undo', 'redo', 'openSearch', 'run', 'run']);
});

test('composition signals and legacy IME keys inhibit commands until composition ends', async () => {
  await focus('#canvas');
  // Lifecycle signals are injected; the intervening key events still use real CDP input.
  await cdp.evaluate(`workspace.dispatchEvent(new CompositionEvent('compositionstart', {bubbles: true}))`);
  await key('Delete');
  await key('Enter', nativeMod);
  await key('k', nativeMod);
  await cdp.evaluate(`workspace.dispatchEvent(new CompositionEvent('compositionend', {bubbles: true}))`);
  assert.deepEqual(await cdp.evaluate(`[
    new KeyboardEvent('keydown', {key: 'Enter', ctrlKey: true, isComposing: true, bubbles: true, cancelable: true}),
    new KeyboardEvent('keydown', {key: 'Enter', ctrlKey: true, keyCode: 229, bubbles: true, cancelable: true}),
  ].map(event => { workspace.dispatchEvent(event); return event.defaultPrevented; })`), [false, false]);
  assert.deepEqual(await names(), []);
  assert.equal(await cdp.evaluate('events.every(event => !event.prevented)'), true);
  await key('Enter', nativeMod);
  assert.deepEqual(await names(), ['run']);
  // Leaving a composing surface cannot strand the workspace in composition mode.
  await cdp.evaluate(`workspace.dispatchEvent(new CompositionEvent('compositionstart', {bubbles: true}))`);
  await focus('#outside');
  await focus('#canvas');
  await key('Enter', nativeMod);
  assert.deepEqual(await names(), ['run', 'run']);
});

test('composition survives real internal focus transfers through light DOM and an open shadow root', async () => {
  const networkBefore = networkRequests.slice();
  await focus('#canvas');
  // Only lifecycle events are injected; focus transitions and keys are Chromium behavior.
  await cdp.evaluate(`document.querySelector('#canvas').dispatchEvent(
    new CompositionEvent('compositionstart', {bubbles: true, composed: true}))`);
  await focus('#control');
  await assertCompositionFence();
  const clicksBefore = await cdp.evaluate('activations.length');
  await key('Enter');
  assert.equal(await cdp.evaluate('activations.length'), clicksBefore + 1,
    'The composition guard leaves native button activation intact.');
  assert.equal(await cdp.evaluate('activations.at(-1)'), 'control');
  await focus('#shadowControl', '#shadow');
  await assertCompositionFence();
  await focus('#shadowPeer', '#shadow');
  await assertCompositionFence();
  await focus('#canvas');
  await assertCompositionFence();
  assert.deepEqual(await cdp.evaluate('focusouts'), [
    {target: 'canvas', related: 'control', trusted: true},
    {target: 'control', related: 'shadow', trusted: true},
    {target: 'shadow', related: 'canvas', trusted: true},
  ], 'Shadow retargeting does not masquerade as leaving the workspace.');
  await assertNoShortcutEffects(networkBefore);
  await focus('#shadowControl', '#shadow');
  await cdp.evaluate(`document.querySelector('#shadow').shadowRoot.querySelector('#shadowControl').dispatchEvent(
    new CompositionEvent('compositionend', {bubbles: true, composed: true}))`);
  await assertNoShortcutEffects(networkBefore);
  await key('Enter', nativeMod);
  await assertNoShortcutEffects(networkBefore, ['run']);
  assert.equal(await cdp.evaluate('events.at(-1).prevented'), true);
});

test('missing compositionend recovers only after focus leaves the entire workspace', async () => {
  const networkBefore = networkRequests.slice();
  await focus('#canvas');
  await cdp.evaluate(`workspace.dispatchEvent(new CompositionEvent('compositionstart', {bubbles: true}))`);
  await focus('#control');
  await assertCompositionFence();
  await focus('#outside');
  assert.deepEqual(await cdp.evaluate('focusouts.at(-1)'),
    {target: 'control', related: 'outside', trusted: true});
  await assertNoShortcutEffects(networkBefore);
  await focus('#canvas');
  await assertNoShortcutEffects(networkBefore);
  await key('Enter', nativeMod);
  await assertNoShortcutEffects(networkBefore, ['run']);
  assert.equal(await cdp.evaluate('events.at(-1).prevented'), true);
});

test('null relatedTarget defers recovery to actual focus after the transition', async () => {
  const networkBefore = networkRequests.slice();
  await focus('#canvas');
  await cdp.evaluate(`workspace.dispatchEvent(new CompositionEvent('compositionstart', {bubbles: true}));
    document.querySelector('#canvas').blur();
    document.querySelector('#shadow').shadowRoot.querySelector('#shadowControl').focus();
    new Promise(resolve => setTimeout(resolve, 0));`);
  assert.deepEqual(await cdp.evaluate('focusouts'), [{target: 'canvas', related: null, trusted: true}],
    'Chromium blur emits a real focusout with null relatedTarget.');
  assert.equal(await cdp.evaluate(`document.activeElement.id`), 'shadow');
  assert.equal(await cdp.evaluate(`document.activeElement.shadowRoot.activeElement.id`), 'shadowControl');
  await assertCompositionFence();
  await cdp.evaluate(`document.querySelector('#shadow').shadowRoot.querySelector('#shadowControl').blur();
    document.querySelector('#outside').focus();
    new Promise(resolve => setTimeout(resolve, 0));`);
  assert.deepEqual(await cdp.evaluate('focusouts.at(-1)'),
    {target: 'shadow', related: null, trusted: true});
  assert.equal(await cdp.evaluate('document.activeElement.id'), 'outside');
  await assertNoShortcutEffects(networkBefore);
  await focus('#canvas');
  await key('Enter', nativeMod);
  await assertNoShortcutEffects(networkBefore, ['run']);
  assert.equal(await cdp.evaluate('events.at(-1).prevented'), true);
});

test('composition state belongs to each binding independently', async () => {
  const networkBefore = networkRequests.slice();
  await cdp.evaluate(`window.otherCalls = [];
    window.otherBinding = bindShortcuts({container: document.querySelector('#other'), commands: {
      delete: () => otherCalls.push('delete'), run: () => otherCalls.push('run'),
    }});`);
  await focus('#other');
  // Start the other workspace's lifecycle without a focusout that could clear it.
  await cdp.evaluate(`workspace.dispatchEvent(new CompositionEvent('compositionstart', {bubbles: true}))`);
  await key('Enter', nativeMod);
  assert.deepEqual(await cdp.evaluate('otherCalls'), ['run']);
  await focus('#canvas');
  await assertCompositionFence();
  await focus('#control');
  await assertCompositionFence();
  await cdp.evaluate(`workspace.dispatchEvent(new CompositionEvent('compositionend', {bubbles: true}));
    document.querySelector('#other').dispatchEvent(new CompositionEvent('compositionstart', {bubbles: true}));`);
  await key('Enter', nativeMod);
  await assertNoShortcutEffects(networkBefore, ['run']);
  await focus('#other');
  const offset = await cdp.evaluate('events.length');
  await key('Delete');
  await key('Enter', nativeMod);
  assert.deepEqual(await cdp.evaluate('otherCalls'), ['run']);
  assert.deepEqual(await cdp.evaluate(`events.slice(${offset}).map(event => [event.key, event.prevented])`),
    [['Delete', false], ['Enter', false]]);
  await cdp.evaluate(`document.querySelector('#other').dispatchEvent(new CompositionEvent('compositionend', {bubbles: true}))`);
  await key('Enter', nativeMod);
  assert.deepEqual(await cdp.evaluate('otherCalls'), ['run', 'run']);
  await assertNoShortcutEffects(networkBefore, ['run']);
});

test('already consumed events and nested bindings issue at most one command', async () => {
  await cdp.evaluate(`document.querySelector('#canvas').addEventListener('keydown', event => event.preventDefault(), {once: true});`);
  await focus('#canvas');
  await key('Enter', nativeMod);
  assert.deepEqual(await names(), []);
  await cdp.evaluate(`window.nestedCalls = [];
    window.nestedBinding = bindShortcuts({container: document.querySelector('#canvas'),
      commands: {run: () => nestedCalls.push('run')}});`);
  await key('Enter', nativeMod);
  assert.deepEqual(await cdp.evaluate('nestedCalls'), ['run']);
  assert.deepEqual(await names(), []);
  assert.equal(await cdp.evaluate('events.length'), 2, 'Events still bubble to observers.');
  await cdp.evaluate('nestedBinding.destroy()');
  await key('Enter', nativeMod);
  assert.deepEqual(await names(), ['run']);
});

test('destroy is idempotent, removes composition listeners and permits a clean remount', async () => {
  const networkBefore = networkRequests.slice();
  await focus('#canvas');
  await cdp.evaluate(`workspace.dispatchEvent(new CompositionEvent('compositionstart', {bubbles: true}));
    binding.destroy(); binding.destroy(); workspace.remove(); document.body.append(workspace);`);
  await focus('#control');
  await key('Delete');
  await key('Enter', nativeMod);
  await assertNoShortcutEffects(networkBefore);
  assert.equal(await cdp.evaluate('events.every(event => !event.prevented)'), true);
  await cdp.evaluate(`binding = bindShortcuts({container: workspace, commands});
    workspace.dispatchEvent(new CompositionEvent('compositionstart', {bubbles: true}));
    binding.destroy();
    binding = bindShortcuts({container: workspace, commands});`);
  await key('Enter', nativeMod);
  assert.deepEqual(await names(), ['run']);
  assert.equal(await cdp.evaluate(`(() => {
    workspace.remove();
    const event = new KeyboardEvent('keydown', {key: 'Delete', bubbles: true, cancelable: true});
    workspace.dispatchEvent(event);
    return event.defaultPrevented;
  })()`), false, 'Detached roots are inactive.');
  assert.deepEqual(await names(), ['run']);
  await cdp.evaluate('document.body.append(workspace)');
  await focus('#canvas');
  await key('Delete');
  assert.deepEqual(await names(), ['run', 'delete']);
  await assertNoShortcutEffects(networkBefore, ['run', 'delete']);
});

test('only own supplied functions are captured and invalid bindings fail before listening', async () => {
  assert.deepEqual(await cdp.evaluate(`(() => {
    const failures = [];
    for (const options of [
      {container: document, commands}, {container: workspace, commands: null},
      {container: workspace, commands: {run: true}},
      {container: workspace, commands: {run: commands.run, typo: () => {}}},
    ]) {
      try { bindShortcuts(options); failures.push(false); }
      catch (error) { failures.push(error instanceof TypeError); }
    }
    binding.destroy();
    window.supplied = Object.create({run: commands.run});
    supplied.delete = commands.delete;
    binding = bindShortcuts({container: workspace, commands: supplied});
    supplied.delete = () => calls.push(['replacement']);
    return failures;
  })()`), [true, true, true, true]);
  await focus('#canvas');
  await key('Enter', nativeMod);
  assert.deepEqual(await names(), [], 'Inherited run is not supplied authority.');
  assert.equal(await cdp.evaluate('events.at(-1).prevented'), false);
  await key('Delete');
  assert.deepEqual(await names(), ['delete'], 'Handlers are captured at bind time.');
});
