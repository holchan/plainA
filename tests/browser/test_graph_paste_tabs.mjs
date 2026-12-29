import assert from 'node:assert/strict';
import {spawn} from 'node:child_process';
import {once} from 'node:events';
import {existsSync} from 'node:fs';
import {mkdtemp, readFile, writeFile} from 'node:fs/promises';
import {tmpdir} from 'node:os';
import {dirname, join, resolve} from 'node:path';
import {createInterface} from 'node:readline';
import test from 'node:test';
import {setTimeout as delay} from 'node:timers/promises';
import {fileURLToPath} from 'node:url';

const chrome = process.env.PLAINA_BROWSER || [
  'C:/Program Files/Google/Chrome/Application/chrome.exe',
  '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome',
  '/usr/bin/google-chrome', '/usr/bin/chromium', '/usr/bin/chromium-browser',
].find(path => existsSync(path));

function installedPython() {
  if (process.env.PLAINA_PYTHON) return process.env.PLAINA_PYTHON;
  const assets = process.env.PLAINA_COMPONENT_ASSETS;
  if (!assets) return 'python';
  for (let path = resolve(assets); path !== dirname(path); path = dirname(path)) {
    if (existsSync(join(path, 'pyvenv.cfg'))) {
      return join(path, process.platform === 'win32' ? 'Scripts/python.exe' : 'bin/python');
    }
  }
  throw new Error('Set PLAINA_PYTHON to the Python environment containing the installed workspace');
}

async function until(check, description) {
  const deadline = Date.now() + 10000;
  while (Date.now() < deadline) {
    const value = await check();
    if (value) return value;
    await delay(25);
  }
  throw new Error('Timed out: ' + description);
}

async function connect(profile) {
  const file = join(profile, 'DevToolsActivePort');
  const port = await until(async () => {
    if (!existsSync(file)) return false;
    const line = (await readFile(file, 'utf8')).split('\n')[0].trim();
    return /^\d+$/.test(line) && line;
  }, 'Chrome debugging port');
  const page = await until(async () => {
    const targets = await (await fetch('http://127.0.0.1:' + port + '/json/list')).json();
    return targets.find(target => target.type === 'page');
  }, 'Chrome page');
  const socket = new WebSocket(page.webSocketDebuggerUrl);
  await once(socket, 'open');
  const pending = new Map(), commands = [], errors = [];
  let sequence = 0, loads = 0;
  socket.addEventListener('message', event => {
    const {id, method, params, result, error} = JSON.parse(event.data);
    if (method === 'Page.loadEventFired') loads++;
    if (method === 'Runtime.exceptionThrown') errors.push(params.exceptionDetails.text);
    if (method === 'Network.requestWillBeSent' && new URL(params.request.url).pathname === '/api/command') {
      commands.push(params.request.url);
    }
    if (pending.has(id)) {
      pending.get(id)(result, error);
      pending.delete(id);
    }
  });
  function call(method, params = {}) {
    return new Promise((resolve, reject) => {
      const id = ++sequence;
      const timer = setTimeout(() => reject(new Error('CDP timeout: ' + method)), 10000);
      pending.set(id, (result, error) => {
        clearTimeout(timer);
        if (error) reject(new Error(error.message)); else resolve(result);
      });
      socket.send(JSON.stringify({id, method, params}));
    });
  }
  async function evaluate(expression) {
    const response = await call('Runtime.evaluate', {expression, returnByValue: true, awaitPromise: true});
    assert.ok(!response.exceptionDetails, response.exceptionDetails?.exception?.description || expression);
    return response.result.value;
  }
  async function invoke(functionDeclaration, ...values) {
    const global = await call('Runtime.evaluate', {expression: 'globalThis'});
    const objectId = global.result.objectId;
    try {
      const response = await call('Runtime.callFunctionOn', {objectId, functionDeclaration,
        arguments: values.map(value => ({value})), returnByValue: true, awaitPromise: true});
      assert.ok(!response.exceptionDetails, response.exceptionDetails?.exception?.description || functionDeclaration);
      return response.result.value;
    } finally {
      await call('Runtime.releaseObject', {objectId});
    }
  }
  async function mount(url) {
    const before = loads;
    if (url) await call('Page.navigate', {url}); else await call('Page.reload');
    await until(() => loads > before, 'page load');
    await until(() => evaluate('!!document.querySelector("#workspace .wb-workspace")'), 'installed shell');
    await evaluate(`(async () => {
      const {mountWorkspace, createLocalAdapter} = await import('/workbench.js');
      const container = document.querySelector('#workspace');
      container.replaceChildren();
      window.view = mountWorkspace({container, adapter: createLocalAdapter(localStorage)});
    })()`);
  }
  async function hit(selector, text = null, side = null) {
    const rect = await invoke(`function(selector, text, side) {
      const element = [...document.querySelectorAll(selector)]
        .find(item => text === null || item.textContent === text);
      if (!element) return null;
      const box = element.getBoundingClientRect();
      const x = side === 'out' ? box.right - 1 : side === 'in' ? box.left + 1 : box.left + box.width / 2;
      const y = box.top + box.height / 2;
      return {...box.toJSON(), x, y, hit: element.contains(document.elementFromPoint(x, y))};
    }`, selector, text, side);
    assert.ok(rect?.hit && rect.width > 0 && rect.height > 0, selector + ' ' + text + ': ' + JSON.stringify(rect));
    return rect;
  }
  async function click(selector, text) {
    const {x, y} = await hit(selector, text);
    for (const type of ['mousePressed', 'mouseReleased']) {
      await call('Input.dispatchMouseEvent', {type, x, y, button: 'left', clickCount: 1});
    }
  }
  async function replace(selector, text) {
    await click(selector);
    await evaluate('document.activeElement.select()');
    await call('Input.insertText', {text});
  }
  return {socket, call, evaluate, invoke, mount, hit, click, replace, commands, errors};
}

