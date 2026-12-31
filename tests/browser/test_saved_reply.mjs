import assert from 'node:assert/strict';
import { after, before, beforeEach, test } from 'node:test';
import { createServer } from 'node:http';
import { spawn } from 'node:child_process';
import { access, mkdtemp, readFile, rm, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { once } from 'node:events';
import { fileURLToPath } from 'node:url';

const assets = process.env.PLAINA_SAVED_REPLY_ASSETS
  || fileURLToPath(new URL('../../src/plaina/web/', import.meta.url));
const evidence = process.env.PLAINA_SAVED_REPLY_EVIDENCE || tmpdir();
const fixture = process.env.PLAINA_SAVED_REPLY_FIXTURE
  ? JSON.parse(await readFile(process.env.PLAINA_SAVED_REPLY_FIXTURE, 'utf8'))
  : ['old', 'new'].map((revision, index) => ({
    reply_id: 'reading-' + revision, caption: 'Reading revision ' + (index + 1),
    choices: ['A', 'B'].map(label => ({ label, text: 'Revision ' + (index + 1) + ': ' + label,
      capture: { workspace: 'readings', object: 'capture-' + revision + '-' + label } })),
  }));
let server, browser, exited, profile, origin, socket;
let sequence = 0;
const pending = new Map();
const errors = [];
const requests = [];
const selections = [];
const protocol = [];

async function until(check, message) {
  const deadline = Date.now() + 8000;
  while (Date.now() < deadline) {
    const result = await check();
    if (result) return result;
    await new Promise(resolve => setTimeout(resolve, 25));
  }
  throw Error(message);
}

function call(method, params = {}) {
  const id = ++sequence;
  protocol.push({ direction: 'sent', at: Date.now(), id, method });
  return new Promise((resolve, reject) => {
    const timer = setTimeout(() => {
      pending.delete(id);
      reject(Error('CDP timeout: ' + method));
    }, 8000);
    pending.set(id, { resolve, reject, timer });
    socket.send(JSON.stringify({ id, method, params }));
  });
}

async function evaluate(expression) {
  const response = await call('Runtime.evaluate', { expression, awaitPromise: true, returnByValue: true });
  assert.equal(response.exceptionDetails, undefined, JSON.stringify(response.exceptionDetails));
  return response.result.value;
}

async function inPage(operation, ...values) {
  const context = await call('Runtime.evaluate', { expression: 'globalThis' });
  assert.equal(context.exceptionDetails, undefined, JSON.stringify(context.exceptionDetails));
  const response = await call('Runtime.callFunctionOn', {
    objectId: context.result.objectId, functionDeclaration: operation.toString(),
    arguments: values.map(value => ({ value })), awaitPromise: true, returnByValue: true,
  });
  assert.equal(response.exceptionDetails, undefined, JSON.stringify(response.exceptionDetails));
  return response.result.value;
}

async function executable() {
  const candidates = process.env.PLAINA_BROWSER ? [process.env.PLAINA_BROWSER] : [
    'C:/Program Files/Google/Chrome/Application/chrome.exe',
    '/usr/bin/chromium', '/usr/bin/google-chrome',
    '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome',
  ];
  for (const candidate of candidates) {
    try { await access(candidate); return candidate; } catch (error) {
      if (error.code !== 'ENOENT') throw error;
    }
  }
  throw Error('Chrome prerequisite missing. Set PLAINA_BROWSER.');
}

before(async () => {
  const module = await readFile(join(assets, 'saved-reply.js'));
  const css = await readFile(join(assets, 'saved-reply.css'));
  server = createServer((request, response) => {
    if (request.url === '/saved-reply.js' || request.url === '/saved-reply.css') {
      response.setHeader('Content-Type', request.url.endsWith('.js') ? 'text/javascript' : 'text/css');
      response.end(request.url.endsWith('.js') ? module : css);
    } else if (request.url === '/') {
      response.setHeader('Content-Type', 'text/html');
      response.end('<!doctype html><meta charset="utf-8"><title>Saved reading consumer</title>'
        + '<link rel="stylesheet" href="/saved-reply.css"><main></main>');
    } else response.writeHead(404).end();
  });
  server.listen(0, '127.0.0.1');
  await once(server, 'listening');
  origin = 'http://127.0.0.1:' + server.address().port;
  profile = await mkdtemp(join(tmpdir(), 'plaina-saved-reply-chrome-'));
  browser = spawn(await executable(), [
    '--headless=new', '--no-first-run', '--no-default-browser-check',
    '--disable-background-networking', '--remote-debugging-address=127.0.0.1',
    '--remote-debugging-port=0', '--user-data-dir=' + profile, 'about:blank',
  ], { windowsHide: true, stdio: 'ignore' });
  exited = new Promise(resolve => {
    browser.once('exit', (code, signal) => resolve({ code, signal }));
    browser.once('error', error => resolve({ error }));
  });
  const port = await until(async () => {
    try {
      const text = await readFile(join(profile, 'DevToolsActivePort'), 'utf8');
      return /^\d+$/.test(text.split('\n')[0]) && text.split('\n')[0];
    } catch (error) {
      if (!['ENOENT', 'EBUSY'].includes(error.code)) throw error;
      return false;
    }
  }, 'Chrome did not publish its CDP port.');
  const pages = await (await fetch('http://127.0.0.1:' + port + '/json/list')).json();
  socket = new WebSocket(pages.find(page => page.type === 'page').webSocketDebuggerUrl);
  await once(socket, 'open');
  socket.addEventListener('message', event => {
    const message = JSON.parse(event.data);
    protocol.push({ direction: 'received', at: Date.now(), id: message.id, method: message.method });
    if (message.method === 'Runtime.exceptionThrown') errors.push(message.params.exceptionDetails);
    if (message.method === 'Network.requestWillBeSent') requests.push(message.params.request);
    const request = pending.get(message.id);
    if (!request) return;
    clearTimeout(request.timer);
    pending.delete(message.id);
    if (message.error) request.reject(Error(JSON.stringify(message.error)));
    else request.resolve(message.result);
  });
  socket.addEventListener('close', () => {
    for (const request of pending.values()) {
      clearTimeout(request.timer);
      request.reject(Error('Browser connection closed.'));
    }
    pending.clear();
  });
  await call('Page.enable');
  await call('Runtime.enable');
  await call('Network.enable');
  await until(() => evaluate("document.readyState === 'complete' && location.href === 'about:blank'"),
    'Chrome initial document did not become ready.');
});

after(async () => {
  try {
    if (socket?.readyState === WebSocket.OPEN) {
      await call('Browser.close').catch(error => {
        if (error.message !== 'Browser connection closed.') throw error;
      });
    }
  } finally {
    try {
      if (browser) {
        if (browser.pid && browser.exitCode === null && browser.signalCode === null) browser.kill();
        const outcome = await exited;
        if (outcome.error) throw outcome.error;
        assert.ok(outcome.code === 0 || outcome.signal === 'SIGTERM', JSON.stringify(outcome));
      }
    } finally {
      try {
        if (server) await new Promise((resolve, reject) => server.close(error => {
          if (error) reject(error);
          else resolve();
        }));
      } finally {
        try {
          if (profile) await rm(profile, { recursive: true, force: true, maxRetries: 10, retryDelay: 100 });
        } finally {
          await writeFile(join(evidence, 'saved-reply-protocol.json'), JSON.stringify(protocol, null, 2));
        }
      }
    }
  }
  assert.deepEqual(errors, [], 'No uncaught browser errors');
  assert.equal(requests.some(request => request.method !== 'GET'
    || !request.url.startsWith(origin + '/')), false, 'Views never dispatch or fetch captures');
  await writeFile(join(evidence, 'saved-reply-selections.json'), JSON.stringify(selections, null, 2));
});

beforeEach(async () => {
  await call('Emulation.setDeviceMetricsOverride', {
    width: 1280, height: 1200, deviceScaleFactor: 1, mobile: false,
  });
  await call('Page.navigate', { url: origin });
  await until(() => inPage(expectedOrigin => location.origin === expectedOrigin && document.readyState === 'complete', origin),
    'Consumer page did not load.');
  await evaluate(`(async () => {
    window.createSavedReplyView = (await import('/saved-reply.js')).createSavedReplyView;
  })()`);
  await inPage(readings => {
    window.replies = readings;
    window.calls = [];
    window.mount = (reply, onSelect = selection => calls.push(selection)) => {
      const view = createSavedReplyView({reply, onSelect});
      document.querySelector('main').append(view.element);
      return view;
    };
    window.views = replies.map(reply => mount(reply));
  }, fixture);
});

async function click(selector) {
  const point = await inPage(selector => {
    const target = document.querySelector(selector);
    target.scrollIntoView({block:'center'});
    const box = target.getBoundingClientRect();
    const point = {x:box.x + box.width / 2, y:box.y + box.height / 2};
    if (document.elementFromPoint(point.x, point.y) !== target) throw Error('Wrong hit target');
    return point;
  }, selector);
  await call('Input.dispatchMouseEvent', { type: 'mousePressed', ...point, button: 'left', clickCount: 1 });
  await call('Input.dispatchMouseEvent', { type: 'mouseReleased', ...point, button: 'left', clickCount: 1 });
}

async function key(name) {
  const codes = { Tab: 9, Enter: 13, ' ': 32 };
  const code = name === ' ' ? 'Space' : name;
  const text = name === 'Enter' ? '\r' : name === ' ' ? ' ' : undefined;
  await call('Input.dispatchKeyEvent', { type: 'keyDown', key: name, code,
    windowsVirtualKeyCode: codes[name], ...(text ? { text } : {}) });
  await call('Input.dispatchKeyEvent', { type: 'keyUp', key: name, code, windowsVirtualKeyCode: codes[name] });
}

for (const width of [1280, 430]) {
  test('adjacent B choices retain their enclosing reading at ' + width + 'px', async () => {
    await call('Emulation.setDeviceMetricsOverride', { width, height: 1200, deviceScaleFactor: 1, mobile: false });
    assert.deepEqual(await evaluate('[calls.length, ...views.map(view => view.element.querySelector("details").open)]'),
      [0, false, false]);
    await click('article:nth-child(1) summary');
    await click('article:nth-child(2) summary');
    assert.equal(await evaluate('calls.length'), 0, 'Revealing is not choosing');
    await click('article:nth-child(1) li:nth-child(2) button');
    await click('article:nth-child(2) li:nth-child(2) button');
    const actual = await evaluate('calls');
    assert.deepEqual(actual, [
      { reply_id: 'reading-old', label: 'B' }, { reply_id: 'reading-new', label: 'B' },
    ]);
    assert.notEqual(actual[0].reply_id, actual[1].reply_id, 'A global B lookup is the wrong target');
    selections.push(...actual);
    const geometry = await evaluate(`(() => {
      window.scrollTo(0,0);
      const controls = [...document.querySelectorAll('summary,button')].map(control => {
        const box = control.getBoundingClientRect();
        return {name:control.textContent, x:box.x, y:box.y, width:box.width, height:box.height,
          hit:document.elementFromPoint(box.x + box.width/2, box.y + box.height/2) === control};
      });
      const articles = [...document.querySelectorAll('article')].map(article => {
        const box = article.getBoundingClientRect();
        return {top:box.top,bottom:box.bottom};
      });
      return {width:innerWidth, overflow:document.documentElement.scrollWidth > innerWidth, controls, articles};
    })()`);
    assert.equal(geometry.overflow, false);
    assert.ok(geometry.articles[0].bottom < geometry.articles[1].top, 'Readings do not overlap');
    for (const control of geometry.controls) {
      assert.ok(control.height >= 44 && control.width >= 44, JSON.stringify(control));
      assert.ok(control.x >= 0 && control.x + control.width <= width && control.hit, JSON.stringify(control));
    }
    assert.deepEqual(await evaluate('[document.querySelectorAll("img,script,iframe,svg").length, window.injected === true]'),
      [0, false], 'Reading text is never HTML');
    const screenshot = await call('Page.captureScreenshot', { format: 'png', captureBeyondViewport: true });
    await writeFile(join(evidence, 'saved-reply-' + width + '.png'), Buffer.from(screenshot.data, 'base64'));
    await writeFile(join(evidence, 'saved-reply-' + width + '-geometry.json'), JSON.stringify(geometry, null, 2));
    const tree = await call('Accessibility.getFullAXTree');
    for (const caption of fixture.map(reply => reply.caption)) {
      assert.ok(tree.nodes.some(node => node.role?.value === 'article' && node.name?.value === caption));
    }
    assert.equal(tree.nodes.filter(node => node.role?.value === 'button' && node.name?.value === 'Choose B').length, 2);
  });
}

test('native Tab, Enter and Space choose B without opening or submitting other readings', async () => {
  await key('Tab');
  assert.equal(await evaluate('document.activeElement.tagName'), 'SUMMARY');
  await key('Enter');
  assert.equal(await evaluate('views[0].element.querySelector("details").open'), true);
  await key('Tab');
  await key('Tab');
  assert.equal(await evaluate('document.activeElement.textContent'), 'Choose B');
  await key('Enter');
  await key('Tab');
  await key(' ');
  await key('Tab');
  await key('Tab');
  assert.equal(await evaluate('document.activeElement.textContent'), 'Choose B');
  await key(' ');
  assert.deepEqual(await evaluate('calls'), [
    { reply_id: 'reading-old', label: 'B' }, { reply_id: 'reading-new', label: 'B' },
  ]);
});

test('destroy and remount discard old selection, pending completion and stale buttons', async () => {
  await evaluate(`window.views[0].destroy(); window.views[1].destroy();
    window.old = mount(replies[0], selection => {calls.push(selection); return new Promise(resolve => window.finish = resolve);});
    old.element.querySelector('details').open = true;
    window.stale = old.element.querySelectorAll('button')[1];
    stale.click(); stale.click();
    old.destroy();
    window.fresh = mount(replies[1]);
    fresh.element.querySelector('details').open = true;
    stale.disabled = false; stale.click();
    window.finish();`);
  assert.deepEqual(await evaluate('[calls, fresh.element.querySelector("[role=status]").textContent]'),
    [[{ reply_id: 'reading-old', label: 'B' }], '']);
  await click('article li:nth-child(2) button');
  assert.deepEqual(await evaluate('calls'), [
    { reply_id: 'reading-old', label: 'B' }, { reply_id: 'reading-new', label: 'B' },
  ]);
});

test('failed selection stays unconfirmed while the adjacent reading remains usable', async () => {
  await evaluate(`views[0].destroy();
    window.failed = mount(replies[0], () => { throw Error('<img src=x> private diagnostic'); });
    failed.element.querySelector('details').open = true;
    failed.element.querySelectorAll('button')[1].click();`);
  assert.deepEqual(await evaluate(`[failed.element.querySelector('[role=status]').textContent,
    [...failed.element.querySelectorAll('button')].every(button => button.disabled)]`),
  ['Selection not confirmed. Check with the host before choosing again.', true]);
  await click('article:first-child summary');
  await click('article:first-child li:nth-child(2) button');
  assert.deepEqual(await evaluate('calls'), [{ reply_id: 'reading-new', label: 'B' }]);
});

test('validation, input mutation and unstyled text preserve the original observation', async () => {
  const result = await evaluate(`(() => {
    const invalid = [
      {...replies[0], reply_id:''},
      {...replies[0], choices:[replies[0].choices[0], replies[0].choices[0]]},
      {...replies[0], choices:[{label:'B',text:'text',capture:{object:'missing workspace'}}]},
    ];
    const rejected = invalid.map(reply => {
      try {createSavedReplyView({reply,onSelect:()=>{}}); return false;} catch(error) {return error instanceof TypeError;}
    });
    window.snapshot = structuredClone(replies[0]);
    views.forEach(view => view.destroy());
    window.immutable = mount(snapshot);
    snapshot.reply_id = 'wrong-target'; snapshot.choices[1].label = 'C';
    document.querySelector('link').remove();
    immutable.element.querySelector('details').open = true;
    immutable.element.querySelectorAll('button')[1].click();
    return {rejected, text:immutable.element.textContent, calls};
  })()`);
  assert.deepEqual(result.rejected, [true, true, true]);
  assert.ok(result.text.includes(fixture[0].caption) && result.text.includes(fixture[0].choices[1].text));
  assert.deepEqual(result.calls, [{ reply_id: 'reading-old', label: 'B' }]);
});

test('detached views cannot select and rejected promises do not replay after reopening', async () => {
  await evaluate(`views[0].element.remove();
    views[0].element.querySelectorAll('button')[1].click();
    window.failed = mount(replies[0], () => Promise.reject(Error('host acknowledgement lost')));
    failed.element.querySelector('details').open = true;
    failed.element.querySelectorAll('button')[1].click();`);
  assert.deepEqual(await evaluate('[calls.length, failed.element.querySelector("[role=status]").textContent]'),
    [0, 'Selection not confirmed. Check with the host before choosing again.']);
  await evaluate(`failed.destroy(); window.reopened = mount(replies[0]);`);
  assert.deepEqual(await evaluate(`[calls.length, reopened.element.querySelector('details').open,
    reopened.element.querySelector('[role=status]').textContent]`), [0, false, '']);
});

test('pending selection reports its original failure to the owner after replacement', async () => {
  await inPage(() => {
    views[0].destroy();
    window.failures = [];
    window.hostError = Error('Host acknowledgement lost after accepting B');
    window.waiting = mount(replies[0], selection => {
      calls.push(selection);
      return new Promise((resolve, reject) => { window.rejectSelection = () => reject(hostError); });
    });
    waiting.element.addEventListener('selectionerror', event => failures.push({
      selection: event.detail.selection, sameCause: event.detail.error === hostError,
      frozen: Object.isFrozen(event.detail.selection),
    }));
    waiting.element.querySelector('details').open = true;
    waiting.element.querySelectorAll('button')[1].click();
  });
  assert.deepEqual(await evaluate('[calls, [...waiting.element.querySelectorAll("button")].every(button => button.disabled)]'),
    [[{ reply_id: 'reading-old', label: 'B' }], true]);
  await inPage(() => {
    waiting.element.querySelectorAll('button')[1].click();
    waiting.destroy();
    window.replacement = mount(replies[0]);
    rejectSelection();
  });
  await until(() => evaluate('failures.length === 1'), 'Host did not receive its selection failure.');
  assert.deepEqual(await evaluate('failures'), [{
    selection: { reply_id: 'reading-old', label: 'B' }, sameCause: true, frozen: true,
  }]);
  assert.deepEqual(await evaluate('[calls, replacement.element.querySelector("[role=status]").textContent]'),
    [[{ reply_id: 'reading-old', label: 'B' }], '']);
});
