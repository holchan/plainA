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
    const { createTextView, createOutputView } = await import(${JSON.stringify(installedAssets ? './components.js' : moduleURL)});
    window.host = {
      draft: {text: 'Summarize the release notes.', revision: 'r1'},
      revision: 1, calls: [], clears: [], receipts: [], editFails: false, clearFails: false,
      readFails: false,
      edit(text) { this.draft = {text, revision: 'r' + ++this.revision}; },
    };
    window.actions = [
      {id: 'send', label: 'Send now', supported: true},
      {id: 'queue', label: 'Queue', supported: true},
      {id: 'steer', label: 'Steer', supported: false, reason: 'Recipient does not support steering.'},
    ];
    window.makeView = (settings = {}) => createTextView({
      readDraft: () => { if (host.readFails) throw Error('Read failed'); return host.draft; },
      editDraft: text => { if (host.editFails) throw Error('Edit failed'); host.edit(text); },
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
    window.output = createOutputView({maxLength: 100});
    document.querySelector('main').append(view.element, output.element);
    window.editorNode = view.element.querySelector('textarea');
    window.previewNode = view.element.querySelector('pre');
    window.playNode = view.element.querySelector('button');
    window.optionNode = view.element.querySelector('[aria-label="Play options"]');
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

async function key(key, modifiers = 0) {
  const codes = { Enter: 13, Tab: 9, Escape: 27, ArrowDown: 40, ArrowUp: 38, Home: 36, End: 35, a: 65, z: 90 };
  await cdp.call('Input.dispatchKeyEvent', { type: 'keyDown', key, code: key.length === 1 ? `Key${key.toUpperCase()}` : key,
    windowsVirtualKeyCode: codes[key], modifiers, ...(key === 'Enter' ? {text: '\r'} : {}) });
  await cdp.call('Input.dispatchKeyEvent', { type: 'keyUp', key, modifiers });
}

async function replaceDraft(text) {
  await click('textarea');
  await key('a', process.platform === 'darwin' ? 4 : 2);
  await cdp.call('Input.insertText', { text });
}

async function settle(index, result) {
  await cdp.evaluate(`host.receipts[${index}].resolve(${JSON.stringify(result)})`);
  await until(() => cdp.evaluate(`!view.element.querySelector('[role="status"]').textContent.includes('Awaiting')`), 'Submission did not settle.');
}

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

test('plain/raw output and preview treat hostile markup literally, bound retained output and preserve stable elements', async () => {
  const hostile = '<img src=x onerror="window.executed=true">\n<script>window.executed=true</script>';
  await replaceDraft(hostile);
  await click('summary');
  await cdp.evaluate(`output.setOutput({plain: ${JSON.stringify(hostile)}, raw:'{"status":"partial"}'}); window.outputPre = output.element.querySelector('pre');`);
  assert.deepEqual(await cdp.evaluate(`[previewNode.textContent, outputPre.textContent, document.querySelectorAll('img,script').length, Boolean(window.executed), host.calls.length]`), [
    hostile, hostile, 0, false, 0,
  ]);
  await click('.plaina-output-view button:last-child');
  assert.equal(await cdp.evaluate('outputPre.textContent'), '{"status":"partial"}');
  await cdp.evaluate(`output.setOutput({plain:'Done', raw:'x'.repeat(1000)});`);
  assert.deepEqual(await cdp.evaluate(`[outputPre === output.element.querySelector('pre'), outputPre.textContent.length,
    output.element.querySelector('[role="status"]').textContent.includes('first 100 characters')]`), [true, 100, true]);
  await assert.rejects(cdp.evaluate(`output.setOutput({plain:'invalid', raw:{}})`), /plain and raw strings/);
  assert.equal(await cdp.evaluate('outputPre.textContent.length'), 100, 'Invalid update does not destroy previous output.');
  await click('.plaina-output-view button:first-child');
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
