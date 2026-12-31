import assert from 'node:assert/strict';
import { spawn } from 'node:child_process';
import { once } from 'node:events';
import { existsSync } from 'node:fs';
import { mkdtemp, readFile, realpath, rm, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { createInterface } from 'node:readline';
import { test } from 'node:test';
import { setTimeout as delay } from 'node:timers/promises';
import { fileURLToPath } from 'node:url';

async function until(check, message) {
  const deadline = Date.now() + 10000;
  while (Date.now() < deadline) {
    const value = await check();
    if (value) return value;
    await delay(25);
  }
  throw new Error(message);
}

async function openHost(context, scratch) {
  const installed = process.env.PLAINA_INSTALLED_PYTHON;
  const python = installed || process.env.PLAINA_PYTHON || (process.platform === 'win32' ? 'python' : 'python3');
  const host = spawn(python, [...(installed ? ['-I'] : []), '-B', '-m', 'plaina.host',
    join(scratch, 'workspace'), '--port', '0'], {
    windowsHide: true, stdio: ['ignore', 'pipe', 'inherit'], cwd: scratch,
    env: installed ? process.env : {...process.env, PYTHONPATH: fileURLToPath(new URL('../../src', import.meta.url))},
  });
  context.after(async () => {
    if (host.exitCode === null && host.signalCode === null && host.pid) {
      const closed = once(host, 'exit');
      host.kill();
      await closed;
    }
  });
  const lines = createInterface({input: host.stdout});
  const [url] = await once(lines, 'line', {signal: AbortSignal.timeout(15000)});
  assert.match(url, /^http:\/\/127\.0\.0\.1:\d+\/$/);
  return url;
}

async function chrome(context, scratch) {
  const executable = process.env.PLAINA_BROWSER || [
    'C:/Program Files/Google/Chrome/Application/chrome.exe',
    'C:/Program Files (x86)/Microsoft/Edge/Application/msedge.exe',
    '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome',
    '/usr/bin/chromium', '/usr/bin/chromium-browser', '/usr/bin/google-chrome',
  ].find(existsSync);
  assert.ok(executable, 'Set PLAINA_BROWSER to a Chromium executable');
  const profile = join(await realpath(scratch), 'profile');
  const browser = spawn(executable, ['--headless=new', '--no-first-run', '--no-default-browser-check',
    '--remote-debugging-port=0', '--disable-background-networking', '--user-data-dir=' + profile,
    'about:blank'], {windowsHide: true, stdio: 'ignore'});
  let socket, sequence = 0;
  context.after(async () => {
    if (browser.exitCode !== null || browser.signalCode !== null || !browser.pid) return;
    if (socket?.readyState === WebSocket.OPEN) {
      socket.send(JSON.stringify({id: ++sequence, method: 'Browser.close'}));
    } else browser.kill();
    await until(() => browser.exitCode !== null || browser.signalCode !== null, 'Chrome did not close');
    assert.equal(await realpath(profile), profile);
    await rm(profile, {recursive: true, maxRetries: 3});
  });
  const port = await until(async () => {
    try {
      return (await readFile(join(profile, 'DevToolsActivePort'), 'utf8')).split('\n')[0].trim();
    } catch (error) {
      if (!['ENOENT', 'EBUSY'].includes(error.code)) throw error;
    }
  }, 'Chrome did not publish its debugging port');
  const pages = await (await fetch('http://127.0.0.1:' + port + '/json/list')).json();
  socket = new WebSocket(pages.find(page => page.type === 'page').webSocketDebuggerUrl);
  await once(socket, 'open');
  const requests = [], exceptions = [];
  socket.addEventListener('message', ({data}) => {
    const {method, params} = JSON.parse(data);
    if (method === 'Network.requestWillBeSent') requests.push(new URL(params.request.url).pathname);
    if (method === 'Runtime.exceptionThrown') exceptions.push(params.exceptionDetails.text);
  });
  function call(method, params = {}) {
    const id = ++sequence;
    return new Promise((resolve, reject) => {
      const controller = new AbortController();
      const timer = setTimeout(() => {
        controller.abort();
        reject(new Error('CDP timeout: ' + method));
      }, 10000);
      socket.addEventListener('message', ({data}) => {
        const response = JSON.parse(data);
        if (response.id !== id) return;
        controller.abort();
        clearTimeout(timer);
        if (response.error) reject(new Error(response.error.message));
        else resolve(response.result);
      }, {signal: controller.signal});
      socket.send(JSON.stringify({id, method, params}));
    });
  }
  async function evaluate(expression) {
    const {result, exceptionDetails} = await call('Runtime.evaluate', {expression, awaitPromise: true, returnByValue: true});
    if (exceptionDetails) throw new Error(exceptionDetails.exception?.description || exceptionDetails.text);
    return result.value;
  }
  await call('Network.enable');
  await call('Runtime.enable');
  await call('Emulation.setDeviceMetricsOverride', {width: 1440, height: 900, deviceScaleFactor: 1, mobile: false});
  return {call, evaluate, requests, exceptions};
}

function measureChoices() {
  const list = document.querySelector('.wb-palette [role=listbox]').getBoundingClientRect();
  return [...document.querySelectorAll('.wb-palette [role=option]')].map(option => {
    const identity = option.querySelector('.plaina-palette-id');
    if (!identity) return {text: option.innerText};
    const title = option.querySelector('.plaina-palette-title').getBoundingClientRect();
    const ports = option.querySelector('.plaina-palette-ports').getBoundingClientRect();
    function measure(label) {
      const range = document.createRange();
      range.selectNodeContents(label);
      const {top, bottom, left, right, width, height} = range.getBoundingClientRect();
      const point = {x: left + width / 2, y: top + height / 2};
      return {point, width, height,
        visible: label.checkVisibility({opacityProperty: true, visibilityProperty: true}) && width > 0 && height > 0
          && left >= list.left && right <= list.right && top >= list.top && bottom <= list.bottom
          && top >= title.bottom && bottom <= ports.top,
        hit: document.elementFromPoint(point.x, point.y) === label};
    }
    const cue = option.querySelector('.plaina-palette-whitespace');
    return {id: identity.textContent, text: option.innerText, ...measure(identity),
      cue: cue && {text: cue.innerText, ...measure(cue)}};
  });
}

async function checkRefresh(evaluate, key) {
  await evaluate(`(async () => {
    const {mountPalette} = await import('./palette.js');
    const container = document.createElement('div');
    document.body.prepend(container);
    const [reportB, reportA] = JSON.parse(localStorage.getItem('plaina.workspace.v1')).definitions;
    const reportC = {...reportA, id: 'operations/<test>&C'};
    const selections = [];
    const palette = mountPalette({container, state: {definitions: [reportB, reportA], query: ''},
      onSelect: choice => selections.push(choice.id)});
    const search = container.querySelector('input');
    search.focus();
    window.refreshChoices = definitions => {
      let rejected = false;
      try {
        palette.setState({definitions, query: ''}, {preserveNavigation: true});
      } catch (error) {
        if (!(error instanceof TypeError)) throw error;
        rejected = true;
      }
      return {rejected, ids: [...container.querySelectorAll('.plaina-palette-id')].map(item => item.innerText),
        active: document.getElementById(search.getAttribute('aria-activedescendant'))?.innerText, selections};
    };
    window.reports = {reportB, reportC};
  })()`);
  await key('Home');
  const reordered = await evaluate('refreshChoices([reports.reportC, reports.reportB])');
  assert.deepEqual(reordered.ids, ['operations/<test>&C', 'operations/B']);
  assert.match(reordered.active, /operations\/B/);
  assert.equal(reordered.rejected, false);
  assert.deepEqual(reordered.selections, []);
  assert.deepEqual(await evaluate('refreshChoices([reports.reportC, reports.reportC])'),
    {...reordered, rejected: true});
  const unique = await evaluate(`refreshChoices([reports.reportB, {...reports.reportC, title: 'Build Report'}])`);
  assert.equal(unique.rejected, false);
  assert.deepEqual(unique.ids, []);
  assert.match(unique.active, /^Build report/);
  assert.doesNotMatch(unique.active, /operations\//);
  await evaluate('refreshChoices([reports.reportC, reports.reportB])');
  await key('Enter');
  assert.deepEqual(await evaluate('refreshChoices([reports.reportB]).selections'), ['operations/B']);
}

test('place the intended report by definition ID', async context => {
  const scratch = await mkdtemp(join(process.env.PLAINA_TEST_TMPDIR || tmpdir(), 'palette-'));
  const url = await openHost(context, scratch);
  const {call, evaluate, requests, exceptions} = await chrome(context, scratch);
  context.diagnostic(url + ' ' + scratch);
  async function click(point) {
    for (const type of ['mousePressed', 'mouseReleased']) {
      await call('Input.dispatchMouseEvent', {type, ...point, button: 'left', clickCount: 1});
    }
  }
  async function key(key) {
    for (const type of ['keyDown', 'keyUp']) await call('Input.dispatchKeyEvent', {type, key, code: key});
  }
  async function toolbar(label) {
    const point = await evaluate("(() => { const button = [...document.querySelectorAll('.wb-toolbar button')].find(item => item.innerText === " + JSON.stringify(label) + "); const rect = button.getBoundingClientRect(); return {x: rect.left + rect.width / 2, y: rect.top + rect.height / 2}; })()");
    await click(point);
    assert.equal(await evaluate(`document.querySelector('.wb-status').innerText`),
      label === 'Save' ? 'Saved workspace.' : 'Loaded workspace.');
  }
  const read = () => evaluate(`JSON.parse(localStorage.getItem('plaina.workspace.v1'))`);
  const cards = () => evaluate(`[...document.querySelectorAll('.plaina-canvas-node-title')].map(node => node.innerText)`);
  async function open() {
    await call('Page.navigate', {url});
    await until(async () => (await cards()).includes('Release notes'), 'Example workspace did not open');
  }
  await open();
  await toolbar('Save');
  const initial = await read();
  const report = id => ({id, title: 'Build report',
    ports: [{id: 'source', label: 'Manifest', direction: 'in'}, {id: 'result', label: 'Evidence', direction: 'out'}],
    settings: {credential: 'private-test-marker'}});
  initial.tabs.tabs.push({id: 'reports', title: 'Reports'});
  initial.tabs.activeId = 'reports';
  initial.pages.push({id: 'reports', selectedId: null, graph: {nodes: [], edges: []}});
  for (const {mode, ids, selected, cue} of [
    {mode: 'pointer', ids: ['operations/A', 'operations/B'], selected: 1},
    {mode: 'trailing', ids: ['ops/report', 'ops/report '], selected: 1, cue: '1 trailing space'},
    {mode: 'interior', ids: ['ops/build report', 'ops/build  report'], selected: 1, cue: '2 spaces at position 10'},
    {mode: 'newline', ids: ['ops/report', 'ops/report\n'], selected: 1, cue: '1 trailing line feed'},
    {mode: 'keyboard', ids: ['operations/B', 'operations/A'], selected: 0},
  ]) {
    initial.definitions = ids.map(report);
    await evaluate("localStorage.setItem('plaina.workspace.v1', " + JSON.stringify(JSON.stringify(initial)) + ')');
    await toolbar('Load');
    assert.deepEqual(await cards(), []);
    const choices = await evaluate('(' + measureChoices + ')()');
    assert.deepEqual(choices.map(choice => choice.id), ids, JSON.stringify(choices));
    const {nodes} = await call('Accessibility.getFullAXTree');
    const names = nodes.filter(node => node.role.value === 'option' && node.name?.value.includes('Build report'))
      .map(node => node.name.value);
    context.diagnostic(JSON.stringify({mode, choices, names}));
    assert.equal(new Set(names).size, 2, JSON.stringify(names));
    for (const [index, choice] of choices.entries()) {
      assert.ok(choice.visible && choice.hit, JSON.stringify(choice));
      const expectedCue = index === 1 ? cue : undefined;
      assert.equal(choice.cue?.text, expectedCue);
      if (expectedCue) assert.ok(choice.cue.visible && choice.cue.hit, JSON.stringify(choice.cue));
      const label = [ids[index].trim().replace(/\s+/g, ' '), expectedCue].filter(Boolean).join(' ');
      const matches = names.filter(name => name.includes(label + ' Input: Manifest'));
      assert.equal(matches.length, 1, JSON.stringify(names));
      for (const text of [choice.text, matches[0]]) {
        assert.ok(text.replace(/\s+/g, ' ').includes(label), text);
        assert.match(text, /Build report/);
        assert.match(text, /Input: Manifest/);
        assert.match(text, /Output: Evidence/);
        assert.doesNotMatch(text, /private-test-marker/);
      }
    }
    if (mode !== 'keyboard') {
      const screenshot = await call('Page.captureScreenshot');
      await writeFile(join(scratch, mode + '.png'), Buffer.from(screenshot.data, 'base64'));
      await click(choices[selected].point);
    } else {
      await evaluate(`document.querySelector('.wb-palette input').focus()`);
      await call('Input.insertText', {text: ' OPERATIONS/b '});
      const filtered = await evaluate('(' + measureChoices + ')()');
      assert.deepEqual(filtered.map(choice => choice.id), ['operations/B']);
      assert.ok(filtered[0].visible && filtered[0].hit);
      await key('Home');
      await key('Enter');
    }
    assert.deepEqual(await cards(), ['Build report']);
    await toolbar('Save');
    const saved = await read();
    assert.deepEqual(saved.pages[0], initial.pages[0]);
    assert.deepEqual(saved.pages[1].graph.nodes.map(node => node.definitionId), [ids[selected]]);
    await open();
    await toolbar('Load');
    assert.deepEqual(await cards(), ['Build report']);
    await evaluate(`localStorage.removeItem('plaina.workspace.v1')`);
    await toolbar('Save');
    assert.deepEqual(await read(), saved);
    context.diagnostic(mode + ': ' + JSON.stringify(saved.pages[1].graph.nodes[0].definitionId) + ' once after Save/Load');
  }
  await checkRefresh(evaluate, key);
  assert.deepEqual(exceptions, []);
  assert.deepEqual(requests.filter(path => path.startsWith('/api/')), []);
  context.diagnostic('No API requests');
});
