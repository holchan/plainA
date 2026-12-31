import assert from 'node:assert/strict';
import { after, before, beforeEach, test } from 'node:test';
import { createServer } from 'node:http';
import { spawn, execFile } from 'node:child_process';
import { access, cp, mkdir, mkdtemp, readFile, readdir, rm, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { dirname, join, resolve } from 'node:path';
import { once } from 'node:events';
import { fileURLToPath } from 'node:url';
import { inspect, promisify } from 'node:util';

const root = fileURLToPath(new URL('../../', import.meta.url));
// Verification checkouts need no local environment; use the caller's interpreter.
const python = process.env.PLAINA_AUTOSAVE_PYTHON || (process.platform === 'win32' ? 'python' : 'python3');
const run = promisify(execFile);
const delay = ms => new Promise(resolve => setTimeout(resolve, ms));
let scratch, target, server, browser, profile, cdp, origin, browserExited;
let workspace, saveCalls, loadCalls;
let requestNumber = 0;
const browserErrors = [];
const missingRevision = /(?:^|\n)KeyError: 'expected_revision'\r?\n?$/;
const fixtureFailures = [];
const helperCauses = new WeakMap();

function helperFailure(phase, cause, primary) {
  const status = Number.isInteger(cause.code) ? cause.code : null;
  const signal = /^SIG[A-Z]+$/.test(cause.signal) ? cause.signal : null;
  const timeout = cause.killed === true && cause.code === null;
  const message = 'Autosave helper failed: phase=' + phase + ' status=' + status +
    ' signal=' + signal + ' timeout=' + timeout;
  const error = new Error(primary ? primary.message + '; ' + message : message);
  helperCauses.set(error, primary ? [...helperCauses.get(primary), cause] : [cause]);
  return error;
}

function recordFailure(phase, error) {
  fixtureFailures.push(helperCauses.has(error) ? error : helperFailure(phase, error));
}

async function hostHelper(phase, action) {
  try {
    return await action();
  } catch (cause) {
    if (helperCauses.has(cause)) throw cause;
    throw helperFailure(phase, cause);
  }
}

async function removeRequest(request, primary, written = true) {
  try {
    await rm(request, { force: !written });
  } catch (cause) {
    throw helperFailure('cleanup', cause, primary);
  }
}

// Every request runs the installed Python boundary in a fresh process. Only the
// replace syscall is failed; validation, locking, staging and fsync stay real.
async function store(operation, value = {}) {
  const script = `
from contextlib import closing
import json, pathlib, sqlite3, sys
sys.path.insert(0, sys.argv[1])
import plaina.view_state as module
from plaina.workspace import Workspace
assert pathlib.Path(module.__file__).resolve().is_relative_to(pathlib.Path(sys.argv[1]).resolve())
root = pathlib.Path(sys.argv[2])
operation = sys.argv[3]
value = json.loads(pathlib.Path(sys.argv[4]).read_text(encoding='utf-8'))
path = root / '.plaina' / 'view.json'
if operation == 'init':
    workspace = Workspace(root)
    with workspace.write() as connection:
        workspace.put(connection, 'page-notes', 'instance', {'name': 'Notes'})
        workspace.put(connection, 'definition-text', 'definition', {'name': 'Text'})
    workspace.close()
    result = {}
elif operation == 'audit':
    with closing(sqlite3.connect(root / '.plaina' / 'workspace.sqlite3')) as connection:
        result = {'dump': list(connection.iterdump()),
                  'executions': connection.execute('SELECT count(*) FROM executions').fetchone()[0]}
else:
    store = module.ViewStateStore(path)
    try:
        if operation == 'save':
            if value.get('fail'):
                def denied(*args):
                    raise OSError('injected replacement failure; PRIVATE_TEST_SENTINEL')
                module.os.replace = denied
            snapshot = store.save(value['state'], expected_revision=value['expected_revision'])
        else:
            snapshot = store.load()
        result = {'state': snapshot.state, 'revision': snapshot.revision}
    except module.ViewStateError as error:
        result = {'error': error.code}
    except OSError:
        result = {'error': 'io'}
print(json.dumps(result))
`;
  // Large valid presentations exceed Windows' command-line argument limit.
  const request = join(scratch, `store-request-${++requestNumber}.json`);
  const invoke = async () => {
    const result = await run(python, ['-I', '-B', '-W', 'error', '-c', script, target, workspace, operation, request],
      { cwd: scratch, windowsHide: true, timeout: 15_000 });
    assert.equal(result.stderr, '');
    return JSON.parse(result.stdout);
  };
  let failure;
  let written = false;
  try {
    await writeFile(request, JSON.stringify(value));
    written = true;
    return await invoke();
  } catch (cause) {
    failure = helperFailure(written ? operation : operation + '-write', cause);
    throw failure;
  } finally {
    await removeRequest(request, failure, written);
  }
}

const presentation = x => ({ tabs: ['page-notes', 'page-files'], active_tab: 'page-notes',
  selected_node: 'node-text', viewport: { x, y: 48, zoom: 1.25 }, panels: { inspector: true } });

// Complete authored documents: parsing these would silently choose a member.
const ambiguousDocuments = [
  ['root viewport', String.raw`{
  "tabs":["page-notes"], "active_tab":"page-notes", "selected_node":"DUPLICATE_DRAFT_SENTINEL",
  "viewport":{"x":1,"y":48,"zoom":1.25}, "viewport":{"x":2,"y":48,"zoom":1.25}, "panels":{}
}`],
  ['nested x', String.raw`{"tabs":["page-notes"],"active_tab":"page-notes","selected_node":"DUPLICATE_DRAFT_SENTINEL","viewport":{"x":1,"x":2,"y":48,"zoom":1.25},"panels":{}}`],
  ['escaped x', String.raw`{"tabs":["page-notes"],"active_tab":"page-notes","selected_node":"DUPLICATE_DRAFT_SENTINEL","viewport":{"x":1,"\u0078":2,"y":48,"zoom":1.25},"panels":{}}`],
  ['escaped panel name', String.raw`{"tabs":["page-notes"],"active_tab":"page-notes","selected_node":"DUPLICATE_DRAFT_SENTINEL","viewport":{"x":1,"y":48,"zoom":1.25},"panels":{"inspector":true,"\u0069nspector":false}}`],
  ['equal values', String.raw`{"tabs":["page-notes"],"active_tab":"page-notes","selected_node":"DUPLICATE_DRAFT_SENTINEL","viewport":{"x":1,"x":1,"y":48,"zoom":1.25},"panels":{}}`],
  ['literal __proto__', String.raw`{"tabs":["page-notes"],"active_tab":"page-notes","selected_node":"DUPLICATE_DRAFT_SENTINEL","viewport":{"x":1,"y":48,"zoom":1.25},"panels":{"__proto__":true,"__proto__":false}}`],
  ['quoted punctuation and backslash', String.raw`{"tabs":["page-notes"],"active_tab":"page-notes","selected_node":"DUPLICATE_DRAFT_SENTINEL","viewport":{"x":1,"y":48,"zoom":1.25},"panels":{"a\"\\,{}:":true,"a\u0022\u005c,{}:":false}}`],
];
const correctedText = String.raw`{"tabs": ["page-notes", "page-files"], "active_tab": "page-files", "selected_node": "node-corrected", "viewport": {"x": 43, "y": -12, "zoom": 2}, "panels": {"inspector": false, "__proto__": true}}`;
const correctedState = { tabs: ['page-notes', 'page-files'], active_tab: 'page-files',
  selected_node: 'node-corrected', viewport: { x: 43, y: -12, zoom: 2 },
  panels: { inspector: false, ['__proto__']: true } };

function viewBytes() {
  return hostHelper('view-read', () => readFile(join(workspace, '.plaina/view.json')));
}

async function persisted() {
  return hostHelper('view-read', async () => JSON.parse(await readFile(join(workspace, '.plaina/view.json'), 'utf8')));
}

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
      if (value.error) request.reject(helperFailure('browser-command', new Error(JSON.stringify(value.error))));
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
      await hostHelper('browser-evaluate', () => {
        throw new Error(response.exceptionDetails.exception?.description || response.exceptionDetails.text);
      });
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
    await hostHelper('browser-access', () => access(process.env.PLAINA_BROWSER));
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

// Build in a scratch copy and install into a private target, never the shared Python cache.
before(async () => {
  scratch = await hostHelper('scratch', () => mkdtemp(join(tmpdir(), 'as-')));
  const source = join(scratch, 's');
  await hostHelper('build-stage', async () => {
    await mkdir(source);
    await cp(join(root, 'src'), join(source, 'src'), { recursive: true });
    for (const name of ['pyproject.toml', 'README.md']) await cp(join(root, name), join(source, name));
  });
  await hostHelper('build', () => run(python, ['-I', '-c', "from setuptools.build_meta import build_wheel; build_wheel('dist')"],
    { cwd: source, windowsHide: true }));
  target = join(scratch, 'i');
  await hostHelper('install', () => run(python, ['-m', 'pip', 'install', '--no-index', '--no-deps', '--target', target,
    join(source, 'dist/plaina-0.1.0-py3-none-any.whl')], { cwd: scratch, windowsHide: true }));
  const js = await hostHelper('asset-js', () => readFile(join(target, 'plaina/web/autosave.js')));
  const css = await hostHelper('asset-css', () => readFile(join(target, 'plaina/web/autosave.css')));
  await hostHelper('asset-check', async () => {
    assert.deepEqual(js, await readFile(join(root, 'src/plaina/web/autosave.js')));
    assert.deepEqual(css, await readFile(join(root, 'src/plaina/web/autosave.css')));
  });
  await hostHelper('build-cleanup', () => rm(source, { recursive: true }));
  server = createServer((request, response) => {
    const serve = async () => {
      if (request.url === '/autosave.js') {
        response.writeHead(200, { 'Content-Type': 'text/javascript' }).end(js);
      } else if (request.url === '/autosave.css') {
        response.writeHead(200, { 'Content-Type': 'text/css' }).end(css);
      } else if (request.url === '/' || request.url.startsWith('/?')) {
        response.writeHead(200, { 'Content-Type': 'text/html' }).end('<!doctype html><meta charset="utf-8"><link rel="stylesheet" href="/autosave.css"><main></main>');
      } else if (request.url === '/load' || request.url === '/save') {
        const chunks = [];
        for await (const chunk of request) chunks.push(chunk);
        const value = JSON.parse(Buffer.concat(chunks).toString() || '{}');
        if (request.url === '/save') saveCalls.push(value);
        else loadCalls += 1;
        const result = await store(request.url.slice(1), value);
        response.writeHead(result.error ? 409 : 200, { 'Content-Type': 'application/json' }).end(JSON.stringify(result));
      } else response.writeHead(404).end();
    };
    serve().catch(error => {
      recordFailure('http', error);
      response.writeHead(500, { 'Content-Type': 'application/json' }).end('{"error":"io"}');
    });
  });
  server.listen(0, '127.0.0.1');
  await once(server, 'listening');
  origin = `http://127.0.0.1:${server.address().port}`;
  profile = join(scratch, 'p');
  browser = spawn(await executable(), [
    '--headless=new', '--no-first-run', '--no-default-browser-check',
    '--disable-background-networking', '--remote-debugging-address=127.0.0.1',
    '--remote-debugging-port=0', `--user-data-dir=${profile}`, 'about:blank',
  ], { windowsHide: true, stdio: 'ignore', env: { ...process.env, TEMP: scratch, TMP: scratch, TMPDIR: scratch } });
  browserExited = new Promise((resolve, reject) => {
    browser.once('exit', resolve);
    browser.once('error', reject);
  });
  // Observe spawn failures immediately rather than leaving an unhandled rejection.
  browserExited.catch(() => {});
  const port = await hostHelper('browser-port', () => until(async () => {
    try {
      const value = (await readFile(join(profile, 'DevToolsActivePort'), 'utf8')).split('\n')[0];
      return /^\d+$/.test(value) ? value : false;
    } catch (error) {
      // Windows can deny reads while Chromium is publishing this file.
      if (!['ENOENT', 'EBUSY'].includes(error.code)) throw error;
      return false;
    }
  }, 'Browser did not publish its debugging port.'));
  const pages = await (await fetch(`http://127.0.0.1:${port}/json/list`)).json();
  const socket = new WebSocket(pages.find(page => page.type === 'page').webSocketDebuggerUrl);
  await once(socket, 'open');
  cdp = new CDP(socket);
  await cdp.call('Page.enable');
  await cdp.call('Runtime.enable');
  await cdp.call('Emulation.setDeviceMetricsOverride', { width: 1000, height: 1000, deviceScaleFactor: 1, mobile: false });
});

const closeFixture = async () => {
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
    if (scratch) await rm(scratch, { recursive: true, force: true, maxRetries: 10, retryDelay: 100 })
      .catch(error => recordFailure('cleanup', error));
  } catch (error) {
    if (shutdownError) {
      throw new AggregateError([shutdownError, error], 'Browser shutdown and owned cleanup failed.');
    }
    throw error;
  }
  if (shutdownError) throw shutdownError;
  assert.deepEqual(browserErrors, [], 'No uncaught browser exceptions');
};