async function checkPage(browser, title, graph, screenshot) {
  const {evaluate, hit, call} = browser;
  await hit('[role="tab"][aria-selected="true"]', title);
  assert.deepEqual(await evaluate(`[...document.querySelectorAll('article[data-node]')].map(card => card.dataset.node)`),
    graph.nodes.map(node => node.id));
  const origin = await evaluate(`document.querySelector('.plaina-canvas-scene').getBoundingClientRect().toJSON()`);
  const positions = [];
  for (const node of graph.nodes) {
    const selector = 'article[data-node="' + node.id + '"]';
    const card = await hit(selector);
    await hit(selector + ' h3', node.label);
    const direction = node.ports[0].direction;
    const port = await hit(selector + ' button[data-port="text"][data-direction="' + direction + '"]', 'Text', direction);
    assert.deepEqual([card.left - origin.left, card.top - origin.top], [node.x, node.y]);
    positions.push({node: node.id, left: card.left, top: card.top, width: card.width, height: card.height,
      port: [port.x, port.y]});
  }
  assert.ok(positions[0].left + positions[0].width < positions[1].left);
  assert.deepEqual(await evaluate(`[...document.querySelectorAll('path[data-edge]')].map(path => path.dataset.edge)`),
    graph.edges.map(edge => edge.id));
  console.log(title, JSON.stringify(positions));
  await writeFile(screenshot, Buffer.from((await call('Page.captureScreenshot')).data, 'base64'));
}