after(async () => {
  await closeFixture().catch(error => recordFailure('shutdown', error));
  assert.equal(fixtureFailures.length, 0, fixtureFailures.map(error => error.message).join('; '));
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


const effectBytes = Buffer.from([0, 255, 10, 13, 80, 108, 97, 105, 110, 65]);
let audit, caseNumber = 0;
beforeEach(async () => {
  workspace = await hostHelper('workspace', () => mkdtemp(join(scratch, 'workspace-')));
  await store('init');
  await hostHelper('effect-write', () => writeFile(join(workspace, 'effect-sentinel.bin'), effectBytes));
  audit = await store('audit');
  saveCalls = [];
  loadCalls = 0;
  const url = `${origin}/?case=${++caseNumber}`;
  await cdp.call('Page.navigate', { url });
  await until(() => cdp.evaluate(`location.href === ${JSON.stringify(url)} && document.readyState === 'complete'`), 'Fixture failed to load.');
  await cdp.evaluate(`(async () => {
    const { createAutosaveView } = await import('/autosave.js');
    window.editorInputEvents = 0;
    document.addEventListener('input', event => {
      if (event.target.tagName === 'TEXTAREA') editorInputEvents += 1;
    });
    window.api = async (operation, value) => {
      const result = await (await fetch('/' + operation, { method: 'POST', body: JSON.stringify(value) })).json();
      if (result.error) throw Object.assign(new Error('Host storage failure'), { code: result.error });
      return result;
    };
    window.host = { errors: [], saves: [], loads: 0, fail: false, holdSave: false, holdLoad: false };
    const snapshot = await api('load');
    window.createView = (options = {}) => createAutosaveView({
      snapshot, debounceMs: 80,
      onError: error => host.errors.push(error),
      load: async () => {
        host.loads += 1;
        const snapshot = await api('load');
        if (host.holdLoad) await new Promise(resolve => { host.releaseLoad = resolve; });
        return snapshot;
      },
      save: async (state, options) => {
        host.saves.push({ state: structuredClone(state), ...options, startedAt: performance.now() });
        if (host.holdSave) {
          host.holdSave = false;
          await new Promise(resolve => { host.releaseSave = resolve; });
        }
        return api('save', { state, ...options, fail: host.fail });
      },
      ...options,
    });
    window.view = createView();
    const save = document.createElement('button');
    save.id = 'save'; save.textContent = 'Save presentation';
    save.onclick = () => { window.saved = view.requestSave(); };
    const enabled = document.createElement('input');
    enabled.type = 'checkbox'; enabled.id = 'enable';
    enabled.onchange = () => view.setAutosave(enabled.checked);
    const label = document.createElement('label');
    label.append(enabled, 'Enable presentation autosave');
    document.querySelector('main').append(view.element, save, label);
  })()`);
});

async function click(selector) {
  const point = await cdp.evaluate(`(() => {
    const box = document.querySelector(${JSON.stringify(selector)}).getBoundingClientRect();
    return {x: box.x + box.width / 2, y: box.y + box.height / 2};
  })()`);
  await cdp.call('Input.dispatchMouseEvent', { type: 'mousePressed', ...point, button: 'left', clickCount: 1 });
  await cdp.call('Input.dispatchMouseEvent', { type: 'mouseReleased', ...point, button: 'left', clickCount: 1 });
}

async function editText(text, selector = 'textarea') {
  const before = await cdp.evaluate('editorInputEvents');
  await click(selector);
  await cdp.call('Input.dispatchKeyEvent', { type: 'keyDown', key: 'a', code: 'KeyA',
    windowsVirtualKeyCode: 65, modifiers: process.platform === 'darwin' ? 4 : 2 });
  await cdp.call('Input.dispatchKeyEvent', { type: 'keyUp', key: 'a' });
  await cdp.call('Input.insertText', { text });
  // Chromium emits several real input events for multiline insertions.
  return (await cdp.evaluate('editorInputEvents')) - before;
}

async function unchangedWorkspace() {
  assert.equal(audit.executions, 0);
  await hostHelper('audit-check', async () => {
    assert.deepEqual(await store('audit'), audit, 'Presentation actions must not change any workspace record.');
  });
  await hostHelper('effect-read', async () => {
    assert.deepEqual(await readFile(join(workspace, 'effect-sentinel.bin')), effectBytes,
      'Presentation actions must not change effect bytes.');
  });
}

test('the installed helper owns a fresh workspace under the caller temporary root', async () => {
  assert.equal(resolve(dirname(scratch)) === resolve(tmpdir()), true);
  assert.equal(dirname(workspace) === scratch, true);
  assert.equal(dirname(target) === scratch, true);
  assert.equal(dirname(profile) === scratch, true);
  const other = await hostHelper('workspace', () => mkdtemp(join(scratch, 'w-')));
  try {
    assert.equal(other === workspace, false);
    assert.equal((await hostHelper('workspace-inspect', () => readdir(other))).length, 0);
    await unchangedWorkspace();
  } finally {
    await rm(other, { recursive: true }).catch(error => recordFailure('cleanup', error));
  }
});

test('a failed host child reports only its phase and exit facts while retaining the exception', async t => {
  await assert.rejects(hostHelper('save', () => run(python, ['-I', '-B', '-c',
    "import sys; print('PRIVATE_HELPER_SENTINEL'); print('PRIVATE_HELPER_SENTINEL', file=sys.stderr); sys.exit(23)"],
  { cwd: scratch, windowsHide: true, timeout: 15_000 })), error => {
    assert.equal(error.message, 'Autosave helper failed: phase=save status=23 signal=null timeout=false');
    const [child] = helperCauses.get(error);
    assert.equal(child.code === 23, true, error.message);
    assert.equal(/PRIVATE_HELPER_SENTINEL/.test(child.stdout), true, error.message);
    assert.equal(/PRIVATE_HELPER_SENTINEL/.test(child.stderr), true, error.message);
    assert.equal(/PRIVATE_HELPER_SENTINEL/.test(inspect(error) + JSON.stringify(error)), false);
    t.diagnostic(error.message);
    return true;
  });
});

test('a failed persistence helper rejects and removes its private request without changing the draft', async t => {
  const draft = presentation(31);
  await editText(JSON.stringify(draft));
  await assert.rejects(store('save', { state: presentation(13) }), error => {
    assert.equal(error.message, 'Autosave helper failed: phase=save status=1 signal=null timeout=false');
    const [child] = helperCauses.get(error);
    assert.equal(missingRevision.test(child.stderr), true, error.message);
    assert.equal(/PRIVATE_TEST_SENTINEL|expected_revision|Traceback/.test(inspect(error) + JSON.stringify(error)), false);
    t.diagnostic(error.message);
    return true;
  });
  const entries = await hostHelper('scratch-inspect', () => readdir(scratch));
  assert.equal(entries.some(name => name.startsWith('store-request-')), false);
  assert.equal(saveCalls.length, 0);
  await click('#save');
  await until(async () => {
    const files = await hostHelper('workspace-inspect', () => readdir(join(workspace, '.plaina')));
    return files.includes('view.json');
  }, 'Draft did not save.');
  await hostHelper('request-check', async () => {
    assert.deepEqual(saveCalls[0], { state: draft, expected_revision: null, fail: false });
  });
  await hostHelper('view-check', async () => {
    assert.deepEqual((await persisted()).state, draft);
  });
  await unchangedWorkspace();
});

test('request cleanup tolerates absence only when the write failed', async () => {
  await assert.rejects(store('save', Symbol('PRIVATE_WRITE')), error => {
    assert.equal(error.message, 'Autosave helper failed: phase=save-write status=null signal=null timeout=false');
    const [cause] = helperCauses.get(error);
    assert.equal(cause.code === 'ERR_INVALID_ARG_TYPE', true, error.message);
    return true;
  });
  const missing = join(scratch, 'PRIVATE_MISSING');
  await assert.rejects(removeRequest(missing), error => {
    assert.equal(error.message, 'Autosave helper failed: phase=cleanup status=null signal=null timeout=false');
    const [cause] = helperCauses.get(error);
    assert.equal(cause.code === 'ENOENT' && cause.path === missing, true, error.message);
    assert.equal(/PRIVATE_MISSING/.test(inspect(error) + JSON.stringify(error)), false);
    return true;
  });
});

test('request cleanup keeps both failures private and never masks a child exit', async () => {
  const directory = await hostHelper('cleanup-setup', () => mkdtemp(join(scratch, 'PRIVATE_UNLINK_')));
  try {
    await assert.rejects(removeRequest(directory), error => {
      assert.equal(error.message, 'Autosave helper failed: phase=cleanup status=null signal=null timeout=false');
      assert.equal(helperCauses.get(error)[0].path === directory, true, error.message);
      assert.equal(/PRIVATE_UNLINK_/.test(inspect(error) + JSON.stringify(error)), false);
      return true;
    });
    let primary;
    await assert.rejects(store('save', { state: presentation(19) }), error => {
      assert.equal(error.message, 'Autosave helper failed: phase=save status=1 signal=null timeout=false');
    const [child] = helperCauses.get(error);
    assert.equal(child.code === 1, true, error.message);
    assert.equal(missingRevision.test(child.stderr), true, error.message);
    primary = error;
      return true;
    });
    await assert.rejects(removeRequest(directory, primary), error => {
      assert.match(error.message, /phase=save status=1 .*; Autosave helper failed: phase=cleanup /);
      const [child, cleanup] = helperCauses.get(error);
      assert.equal(child === helperCauses.get(primary)[0], true, error.message);
      assert.equal(cleanup.path === directory, true, error.message);
      assert.equal(/PRIVATE_UNLINK_|expected_revision|Traceback/.test(inspect(error) + JSON.stringify(error)), false);
      return true;
    });
  } finally {
    await rm(directory, { recursive: true }).catch(error => recordFailure('cleanup', error));
  }
});

test('installed assets render edits literally and persist only on an explicit host save', async () => {
  assert.equal(await cdp.evaluate('getComputedStyle(view.element).display'), 'grid');
  assert.equal(await cdp.evaluate("getComputedStyle(document.querySelector('main')).display"), 'block');
  await hostHelper('draft-check', async () => {
    assert.equal(await cdp.evaluate("document.querySelector('[role=status]').textContent"), 'Presentation not saved');
  });
  assert.equal(loadCalls, 1, 'The host loaded once; construction performs no I/O.');
  assert.equal((await fetch(origin + '/src/plaina/web/autosave.js')).status, 404);
  const state = presentation(-125.5);
  state.selected_node = '<img src=x onerror=alert(1)>';
  await editText(JSON.stringify(state));
  await delay(160); // More than the configured debounce interval, with saving disabled.
  assert.equal(saveCalls.length, 0);
  assert.equal(await cdp.evaluate('document.querySelectorAll("img").length'), 0);
  await hostHelper('draft-check', async () => {
    assert.deepEqual(await cdp.evaluate('view.readDraft().state'), state);
    assert.match(await cdp.evaluate("document.querySelector('[role=status]').textContent"), /Unsaved/);
  });
  await click('#save');
  assert.equal(await cdp.evaluate('saved'), true);
  const disk = await persisted();
  await hostHelper('view-check', async () => {
    assert.equal(disk.format, 'plaina.view-state');
    assert.equal(disk.version, 1);
    assert.deepEqual(disk.state, state);
    assert.match(disk.revision, /^[a-f0-9]{32}$/);
    assert.deepEqual(saveCalls[0], { state, expected_revision: null, fail: false });
  });
  assert.equal(await cdp.evaluate('view.readDraft().dirty'), false);
  await hostHelper('draft-check', async () => {
    assert.deepEqual(await cdp.evaluate('host.errors'), []);
  });
  await unchangedWorkspace();
});

test('explicit save can create a snapshot of unchanged defaults', async () => {
  assert.equal(await cdp.evaluate('view.requestSave()'), true);
  await hostHelper('view-check', async () => {
    assert.deepEqual((await persisted()).state, { tabs: [], active_tab: null, selected_node: null,
      viewport: { x: 0, y: 0, zoom: 1 }, panels: {} });
  });
  assert.equal(saveCalls.length, 1);
});

for (const automatic of [false, true]) {
  test(`a near-limit saved presentation remains editable in its own formatting via ${automatic ? 'debounce' : 'Save'}`, async () => {
    const tabs = Array.from({ length: 250 }, (_, index) => String(index).padStart(3, '0') + 't'.repeat(253));
    const original = { tabs, active_tab: null, selected_node: null,
      viewport: { x: 0, y: 0, zoom: 1 }, panels: {} };
    const expected = { tabs, active_tab: null, selected_node: null,
      viewport: { x: 1, y: 0, zoom: 1 }, panels: {} };
    const baseline = await store('save', { state: original, expected_revision: null });
    await hostHelper('view-check', async () => {
      assert.deepEqual(baseline.state, original, 'The real store must accept the boundary fixture.');
    });
    const bytes = await viewBytes();
    assert.ok(bytes.length < 65_536);
    assert.ok(Buffer.byteLength(JSON.stringify(original)) < 65_536);
    await cdp.evaluate(`(async () => {
      view.destroy(); window.view = createView({ snapshot: await api('load') });
      document.querySelector('main').prepend(view.element);
    })()`);
    const text = await cdp.evaluate('view.readDraft().text');
    await hostHelper('draft-check', async () => {
      assert.equal(text, JSON.stringify(original, null, 2));
      assert.ok(Buffer.byteLength(text) > 65_536, 'The component formatting exceeds the compact-state budget.');
    });
    assert.equal(saveCalls.length, 0);
    await unchangedWorkspace();
    if (automatic) await click('#enable');
    await cdp.evaluate(`(() => {
      const editor = view.element.querySelector('textarea');
      const start = editor.value.indexOf('"x": 0') + 5;
      editor.focus(); editor.setSelectionRange(start, start + 1);
    })()`);
    const before = await cdp.evaluate('editorInputEvents');
    await cdp.call('Input.insertText', { text: '1' });
    assert.equal(await cdp.evaluate('editorInputEvents'), before + 1);
    await hostHelper('view-check', async () => {
      assert.deepEqual(await cdp.evaluate('view.readDraft()'), {
        state: expected, text: JSON.stringify(expected, null, 2), revision: 1,
        expectedRevision: baseline.revision, dirty: true, error: null,
      });
    });
    if (!automatic) {
      await delay(160);
      assert.equal(saveCalls.length, 0);
      await hostHelper('view-check', async () => {
        assert.deepEqual(await readFile(join(workspace, '.plaina/view.json')), bytes);
      });
      await click('#save');
      assert.equal(await cdp.evaluate('saved'), true);
    }
    await until(() => cdp.evaluate('!view.readDraft().dirty'), 'The near-limit edit did not save.');
    const saved = await persisted();
    await hostHelper('view-check', async () => {
      assert.deepEqual(saved.state, expected);
      assert.notEqual(saved.revision, baseline.revision);
      assert.equal(saveCalls.length, 1);
      assert.deepEqual(saveCalls[0], { state: expected, expected_revision: baseline.revision, fail: false });
    });
    await cdp.evaluate(`(async () => {
      view.destroy(); window.view = createView({ snapshot: await api('load'), autosave: true });
      document.querySelector('main').prepend(view.element);
    })()`);
    await hostHelper('draft-check', async () => {
      assert.deepEqual(await cdp.evaluate('view.readDraft().state'), expected);
    });
    assert.equal(await cdp.evaluate('view.restore()'), true);
    await delay(160);
    await hostHelper('view-check', async () => {
      assert.deepEqual(await persisted(), saved);
      assert.equal(saveCalls.length, 1);
      assert.deepEqual(await cdp.evaluate('host.errors'), []);
    });
    await unchangedWorkspace();
  });
}

for (const [index, [name, text]] of ambiguousDocuments.entries()) {
  const automatic = index % 2 === 1;
  test(`duplicate ${name} stays exact and unsaved until corrected via ${automatic ? 'debounce' : 'Save'}`, async () => {
    assert.equal(await cdp.evaluate('view.requestSave()'), true);
    const baseline = await persisted();
    const bytes = await viewBytes();
    if (automatic) await click('#enable');
    const oldRevision = await cdp.evaluate('view.readDraft().revision');
    const inputEvents = await editText(text);
    assert.ok(inputEvents > 0);
    await hostHelper('view-check', async () => {
      assert.deepEqual(await cdp.evaluate('view.readDraft()'), {
        state: null, text, revision: oldRevision + inputEvents, expectedRevision: baseline.revision,
        dirty: true, error: { code: 'invalid_state', operation: 'edit' },
      });
      assert.deepEqual(await cdp.evaluate('host.errors'),
        Array(inputEvents).fill({ code: 'invalid_state', operation: 'edit' }));
    });
    await unchangedWorkspace();
    await click('#save');
    assert.equal(await cdp.evaluate('saved'), false);
    await delay(160);
    assert.equal(saveCalls.length, 1);
    assert.equal(loadCalls, 1);
    assert.deepEqual(await cdp.evaluate('[host.saves.length, host.loads]'), [1, 0]);
    await hostHelper('view-check', async () => {
      assert.deepEqual(await readFile(join(workspace, '.plaina/view.json')), bytes);
    });
    await hostHelper('view-check', async () => {
      assert.equal((await persisted()).revision, baseline.revision);
      assert.deepEqual(await cdp.evaluate('view.readDraft()'), {
        state: null, text, revision: oldRevision + inputEvents, expectedRevision: baseline.revision,
        dirty: true, error: { code: 'invalid_state', operation: 'save' },
      });
      assert.deepEqual(await cdp.evaluate('host.errors.at(-1)'), { code: 'invalid_state', operation: 'save' });
      assert.doesNotMatch(await cdp.evaluate('document.body.textContent + JSON.stringify(host.errors)'),
        /DUPLICATE_DRAFT_SENTINEL|viewport|__proto__/);
    });
    await unchangedWorkspace();

    await editText(correctedText);
    await hostHelper('draft-check', async () => {
      assert.equal(await cdp.evaluate('view.readDraft().revision'), oldRevision + inputEvents + 1);
      assert.deepEqual(await cdp.evaluate('view.readDraft().state'), correctedState);
      assert.equal(await cdp.evaluate('view.readDraft().error'), null);
    });
    await unchangedWorkspace();
    if (!automatic) {
      await delay(160);
      assert.equal(saveCalls.length, 1);
      await click('#save');
      assert.equal(await cdp.evaluate('saved'), true);
    }
    await until(() => cdp.evaluate('!view.readDraft().dirty'), 'Corrected document did not save.');
    const saved = await persisted();
    await hostHelper('view-check', async () => {
      assert.deepEqual(saved.state, correctedState);
      assert.notEqual(saved.revision, baseline.revision);
      assert.deepEqual(saveCalls[1], { state: correctedState, expected_revision: baseline.revision, fail: false });
    });
    assert.equal(saveCalls.length, 2);
    await unchangedWorkspace();
    await cdp.evaluate(`(async () => {
      view.destroy(); window.view = createView({ snapshot: await api('load'), autosave: true });
      document.querySelector('main').prepend(view.element);
    })()`);
    await hostHelper('view-check', async () => {
      assert.deepEqual(await cdp.evaluate('view.readDraft().state'), correctedState);
      assert.equal(await cdp.evaluate('view.readDraft().expectedRevision'), saved.revision);
    });
    assert.equal(await cdp.evaluate('view.restore()'), true);
    await delay(160);
    assert.equal(saveCalls.length, 2);
    await hostHelper('view-check', async () => {
      assert.deepEqual(await persisted(), saved);
      assert.equal(await cdp.evaluate('Object.getPrototypeOf(view.readDraft().state.panels) === Object.prototype'), true);
      assert.equal(await cdp.evaluate('Object.prototype.inspector'), undefined);
    });
    await unchangedWorkspace();
  });
}

test('object-local names, JSON-looking strings and escaped punctuation remain valid', async () => {
  const text = String.raw`{"tabs":["page-notes","{\"x\":1,\"x\":2}"],"active_tab":"page-notes","selected_node":"braces }{, colon : quote \" backslash \\","viewport":{"x":5,"y":48,"zoom":1.25},"panels":{"x":true,"y":false,"__proto__":true,"a\"\\,{}:":false}}`;
  const expected = { tabs: ['page-notes', '{"x":1,"x":2}'], active_tab: 'page-notes',
    selected_node: 'braces }{, colon : quote " backslash \\', viewport: { x: 5, y: 48, zoom: 1.25 },
    panels: { x: true, y: false, ['__proto__']: true, 'a"\\,{}:': false } };
  await editText(text);
  await hostHelper('draft-check', async () => {
    assert.deepEqual(await cdp.evaluate('view.readDraft().state'), expected);
    assert.equal(await cdp.evaluate('view.readDraft().text'), text);
    assert.deepEqual(await cdp.evaluate('host.errors'), []);
  });
  await unchangedWorkspace();
  await click('#save');
  assert.equal(await cdp.evaluate('saved'), true);
  await hostHelper('view-check', async () => {
    assert.deepEqual((await persisted()).state, expected);
    assert.equal(await cdp.evaluate('view.restore()'), true);
    assert.deepEqual(await cdp.evaluate('view.readDraft().state'), expected);
  });
  assert.equal(saveCalls.length, 1);
  await unchangedWorkspace();
});

test('editor JSON limits and atomic programmatic edits retain their existing contracts', async () => {
  const invalidTexts = [
    'null', '[]', '{"viewport":{"x":1e400}}',
    '{"a":{"b":{"c":{"d":{"e":{"f":{"g":{"h":{"i":0}}}}}}}}}',
    '{"items":[' + Array(4096).fill('0').join(',') + ']}',
    '{"text":"' + 'é'.repeat(33_000) + '"}',
  ];
  for (const text of invalidTexts) {
    const revision = await cdp.evaluate('view.readDraft().revision');
    await editText(text);
    await hostHelper('draft-check', async () => {
      assert.deepEqual(await cdp.evaluate('view.readDraft()'), {
        state: null, text, revision: revision + 1, expectedRevision: null, dirty: true,
        error: { code: 'invalid_state', operation: 'edit' },
      });
    });
    assert.equal(await cdp.evaluate('view.requestSave()'), false);
  }
  await editText(correctedText);
  const draft = await cdp.evaluate('view.readDraft()');
  const rejected = await cdp.evaluate(`(() => {
    const deep = {}; let cursor = deep;
    for (let i = 0; i < 9; i++) { cursor.child = {}; cursor = cursor.child; }
    const cycle = {}; cycle.self = cycle;
    return [null, [], {x: Infinity}, {x: NaN}, {x: undefined}, {x: new Date()},
      {items: Array(4096).fill(0)}, {text: 'é'.repeat(33000)}, deep, cycle].map(value => {
        try { view.editDraft(value); return false; } catch (error) { return error instanceof TypeError; }
      });
  })()`);
  assert.deepEqual(rejected, Array(10).fill(true));
  await hostHelper('draft-check', async () => {
    assert.deepEqual(await cdp.evaluate('view.readDraft()'), draft, 'Rejected programmatic values cannot replace the buffer.');
  });
  assert.equal(saveCalls.length, 0);
  assert.equal(loadCalls, 1);
  await unchangedWorkspace();
});

test('the separate raw-text budget accepts formatting and retains an over-budget draft without publishing', async () => {
  assert.equal(await cdp.evaluate('view.requestSave()'), true);
  const baseline = await persisted();
  const bytes = await viewBytes();
  const text = correctedText + ' '.repeat(1_048_576 - Buffer.byteLength(correctedText));
  assert.equal(await editText(text), 1);
  await hostHelper('draft-check', async () => {
    assert.deepEqual(await cdp.evaluate('view.readDraft().state'), correctedState);
    assert.equal(await cdp.evaluate('view.readDraft().error'), null);
    assert.equal(await cdp.evaluate('view.readDraft().text'), text);
  });
  // Input.insertText appends one byte to the actual editor selection.
  await cdp.call('Input.insertText', { text: ' ' });
  await hostHelper('view-check', async () => {
    assert.deepEqual(await cdp.evaluate('view.readDraft()'), {
      state: null, text: text + ' ', revision: 2, expectedRevision: baseline.revision,
      dirty: true, error: { code: 'invalid_state', operation: 'edit' },
    });
  });
  await click('#enable');
  assert.equal(await cdp.evaluate('view.requestSave()'), false);
  await delay(160);
  assert.equal(saveCalls.length, 1);
  assert.equal(loadCalls, 1);
  await hostHelper('view-check', async () => {
    assert.deepEqual(await readFile(join(workspace, '.plaina/view.json')), bytes);
  });
  await hostHelper('view-check', async () => {
    assert.deepEqual(await persisted(), baseline);
    assert.deepEqual(await cdp.evaluate('host.errors'), [
      { code: 'invalid_state', operation: 'edit' }, { code: 'invalid_state', operation: 'save' },
    ]);
  });
  await unchangedWorkspace();
});

test('host-enabled debounce coalesces edits and each later equal edit gets a new persisted revision', async () => {
  await click('#enable');
  assert.equal(saveCalls.length, 0, 'Enabling without a local edit does not save.');
  await cdp.evaluate(`(() => {
    const next = ${JSON.stringify(presentation(1))};
    view.editDraft(next); next.viewport.x = 2; view.editDraft(next);
    next.viewport.x = 3; view.editDraft(next);
    next.viewport.x = 99;
  })()`);
  assert.equal(await cdp.evaluate('host.saves.length'), 0);
  await until(() => cdp.evaluate('!view.readDraft().dirty'), 'Debounced save did not finish.');
  assert.equal(saveCalls.length, 1);
  const first = await persisted();
  await hostHelper('view-check', async () => {
    assert.deepEqual(first.state, presentation(3), 'The buffer detaches caller-owned objects.');
  });
  const oldLocal = await cdp.evaluate('view.readDraft().revision');
  await cdp.evaluate('view.editDraft(view.readDraft().state)');
  assert.equal(await cdp.evaluate('view.readDraft().revision'), oldLocal + 1);
  await until(() => cdp.evaluate('!view.readDraft().dirty'), 'Equal-byte edit was lost.');
  const second = await persisted();
  await hostHelper('view-check', async () => {
    assert.deepEqual(second.state, first.state);
    assert.notEqual(second.revision, first.revision);
    assert.equal(saveCalls.length, 2);
    assert.equal(saveCalls[1].expected_revision, first.revision);
  });
  await unchangedWorkspace();
});

test('a save acknowledgement cannot mark an equal-byte newer local revision saved', async () => {
  await cdp.evaluate(`host.holdSave = true; view.editDraft(${JSON.stringify(presentation(7))}); window.first = view.requestSave(); void 0`);
  await until(() => cdp.evaluate('!!host.releaseSave'), 'Save did not reach its barrier.');
  await cdp.evaluate('view.editDraft(view.readDraft().state); host.releaseSave()');
  assert.equal(await cdp.evaluate('first'), true);
  assert.equal(await cdp.evaluate('view.readDraft().dirty'), true);
  const first = await persisted();
  assert.equal(await cdp.evaluate('view.requestSave()'), true);
  assert.equal(await cdp.evaluate('view.readDraft().dirty'), false);
  const second = await persisted();
  await hostHelper('view-check', async () => {
    assert.deepEqual(first.state, second.state);
    assert.notEqual(first.revision, second.revision);
  });
});

test('edits during a slow save coalesce into one later revision-checked save', async () => {
  await cdp.evaluate(`host.holdSave = true; view.editDraft(${JSON.stringify(presentation(10))}); window.first = view.requestSave(); void 0`);
  await until(() => cdp.evaluate('!!host.releaseSave'), 'Save did not reach its barrier.');
  await cdp.evaluate(`view.setAutosave(true); view.editDraft(${JSON.stringify(presentation(20))});
    view.editDraft(${JSON.stringify(presentation(30))})`);
  await delay(160); // Let the newer debounce expire while the first save is held.
  assert.equal(await cdp.evaluate('host.saves.length'), 1, 'No concurrent publication.');
  await cdp.evaluate('host.releaseSave()');
  await until(() => cdp.evaluate('host.saves.length === 2 && !view.readDraft().dirty'), 'Newer draft was not saved.');
  assert.equal(saveCalls.length, 2);
  await hostHelper('view-check', async () => {
    assert.deepEqual((await persisted()).state, presentation(30));
    assert.notEqual(saveCalls[1].expected_revision, null);
  });
});

test('Save for invalid current text reports failure while an older valid save succeeds', async () => {
  await cdp.evaluate(`host.holdSave = true; view.editDraft(${JSON.stringify(presentation(10))}); window.first = view.requestSave(); void 0`);
  await until(() => cdp.evaluate('!!host.releaseSave'), 'Save did not reach its barrier.');
  await editText('{"tabs":');
  await click('#save');
  await cdp.evaluate('host.releaseSave()');
  assert.equal(await cdp.evaluate('first'), true, 'The captured valid draft was published.');
  assert.equal(await cdp.evaluate('saved'), false, 'The invalid current draft was not saved.');
  assert.equal(saveCalls.length, 1);
  await hostHelper('view-check', async () => {
    assert.deepEqual((await persisted()).state, presentation(10));
    const draft = await cdp.evaluate('view.readDraft()');
    assert.equal(draft.text, '{"tabs":');
    assert.equal(draft.state, null);
    assert.equal(draft.dirty, true);
    assert.deepEqual(draft.error, { code: 'invalid_state', operation: 'save' });
    assert.deepEqual(await cdp.evaluate('host.errors.at(-1)'), draft.error);
    assert.match(await cdp.evaluate("document.querySelector('[role=status]').textContent"), /Correct the draft/);
  });
  await unchangedWorkspace();
});

test('a queued explicit Save reports failure when a later invalid edit prevents its follow-up', async () => {
  await cdp.evaluate(`host.holdSave = true; view.editDraft(${JSON.stringify(presentation(10))}); window.first = view.requestSave(); void 0`);
  await until(() => cdp.evaluate('!!host.releaseSave'), 'Save did not reach its barrier.');
  await editText(JSON.stringify(presentation(20)));
  await click('#save');
  await editText('{"tabs":');
  await cdp.evaluate('host.releaseSave()');
  assert.equal(await cdp.evaluate('first'), true);
  assert.equal(await cdp.evaluate('saved'), false, 'Success of the older publication cannot satisfy a cancelled follow-up.');
  assert.equal(saveCalls.length, 1);
  await hostHelper('view-check', async () => {
    assert.deepEqual((await persisted()).state, presentation(10));
    assert.equal(await cdp.evaluate('view.readDraft().text'), '{"tabs":');
    assert.equal(await cdp.evaluate('view.readDraft().dirty'), true);
    assert.deepEqual(await cdp.evaluate('host.errors.at(-1)'), { code: 'invalid_state', operation: 'edit' });
  });
  await unchangedWorkspace();
});

test('late valid acknowledgement cannot save a duplicate draft or its cancelled queued request', async () => {
  assert.equal(await cdp.evaluate('view.requestSave()'), true);
  const baseline = await persisted();
  await cdp.evaluate(`host.holdSave = true; view.editDraft(${JSON.stringify(presentation(10))});
    window.first = view.requestSave(); void 0`);
  await until(() => cdp.evaluate('!!host.releaseSave'), 'Save did not reach its barrier.');
  await click('#enable');
  await editText(correctedText);
  await click('#save');
  await cdp.evaluate('window.queuedSave = saved; void 0');
  await delay(160); // An automatic request is also due while publication is held.
  const before = await cdp.evaluate('view.readDraft().revision');
  const text = ambiguousDocuments[3][1];
  await editText(text);
  await hostHelper('view-check', async () => {
    assert.deepEqual(await cdp.evaluate('view.readDraft()'), {
      state: null, text, revision: before + 1, expectedRevision: baseline.revision,
      dirty: true, error: { code: 'invalid_state', operation: 'edit' },
    });
  });
  await click('#save');
  assert.equal(await cdp.evaluate('saved'), false, 'Invalid Save must settle while the older save is still held.');
  await hostHelper('view-check', async () => {
    assert.deepEqual(await persisted(), baseline);
  });
  assert.equal(saveCalls.length, 1, 'Only the baseline has reached storage.');
  assert.equal(await cdp.evaluate('host.saves.length'), 2, 'One captured valid save is held.');
  await unchangedWorkspace();
  await cdp.evaluate('host.releaseSave()');
  assert.equal(await cdp.evaluate('first'), true);
  assert.equal(await cdp.evaluate('queuedSave'), false);
  await delay(160);
  const saved = await persisted();
  await hostHelper('view-check', async () => {
    assert.deepEqual(saved.state, presentation(10));
    assert.notEqual(saved.revision, baseline.revision);
    assert.deepEqual(await cdp.evaluate('view.readDraft()'), {
      state: null, text, revision: before + 1, expectedRevision: saved.revision,
      dirty: true, error: { code: 'invalid_state', operation: 'save' },
    });
    assert.equal(saveCalls.length, 2);
    assert.equal(loadCalls, 1);
    assert.deepEqual(await cdp.evaluate('host.errors'), [
      { code: 'invalid_state', operation: 'edit' }, { code: 'invalid_state', operation: 'save' },
    ]);
  });
  await unchangedWorkspace();
});

test('a newer edit resets the debounce of an automatic follow-up queued during a slow save', async () => {
  await cdp.evaluate(`view.destroy(); window.view = createView({ debounceMs: 1000 });
    document.querySelector('main').prepend(view.element);
    host.holdSave = true; view.editDraft(${JSON.stringify(presentation(10))}); window.first = view.requestSave(); void 0`);
  await until(() => cdp.evaluate('!!host.releaseSave'), 'Save did not reach its barrier.');
  await cdp.evaluate(`view.setAutosave(true); view.editDraft(${JSON.stringify(presentation(20))});
    new Promise(resolve => setTimeout(resolve, 1100))`);
  assert.equal(await cdp.evaluate('host.saves.length'), 1, 'The expired automatic request waits for the active save.');
  await cdp.evaluate(`host.lastEditAt = performance.now(); view.editDraft(${JSON.stringify(presentation(30))}); host.releaseSave()`);
  assert.equal(await cdp.evaluate('first'), true);
  await until(() => cdp.evaluate('host.saves.length === 2 && !view.readDraft().dirty'), 'The newer debounce did not publish.');
  const elapsed = await cdp.evaluate('host.saves[1].startedAt - host.lastEditAt');
  assert.ok(elapsed >= 995, `The newer edit must get its full 1000 ms debounce; observed ${elapsed} ms.`);
  assert.equal(saveCalls.length, 2);
  await hostHelper('view-check', async () => {
    assert.deepEqual(saveCalls.map(call => call.state), [presentation(10), presentation(30)]);
    const disk = await persisted();
    assert.deepEqual(disk.state, presentation(30));
    assert.notEqual(saveCalls[1].expected_revision, null);
    assert.notEqual(saveCalls[1].expected_revision, disk.revision);
    assert.deepEqual(await cdp.evaluate('host.errors'), []);
  });
  await unchangedWorkspace();
});

test('an explicit follow-up saves immediately while a newer automatic debounce is pending', async () => {
  await cdp.evaluate(`view.destroy(); window.view = createView({ debounceMs: 60000 });
    document.querySelector('main').prepend(view.element);
    host.holdSave = true; view.editDraft(${JSON.stringify(presentation(10))}); window.first = view.requestSave(); void 0`);
  await until(() => cdp.evaluate('!!host.releaseSave'), 'Save did not reach its barrier.');
  await cdp.evaluate(`view.setAutosave(true); view.editDraft(${JSON.stringify(presentation(20))})`);
  await click('#save');
  await cdp.evaluate(`view.editDraft(${JSON.stringify(presentation(30))}); host.releaseSave()`);
  // CDP's bounded wait is far shorter than this autosave interval.
  assert.equal(await cdp.evaluate('saved'), true);
  assert.equal(await cdp.evaluate('first'), true);
  assert.equal(saveCalls.length, 2);
  await hostHelper('view-check', async () => {
    assert.deepEqual((await persisted()).state, presentation(30));
  });
  assert.equal(await cdp.evaluate('view.readDraft().dirty'), false);
  await unchangedWorkspace();
});

test('a real stale revision keeps the local draft and never overwrites the newer snapshot', async () => {
  assert.equal(await cdp.evaluate('view.requestSave()'), true);
  const base = await persisted();
  const remote = await store('save', { state: presentation(900), expected_revision: base.revision });
  const bytes = await viewBytes();
  await cdp.evaluate(`view.setAutosave(true); view.editDraft(${JSON.stringify(presentation(8))})`);
  await until(() => cdp.evaluate('host.errors.length === 1'), 'Conflict was not surfaced.');
  await hostHelper('draft-check', async () => {
    assert.deepEqual(await cdp.evaluate('host.errors'), [{ code: 'conflict', operation: 'save' }]);
    assert.deepEqual(await cdp.evaluate('view.readDraft().state'), presentation(8));
    assert.equal(await cdp.evaluate('view.readDraft().dirty'), true);
    assert.match(await cdp.evaluate("document.querySelector('[role=status]').textContent"), /reconcile/);
  });
  await hostHelper('view-check', async () => {
    assert.deepEqual(await readFile(join(workspace, '.plaina/view.json')), bytes);
  });
  await delay(160);
  assert.equal(saveCalls.length, 2, 'A conflict pauses automatic retries.');
  await hostHelper('view-check', async () => {
    assert.equal((await persisted()).revision, remote.revision);
    assert.equal(await cdp.evaluate('view.restore()'), false, 'Unsaved drafts require explicit discard.');
    assert.deepEqual(await cdp.evaluate('view.readDraft().state'), presentation(8));
  });
  // The host explicitly chooses the remote snapshot, then applies its reconciled draft.
  assert.equal(await cdp.evaluate('view.restore({ discardDraft: true })'), true);
  await hostHelper('draft-check', async () => {
    assert.deepEqual(await cdp.evaluate('view.readDraft().state'), presentation(900));
  });
  await cdp.evaluate(`view.editDraft(${JSON.stringify(presentation(908))})`);
  assert.equal(await cdp.evaluate('view.requestSave()'), true);
  await hostHelper('view-check', async () => {
    assert.deepEqual((await persisted()).state, presentation(908));
  });
  await unchangedWorkspace();
});

test('injected replacement failure retains both persisted bytes and the editable draft for an explicit retry', async () => {
  assert.equal(await cdp.evaluate('view.requestSave()'), true);
  const bytes = await viewBytes();
  await cdp.evaluate(`host.fail = true; view.setAutosave(true); view.editDraft(${JSON.stringify(presentation(42))})`);
  await until(() => cdp.evaluate('host.errors.length === 1'), 'Write failure was not surfaced.');
  await hostHelper('draft-check', async () => {
    assert.deepEqual(await cdp.evaluate('host.errors'), [{ code: 'io', operation: 'save' }]);
  });
  await hostHelper('view-check', async () => {
    assert.deepEqual(await readFile(join(workspace, '.plaina/view.json')), bytes);
  });
  await hostHelper('draft-check', async () => {
    assert.deepEqual(await cdp.evaluate('view.readDraft().state'), presentation(42));
    assert.equal(await cdp.evaluate('view.readDraft().dirty'), true);
    assert.match(await cdp.evaluate("document.querySelector('[role=status]').textContent"), /retry/);
    assert.doesNotMatch(await cdp.evaluate('document.body.textContent + JSON.stringify(host.errors)'), /PRIVATE_TEST_SENTINEL/);
  });
  await delay(160);
  assert.equal(saveCalls.length, 2, 'Write errors do not create a retry loop.');
  await cdp.evaluate('host.fail = false');
  assert.equal(await cdp.evaluate('view.requestSave()'), true);
  await hostHelper('view-check', async () => {
    assert.deepEqual((await persisted()).state, presentation(42));
  });
  await unchangedWorkspace();
});

for (const recovery of ['requestSave', 'setAutosave']) {
  test(`duplicate correction after a real write failure stays paused until ${recovery}`, async () => {
    assert.equal(await cdp.evaluate('view.requestSave()'), true);
    const baseline = await persisted();
    const bytes = await viewBytes();
    await cdp.evaluate(`host.fail = true; view.setAutosave(true); view.editDraft(${JSON.stringify(presentation(42))})`);
    await until(() => cdp.evaluate('host.errors.length === 1'), 'Write failure was not surfaced.');
    await hostHelper('draft-check', async () => {
      assert.deepEqual(await cdp.evaluate('host.errors'), [{ code: 'io', operation: 'save' }]);
    });
    await hostHelper('view-check', async () => {
      assert.deepEqual(await readFile(join(workspace, '.plaina/view.json')), bytes);
    });
    await cdp.evaluate('host.fail = false');
    const before = await cdp.evaluate('view.readDraft().revision');
    const text = ambiguousDocuments[0][1];
    const inputEvents = await editText(text);
    await hostHelper('view-check', async () => {
      assert.deepEqual(await cdp.evaluate('view.readDraft()'), {
        state: null, text, revision: before + inputEvents, expectedRevision: baseline.revision,
        dirty: true, error: { code: 'invalid_state', operation: 'edit' },
      });
    });
    assert.equal(await cdp.evaluate('view.requestSave()'), false);
    await delay(160);
    assert.equal(saveCalls.length, 2);
    assert.equal(loadCalls, 1);
    await unchangedWorkspace();
    await editText(correctedText);
    await delay(160);
    await hostHelper('view-check', async () => {
      assert.deepEqual(await cdp.evaluate('view.readDraft()'), {
        state: correctedState, text: correctedText, revision: before + inputEvents + 1, expectedRevision: baseline.revision,
        dirty: true, error: { code: 'io', operation: 'save' },
      });
    });
    assert.equal(saveCalls.length, 2, 'Correction must not unpause a failed save.');
    await hostHelper('view-check', async () => {
      assert.deepEqual(await readFile(join(workspace, '.plaina/view.json')), bytes);
    });
    await hostHelper('draft-check', async () => {
      assert.doesNotMatch(await cdp.evaluate('document.body.textContent + JSON.stringify(host.errors)'),
        /DUPLICATE_DRAFT_SENTINEL|PRIVATE_TEST_SENTINEL/);
    });
    await unchangedWorkspace();
    if (recovery === 'requestSave') {
      await click('#save');
      assert.equal(await cdp.evaluate('saved'), true);
    } else await cdp.evaluate('view.setAutosave(true)');
    await until(() => cdp.evaluate('!view.readDraft().dirty'), 'Explicit retry did not publish the correction.');
    const saved = await persisted();
    await hostHelper('view-check', async () => {
      assert.deepEqual(saved.state, correctedState);
      assert.notEqual(saved.revision, baseline.revision);
      assert.equal(saveCalls.length, 3);
      assert.deepEqual(saveCalls[2], { state: correctedState, expected_revision: baseline.revision, fail: false });
      assert.equal(await cdp.evaluate('view.restore()'), true);
      assert.deepEqual(await cdp.evaluate('view.readDraft().state'), correctedState);
      assert.deepEqual(await persisted(), saved);
    });
    await unchangedWorkspace();
  });

  test(`write failure stays paused across invalid and corrected edits until ${recovery}`, async () => {
    assert.equal(await cdp.evaluate('view.requestSave()'), true);
    const bytes = await viewBytes();
    const baseline = await persisted();
    await cdp.evaluate(`host.fail = true; view.setAutosave(true); view.editDraft(${JSON.stringify(presentation(42))})`);
    await until(() => cdp.evaluate('host.errors.length === 1'), 'Write failure was not surfaced.');
    await hostHelper('draft-check', async () => {
      assert.deepEqual(await cdp.evaluate('host.errors'), [{ code: 'io', operation: 'save' }]);
    });
    await cdp.evaluate('host.fail = false'); // Storage recovers, but the host has not retried.
    await editText('{"tabs":');
    await hostHelper('draft-check', async () => {
      assert.deepEqual(await cdp.evaluate('host.errors.at(-1)'), { code: 'invalid_state', operation: 'edit' });
    });
    await click('#save');
    assert.equal(await cdp.evaluate('saved'), false, 'Invalid text cannot authorize a storage retry.');
    await editText(JSON.stringify(presentation(43)));
    await delay(160); // More than the enabled debounce interval.
    assert.equal(saveCalls.length, 2, 'Correcting JSON must not retry the failed publication.');
    assert.equal(await cdp.evaluate('host.saves.length'), 2);
    await hostHelper('view-check', async () => {
      assert.deepEqual(await readFile(join(workspace, '.plaina/view.json')), bytes);
    });
    const draft = await cdp.evaluate('view.readDraft()');
    await hostHelper('view-check', async () => {
      assert.deepEqual(draft.state, presentation(43));
      assert.equal(draft.dirty, true);
      assert.equal(draft.expectedRevision, baseline.revision);
      assert.deepEqual(draft.error, { code: 'io', operation: 'save' });
      assert.match(await cdp.evaluate("document.querySelector('[role=status]').textContent"), /retry/);
    });
    if (recovery === 'requestSave') assert.equal(await cdp.evaluate('view.requestSave()'), true);
    else await cdp.evaluate('view.setAutosave(true)');
    await until(() => cdp.evaluate('!view.readDraft().dirty'), 'Explicit recovery did not save.');
    assert.equal(saveCalls.length, 3);
    await hostHelper('view-check', async () => {
      assert.equal(saveCalls[2].expected_revision, baseline.revision);
      assert.deepEqual((await persisted()).state, presentation(43));
      assert.notEqual((await persisted()).revision, baseline.revision);
    });
    await unchangedWorkspace();
  });
}

test('correcting a local JSON error still allows enabled autosave without a storage failure', async () => {
  await click('#enable');
  await editText('{"tabs":');
  await delay(160);
  assert.equal(saveCalls.length, 0);
  await editText(JSON.stringify(presentation(44)));
  await until(() => cdp.evaluate('!view.readDraft().dirty'), 'Corrected local JSON was not saved.');
  assert.equal(saveCalls.length, 1);
  await hostHelper('view-check', async () => {
    assert.deepEqual((await persisted()).state, presentation(44));
    assert.equal(await cdp.evaluate('view.readDraft().error'), null);
  });
  await unchangedWorkspace();
});

test('reload and restore use the saved snapshot and never replay an unsaved draft or execution', async () => {
  await cdp.evaluate(`view.editDraft(${JSON.stringify(presentation(55))})`);
  assert.equal(await cdp.evaluate('view.requestSave()'), true);
  const saved = await persisted();
  await cdp.evaluate(`view.editDraft(${JSON.stringify(presentation(99))})`);
  await cdp.call('Page.reload');
  await until(() => cdp.evaluate('document.readyState === "complete" && !window.view'), 'Page did not reload.');
  await cdp.evaluate(`(async () => {
    const {createAutosaveView} = await import('/autosave.js');
    const load = async () => (await fetch('/load', {method:'POST'})).json();
    window.view = createAutosaveView({ snapshot: await load(), load,
      save() { throw Error('Restore must not save'); }, autosave:true });
    document.querySelector('main').append(view.element);
  })()`);
  await hostHelper('draft-check', async () => {
    assert.deepEqual(await cdp.evaluate('view.readDraft().state'), presentation(55));
  });
  assert.equal(await cdp.evaluate('view.restore()'), true);
  await delay(160);
  assert.equal(saveCalls.length, 1);
  await hostHelper('view-check', async () => {
    assert.equal((await persisted()).revision, saved.revision);
  });
  await unchangedWorkspace();
});

test('an edit made while a restore is pending supersedes the old load result', async () => {
  await cdp.evaluate('host.holdLoad = true; window.restored = view.restore(); void 0');
  await until(() => cdp.evaluate('!!host.releaseLoad'), 'Load did not reach its barrier.');
  await cdp.evaluate(`view.editDraft(${JSON.stringify(presentation(77))}); host.releaseLoad()`);
  assert.equal(await cdp.evaluate('restored'), false);
  await hostHelper('draft-check', async () => {
    assert.deepEqual(await cdp.evaluate('view.readDraft().state'), presentation(77));
    assert.deepEqual(await cdp.evaluate('host.errors'), [{ code: 'superseded', operation: 'restore' }]);
  });
  assert.equal(saveCalls.length, 0);
});

test('invalid editor JSON and store validation failures remain recoverable without saving invalid data', async () => {
  await editText('{"tabs":');
  await hostHelper('draft-check', async () => {
    assert.equal(await cdp.evaluate('view.readDraft().text'), '{"tabs":');
  });
  assert.equal(await cdp.evaluate('view.requestSave()'), false);
  assert.equal(saveCalls.length, 0);
  await editText('{"unknown":"PRIVATE_TEST_SENTINEL"}');
  assert.equal(await cdp.evaluate('view.requestSave()'), false);
  await hostHelper('draft-check', async () => {
    assert.deepEqual(await cdp.evaluate('host.errors.at(-1)'), { code: 'invalid_state', operation: 'save' });
    assert.deepEqual(await cdp.evaluate('view.readDraft().state'), { unknown: 'PRIVATE_TEST_SENTINEL' });
    assert.doesNotMatch(await cdp.evaluate("document.querySelector('[role=status]').textContent"), /PRIVATE_TEST_SENTINEL/);
  });
  await hostHelper('view-absence', async () => {
    await assert.rejects(readFile(join(workspace, '.plaina/view.json')), { code: 'ENOENT' });
  });
  await editText(JSON.stringify(presentation(88)));
  assert.equal(await cdp.evaluate('view.requestSave()'), true);
  await hostHelper('view-check', async () => {
    assert.deepEqual((await persisted()).state, presentation(88));
  });
});

test('disabling autosave and destroying a view cancel scheduled publication', async () => {
  await cdp.evaluate(`view.setAutosave(true); view.editDraft(${JSON.stringify(presentation(1))}); view.setAutosave(false)`);
  await delay(160);
  assert.equal(saveCalls.length, 0);
  await cdp.evaluate('view.setAutosave(true); view.destroy()');
  await delay(160);
  assert.equal(saveCalls.length, 0);
  assert.equal(await cdp.evaluate('view.requestSave()'), false);
  assert.equal(await cdp.evaluate('view.readDraft().dirty'), true, 'Destroying does not save or clear the host-readable buffer.');
  await unchangedWorkspace();
});

test('mounted views keep independent drafts and retained destroyed editors cannot publish', async () => {
  await cdp.evaluate(`view.element.id = 'first'; window.other = createView(); other.element.id = 'second';
    document.querySelector('main').prepend(other.element)`);
  await editText(ambiguousDocuments[2][1], '#first textarea');
  const invalid = await cdp.evaluate('view.readDraft()');
  await editText(correctedText, '#second textarea');
  await hostHelper('draft-check', async () => {
    assert.deepEqual(await cdp.evaluate('view.readDraft()'), invalid);
    assert.deepEqual(await cdp.evaluate('other.readDraft().state'), correctedState);
    assert.equal(await cdp.evaluate('other.readDraft().revision'), 1);
  });
  assert.equal(saveCalls.length, 0);
  assert.equal(loadCalls, 1);
  await unchangedWorkspace();
  assert.equal(await cdp.evaluate('other.requestSave()'), true);
  const saved = await persisted();
  const bytes = await viewBytes();
  await hostHelper('view-check', async () => {
    assert.deepEqual(saved.state, correctedState);
    assert.deepEqual(await cdp.evaluate('view.readDraft()'), invalid, 'Saving another view cannot settle this draft.');
  });
  await unchangedWorkspace();
  await cdp.evaluate(`window.retained = view.element.querySelector('textarea');
    window.retainedOther = other.element.querySelector('textarea');
    view.setAutosave(true); other.setAutosave(true)`);
  await editText(ambiguousDocuments[4][1], '#second textarea');
  const otherRevision = await cdp.evaluate('other.readDraft().revision');
  await cdp.evaluate(`view.destroy(); other.destroy();
    retained.id = 'retained'; retainedOther.id = 'retained-other';
    document.querySelector('main').prepend(retained, retainedOther)`);
  await editText(correctedText, '#retained');
  await editText(correctedText, '#retained-other');
  // These real input events reach retained DOM elements after listener removal.
  await hostHelper('draft-check', async () => {
    assert.equal(await cdp.evaluate('view.readDraft().revision'), invalid.revision);
    assert.equal(await cdp.evaluate('other.readDraft().revision'), otherRevision);
    assert.equal(await cdp.evaluate('view.readDraft().state'), null);
    assert.equal(await cdp.evaluate('other.readDraft().state'), null);
  });
  assert.equal(await cdp.evaluate('view.requestSave()'), false);
  assert.equal(await cdp.evaluate('other.requestSave()'), false);
  await cdp.evaluate('view.setAutosave(true); other.setAutosave(true)');
  await delay(160);
  assert.equal(saveCalls.length, 1);
  assert.equal(loadCalls, 1);
  await hostHelper('view-check', async () => {
    assert.deepEqual(await readFile(join(workspace, '.plaina/view.json')), bytes);
  });
  await hostHelper('view-check', async () => {
    assert.deepEqual(await persisted(), saved);
    assert.deepEqual(await cdp.evaluate('host.errors'), [
      { code: 'invalid_state', operation: 'edit' }, { code: 'invalid_state', operation: 'edit' },
    ]);
  });
  await unchangedWorkspace();
});