async function exercise(browser, host, scratch) {
  const {evaluate, invoke, click, replace, commands} = browser;
  const {url, root, definitions} = host;
  const state = () => evaluate('view.getState()');
  const button = text => click('.wb-toolbar button', text);
  const tagged = value => ({kind: 'json', value});
  const source = key => ({kind: 'definition', ...definitions[key]});
  async function api(route, data, status = 200) {
    const options = data && {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(data)};
    const response = await invoke(`async function(route, options) {
      const response = await fetch('/api/' + route, options);
      return {status: response.status, body: await response.json()};
    }`, route, options ?? null);
    assert.equal(response.status, status, JSON.stringify(response.body));
    return response.body;
  }
  async function command(id, op, args) {
    const receipt = await api('command', {id, op, args});
    assert.equal(receipt.disposition, 'accepted', JSON.stringify(receipt));
    return receipt.refs;
  }
  async function edit(id, edits) {
    const revision = (await api('inspect', root)).body.graph_revision;
    return command(id, 'graph.edit', {composition: root, expected_revision: revision, edits});
  }
  await browser.mount(url + '/');
  await button('New graph');
  await replace('.wb-toolbar input[type="text"]', 'Report review');
  await button('Rename graph');
  const initial = await state();
  const [notes, report] = initial.pages;
  assert.notEqual(report.id, notes.id);
  assert.deepEqual(notes.graph.nodes.map(node => [node.id, node.label, node.x, node.y]),
    [['notes-text', 'Release notes', 60, 70], ['notes-display', 'Review text', 370, 160]]);
  assert.deepEqual(notes.graph.edges, [{id: 'notes-link', source: {node: 'notes-text', port: 'text'},
    target: {node: 'notes-display', port: 'text'}}]);
  assert.deepEqual(initial.tabs.tabs, [{id: 'notes', title: 'Notes graph'}, {id: report.id, title: 'Report review'}]);
  assert.equal(initial.tabs.activeId, report.id);
  assert.deepEqual(report.graph, {nodes: [], edges: []});
  const selection = {graph: notes.graph, excluded_edge_ids: []};
  const node_ids = {'notes-text': 'ask-copy', 'notes-display': 'review-copy'};
  const edge_ids = {'notes-link': 'wire-copy'};
  const request = {destination: report.graph, offset: {x: 30, y: 20}, node_ids, edge_ids};
  const add = (key, value) => ({kind: 'add', child: {key, definition: definitions[key], settings: {request: tagged(value)}}});
  const refs = await edit('prepare', [
    add('selection', {graph: notes.graph, selected_node_ids: ['notes-display', 'notes-text']}),
    add('paste', {...request, edge_ids: {'notes-link': 'ask-copy'}}),
    {kind: 'connect', binding: {source: {child: 'selection', port: 'value'}, target: {child: 'paste', port: 'selection'},
      order: 0, read: 'current'}},
  ]);
  const preview = (node, status) => api('evaluate', {port: {node, port: 'value'}, frame: null}, status);
  const copied = {value: tagged(selection), sources: [source('selection')]};
  assert.deepEqual(await preview(refs.selection), copied);
  assert.match((await preview(refs.paste, 400)).error.message, /id_collision/);
  assert.deepEqual(await state(), initial);
  await edit('correct', [{kind: 'settings', child: 'paste', settings: {request: tagged(request)}}]);
  const graph = {nodes: [{...notes.graph.nodes[0], id: 'ask-copy', x: 90, y: 90},
    {...notes.graph.nodes[1], id: 'review-copy', x: 400, y: 180}],
    edges: [{id: 'wire-copy', source: {node: 'ask-copy', port: 'text'}, target: {node: 'review-copy', port: 'text'}}]};
  const expected = {value: tagged({graph, node_ids, edge_ids, excluded_edge_ids: []}),
    sources: [source('selection'), source('paste')]};
  assert.deepEqual(await preview(refs.paste), expected);
  assert.deepEqual((await api('telemetry')).executions, []);
  const {execution} = await command('retain-paste', 'execution.submit', {target: {node: refs.paste, port: 'run'},
    expected_definition: definitions.paste.revision, inputs: {}, parent: null});
  const read = {kind: 'execution_output', execution, port: 'value'};
  const retained = await api('read', read);
  assert.deepEqual(retained, expected);
  assert.deepEqual(await state(), initial);
  assert.equal(commands.length, 3);
  commands.length = 0;
  await invoke(`function(graph) {
    const next = view.getState();
    next.pages.find(page => page.id === next.tabs.activeId).graph = graph;
    view.setState(next);
  }`, retained.value.value.graph);
  const saved = structuredClone(initial);
  saved.pages[1].graph = structuredClone(graph);
  assert.deepEqual(await state(), saved);
  await checkPage(browser, 'Report review', graph, join(scratch, 'adopted.png'));
  await evaluate(`document.querySelector('select[aria-label="Inspect node"]').focus()`);
  for (const type of ['keyDown', 'keyUp']) {
    await browser.call('Input.dispatchKeyEvent', {type, key: 'ArrowDown', code: 'ArrowDown', windowsVirtualKeyCode: 40});
  }
  assert.equal((await state()).pages[1].selectedId, 'ask-copy');
  await replace('textarea[name="inputs"]', '{"text":"Only for review"}');
  await click('.plaina-inspector button', 'Apply changes');
  saved.pages[1].selectedId = 'ask-copy';
  saved.pages[1].graph.nodes[0].inputs.text = 'Only for review';
  assert.deepEqual(await state(), saved);
  await button('Save');
  assert.equal(await evaluate(`document.querySelector('.wb-status').textContent`), 'Saved workspace.');
  await browser.mount();
  assert.equal(await evaluate('location.origin'), url);
  assert.deepEqual((await state()).pages, [notes]);
  await button('Load');
  assert.equal(await evaluate(`document.querySelector('.wb-status').textContent`), 'Loaded workspace.');
  assert.deepEqual(await state(), saved);
  await checkPage(browser, 'Report review', graph, join(scratch, 'report.png'));
  await click('[role="tab"]', 'Notes graph');
  await checkPage(browser, 'Notes graph', notes.graph, join(scratch, 'notes.png'));
  assert.deepEqual((await state()).pages[0], notes);
  await replace('textarea[name="inputs"]', '{"text":"New source draft"}');
  await click('.plaina-inspector button', 'Apply changes');
  const edited = structuredClone(saved);
  edited.pages[0].graph.nodes[0].inputs.text = 'New source draft';
  await click('[role="tab"]', 'Report review');
  assert.deepEqual(await state(), edited);
  await button('Load');
  assert.deepEqual(await state(), saved);
  assert.deepEqual(commands, []);
  assert.deepEqual(browser.errors, []);
  console.log('Adoption, local edit, Save, reload, Load and switching: zero commands', url, scratch);
  return {execution, read, expected, inputs: {selection: copied, request: {value: tagged(request), sources: []}}};
}

async function verifyReopened(url, host, proof) {
  async function api(route, data) {
    const response = await fetch(url + '/api/' + route, data && {
      method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(data)});
    assert.equal(response.status, 200);
    return response.json();
  }
  assert.deepEqual(await api('read', proof.read), proof.expected);
  const {body} = await api('inspect', proof.execution);
  assert.equal(body.command_id, 'retain-paste');
  assert.equal(body.status, 'succeeded');
  assert.equal(body.dispatch, 'not_dispatched');
  assert.deepEqual(body.inputs, proof.inputs);
  assert.deepEqual(body.definition, host.definitions.paste);
  const composition = (await api('inspect', host.root)).body;
  assert.deepEqual(Object.keys(composition.children).sort(), ['paste', 'selection']);
  assert.deepEqual(body.target.node, composition.children.paste);
  for (const [key, definition] of Object.entries(host.definitions)) {
    const snapshot = await api('inspect', definition.ref);
    assert.equal(snapshot.revision, definition.revision);
    assert.deepEqual(snapshot.body.implementation.code, {...host.code, entrypoint: 'execute_' + key});
  }
  const page = await api('telemetry');
  assert.equal(page.executions.length, 1);
  assert.equal(page.next_cursor, null);
  console.log('Reopened retained proposal, input and source evidence:', url, body.command_id);
}

test('Paste a retained selection into Report review and reopen both tabs', {timeout: 80000}, async () => {
  assert.ok(chrome, 'Set PLAINA_BROWSER to the installed Chrome executable');
  const scratch = await mkdtemp(join(process.env.PLAINA_TEST_TMPDIR || tmpdir(), 'paste-'));
  const script = fileURLToPath(new URL('../test_graph_paste_node.py', import.meta.url));
  const server = spawn(installedPython(), ['-I', '-B', script, scratch],
    {windowsHide: true, stdio: ['pipe', 'pipe', 'inherit']});
  const stopped = once(server, 'exit');
  const lines = createInterface({input: server.stdout})[Symbol.asyncIterator]();
  try {
    const host = JSON.parse((await lines.next()).value);
    const profile = join(scratch, 'profile');
    const child = spawn(chrome, ['--headless=new', '--no-first-run', '--no-default-browser-check',
      '--disable-background-networking', '--remote-debugging-port=0', '--user-data-dir=' + profile, 'about:blank'],
      {windowsHide: true, stdio: 'ignore'});
    const exited = once(child, 'exit');
    let browser, proof;
    try {
      browser = await connect(profile);
      for (const domain of ['Page', 'Runtime', 'Network']) await browser.call(domain + '.enable');
      await browser.call('Emulation.setDeviceMetricsOverride', {width: 1600, height: 1000, deviceScaleFactor: 1, mobile: false});
      console.log((await browser.call('Browser.getVersion')).product);
      proof = await exercise(browser, host, scratch);
    } finally {
      if (browser && browser.socket.readyState === WebSocket.OPEN) {
        browser.socket.send(JSON.stringify({id: 0, method: 'Browser.close'}));
        browser.socket.close();
      } else if (child.exitCode === null) child.kill();
      const timer = setTimeout(() => child.kill(), 10000);
      try { assert.equal((await exited)[0], 0); } finally { clearTimeout(timer); }
    }
    server.stdin.write('reopen\n');
    const reopened = JSON.parse((await lines.next()).value);
    await verifyReopened(reopened.url, host, proof);
  } finally {
    server.stdin.end();
    assert.equal((await stopped)[0], 0);
  }
});
