import assert from 'node:assert/strict';
import { after, afterEach, before, test } from 'node:test';
import { createServer } from 'node:http';
import { createHash } from 'node:crypto';
import { access, mkdir, mkdtemp, readFile, rm } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join, resolve } from 'node:path';
import { spawn } from 'node:child_process';
import { once } from 'node:events';
import { fileURLToPath } from 'node:url';
import { isDeepStrictEqual } from 'node:util';

const assets = process.env.PLAINA_COMPONENT_ASSETS || fileURLToPath(new URL('../../src/plaina/web/', import.meta.url));
const scratch = resolve(process.env.PLAINA_TEST_TMPDIR || (process.platform === 'win32' ? 'C:/tmp' : tmpdir()));
let server, browser, profile, cdp, origin, browserExited;
const browserErrors = [];
const unexpectedRequests = [];

class CDP {
  constructor(socket) { this.socket = socket; this.id = 0; this.pending = new Map(); socket.addEventListener('message', event => { const message = JSON.parse(event.data); if (message.method === 'Runtime.exceptionThrown') browserErrors.push(message.params.exceptionDetails.text); const pending = this.pending.get(message.id); if (!pending) return; this.pending.delete(message.id); message.error ? pending.reject(new Error(JSON.stringify(message.error))) : pending.resolve(message.result); }); }
  call(method, params = {}) { const id = ++this.id; return new Promise((resolve, reject) => { const timer = setTimeout(() => { this.pending.delete(id); reject(new Error(`Timed out: ${method}`)); }, 8000); this.pending.set(id, { resolve: value => { clearTimeout(timer); resolve(value); }, reject: error => { clearTimeout(timer); reject(error); } }); this.socket.send(JSON.stringify({ id, method, params })); }); }
  async evaluate(expression) { const result = await this.call('Runtime.evaluate', { expression, awaitPromise: true, returnByValue: true }); if (result.exceptionDetails) throw new Error(result.exceptionDetails.exception?.description || result.exceptionDetails.text); return result.result.value; }
}
const waitFor = async (fn) => { const end = Date.now() + 8000; while (Date.now() < end) { if (await fn()) return; await new Promise(resolve => setTimeout(resolve, 20)); } throw new Error('Browser condition timed out.'); };

async function executable() {
  const candidates = process.platform === 'win32' ? ['C:/Program Files/Google/Chrome/Application/chrome.exe', 'C:/Program Files (x86)/Microsoft/Edge/Application/msedge.exe'] : ['/usr/bin/chromium', '/usr/bin/chromium-browser', '/usr/bin/google-chrome'];
  if (process.env.PLAINA_BROWSER) { await access(process.env.PLAINA_BROWSER); return process.env.PLAINA_BROWSER; }
  for (const candidate of candidates) { try { await access(candidate); return candidate; } catch {} }
  throw new Error('Headless browser prerequisite missing. Set PLAINA_BROWSER to a Chromium executable.');
}

before(async () => {
  const source = await readFile(join(assets, 'canvas.js')); const css = await readFile(join(assets, 'canvas.css'));
  console.log(`Canvas assets: ${resolve(assets)}; canvas.js sha256=${createHash('sha256').update(source).digest('hex')}; canvas.css sha256=${createHash('sha256').update(css).digest('hex')}`);
  server = createServer((request, response) => {
    const files = {'/canvas.js': [source, 'text/javascript'], '/canvas.css': [css, 'text/css']};
    files[selectionPath] = [selectionPage, 'text/html'];
    if (files[request.url]) { response.writeHead(200, {'Content-Type': files[request.url][1]}); response.end(files[request.url][0]); }
    else if (request.url === '/') {
      response.writeHead(200, {'Content-Type': 'text/html'});
      response.end('<!doctype html><meta charset="utf-8"><link rel="icon" href="data:,"><link rel="stylesheet" href="/canvas.css"><style>body{margin:0}main{position:absolute;left:40px;top:30px;width:900px;height:700px}</style><main id="one"></main>');
    } else { unexpectedRequests.push(request.url); response.writeHead(404).end(); }
  });
  server.listen(0, '127.0.0.1'); await once(server, 'listening'); origin = `http://127.0.0.1:${server.address().port}`;
  await mkdir(scratch, {recursive: true});
  profile = await mkdtemp(join(scratch, 'plaina-canvas-browser-'));
  const browserPath = await executable();
  console.log(`Browser: ${browserPath}; Node: ${process.version}`);
  browser = spawn(browserPath, ['--headless=new', '--no-first-run', '--no-default-browser-check', '--disable-background-networking', '--remote-debugging-address=127.0.0.1', '--remote-debugging-port=0', `--user-data-dir=${profile}`, 'about:blank'], { windowsHide: true, stdio: 'ignore' });
  browserExited = once(browser, 'exit');
  await waitFor(async () => { try { const port = (await readFile(join(profile, 'DevToolsActivePort'), 'utf8')).split('\n')[0]; if (!/^\d+$/.test(port)) return false; const pages = await (await fetch(`http://127.0.0.1:${port}/json/list`)).json(); const socket = new WebSocket(pages.find(page => page.type === 'page').webSocketDebuggerUrl); await once(socket, 'open'); cdp = new CDP(socket); await cdp.call('Runtime.enable'); await cdp.call('Emulation.setDeviceMetricsOverride', {width: 1000, height: 800, deviceScaleFactor: 1, mobile: false}); return true; } catch { return false; } });
  console.log(`Chromium: ${JSON.stringify(await cdp.call('Browser.getVersion'))}`);
});

afterEach(() => { assert.deepEqual(browserErrors.splice(0), [], 'No uncaught browser errors'); assert.deepEqual(unexpectedRequests.splice(0), [], 'No implicit requests'); });
after(async () => {
  if (cdp) await cdp.call('Browser.close').catch(() => {});
  if (browser && browser.exitCode === null) browser.kill();
  if (browserExited) await browserExited;
  if (cdp) cdp.socket.close();
  if (server) await new Promise(resolve => server.close(resolve));
  if (profile) await rm(profile, {recursive: true, force: true, maxRetries: 3});
});

const graph = {nodes: [{id: 'source', label: 'Source', x: 80, y: 120, ports: [{id: 'out', label: 'Value', direction: 'out'}]}, {id: 'sink', label: 'Sink', x: 420, y: 120, ports: [{id: 'in', label: 'Input', direction: 'in'}]}], edges: []};
async function load({state = graph, hidden = false, onChange = 'value=>changes.push(value)', setup = ''} = {}) {
  await cdp.call('Page.navigate', {url: `${origin}/`}); await waitFor(() => cdp.evaluate(`document.readyState === 'complete'`));
  await cdp.evaluate(`(async () => { const {mountCanvas} = await import('/canvas.js'); window.mountCanvas=mountCanvas; window.changes=[]; window.runs=[]; window.input=${JSON.stringify(state)}; const container=document.querySelector('#one'); if (${hidden}) container.style.display='none'; ${setup}; window.view=mountCanvas({container, state:input, onChange:${onChange}, onRun:ids=>runs.push(ids)}); })()`);
  await waitFor(() => cdp.evaluate(`document.querySelector('.plaina-canvas') !== null`));
}
async function pointer(type, x, y, extra = {}) { return cdp.call('Input.dispatchMouseEvent', {type, x, y, button: extra.button || 'left', buttons: type === 'mouseReleased' ? 0 : 1, clickCount: type === 'mouseMoved' ? 0 : 1, ...extra}); }

async function point(selector) {
  return cdp.evaluate(`(()=>{const r=document.querySelector(${JSON.stringify(selector)}).getBoundingClientRect();return {x:r.left+r.width/2,y:r.top+r.height/2}})()`);
}
async function click(selector) {
  const p = await point(selector);
  await pointer('mousePressed', p.x, p.y);
  await pointer('mouseReleased', p.x, p.y);
}
async function drag(selector, dx, dy) {
  const p = await point(selector);
  await pointer('mousePressed', p.x, p.y);
  await pointer('mouseMoved', p.x + dx, p.y + dy);
  await pointer('mouseReleased', p.x + dx, p.y + dy);
}
async function key(key, code = key, options = {}) {
  const windowsVirtualKeyCode = {Enter:13,' ':32,Tab:9,Delete:46,Backspace:8,Escape:27,ArrowLeft:37,ArrowUp:38,ArrowRight:39,ArrowDown:40}[key];
  await cdp.call('Input.dispatchKeyEvent', {type:'keyDown', key, code, windowsVirtualKeyCode, ...(key === 'Enter' ? {text:'\r'} : {}), ...options});
  await cdp.call('Input.dispatchKeyEvent', {type:'keyUp', key, code, windowsVirtualKeyCode, modifiers:options.modifiers || 0});
}

async function tabToCard(id, tabs = 2) {
  await cdp.evaluate(`document.querySelector('#one .plaina-canvas-viewport').focus()`);
  for (let i = 0; i < tabs; i++) await key('Tab');
  assert.equal(await cdp.evaluate(`document.activeElement.matches('#one article[data-node="${id}"]')`), true);
}

async function assertWireEndpoints(output = 'out') {
  const geometry = await cdp.evaluate(`(()=>{const path=document.querySelector('.plaina-canvas-edge');const matrix=path.getScreenCTM();const start=path.getPointAtLength(0).matrixTransform(matrix),end=path.getPointAtLength(path.getTotalLength()).matrixTransform(matrix);const a=document.querySelector('[data-node="source"] [data-port="${output}"]').getBoundingClientRect(),b=document.querySelector('[data-node="sink"] .in').getBoundingClientRect();return {start:{x:start.x,y:start.y},end:{x:end.x,y:end.y},a:{x:a.right,y:a.top+a.height/2},b:{x:b.left,y:b.top+b.height/2}}})()`);
  assert.ok(Math.abs(geometry.start.y - geometry.a.y) < 1, JSON.stringify(geometry));
  assert.ok(Math.abs(geometry.end.y - geometry.b.y) < 1, JSON.stringify(geometry));
  assert.ok(Math.abs(geometry.start.x - geometry.a.x) < 2, JSON.stringify(geometry));
  assert.ok(Math.abs(geometry.end.x - geometry.b.x) < 2, JSON.stringify(geometry));
}

const savedGraph = {...graph, edges: [{id:'wire', source:{node:'source',port:'out'}, target:{node:'sink',port:'in'}}]};

const guardedGraph = structuredClone(savedGraph);
guardedGraph.nodes[0].details = {kind:'text', tags:['unsent draft']};
guardedGraph.nodes[0].ports[0].format = {type:'text'};
guardedGraph.nodes[0].ports.push({id:'other',label:'Other value',direction:'out',format:{type:'text'}});
guardedGraph.nodes[1].details = {kind:'display'};
guardedGraph.edges[0].details = {label:'Authored connection'};

async function observeKeys(selector) {
  await cdp.evaluate(`document.querySelector('#one .plaina-canvas-viewport').focus()`);
  // Real Tab input establishes browser focus before observing selection; an
  // inactive page can defer focusin after a programmatic focus() until input.
  for (let tabs = 0; tabs < 10; tabs++) {
    await key('Tab');
    if (await cdp.evaluate(`document.activeElement.matches(${JSON.stringify(selector)})`)) break;
  }
  assert.equal(await cdp.evaluate(`document.activeElement.matches(${JSON.stringify(selector)}) && document.activeElement.classList.contains('is-selected')`), true);
  await cdp.evaluate(`(()=>{window.selectedElement=document.activeElement;
    window.keyEvents=[];window.consumeKeys=false;window.focusCalls=0;
    window.keyObservation?.abort();window.keyObservation=new AbortController();
    const focus=selectedElement.focus.bind(selectedElement);selectedElement.focus=(...args)=>{focusCalls++;return focus(...args)};
    document.addEventListener('keydown',e=>{if(consumeKeys && ['Delete','Backspace','Escape','Enter',' '].includes(e.key))e.preventDefault()},{capture:true,signal:keyObservation.signal});
    document.addEventListener('keydown',e=>keyEvents.push({key:e.key,prevented:e.defaultPrevented}),{signal:keyObservation.signal});})()`);
}

async function canvasAppearance() {
  return cdp.evaluate(`(()=>{const root=document.querySelector('#one .plaina-canvas');return {
    nodes:Array.from(root.querySelectorAll('article')).map(n=>({id:n.dataset.node,label:n.querySelector('h3').textContent,x:n.style.left,y:n.style.top,selected:n.classList.contains('is-selected')})),
    edges:Array.from(root.querySelectorAll('.plaina-canvas-edge')).map(e=>({id:e.dataset.edge,path:e.getAttribute('d'),selected:e.classList.contains('is-selected')})),
    ports:Array.from(root.querySelectorAll('.plaina-canvas-port')).map(p=>({node:p.dataset.node,port:p.dataset.port,pressed:p.getAttribute('aria-pressed')})),
    focused:document.activeElement===selectedElement && selectedElement.isConnected,
    status:root.querySelector('[role="status"]').textContent,
    preview:root.querySelector('.plaina-canvas-preview').getAttribute('d'),
    previewDisplay:root.querySelector('.plaina-canvas-preview').style.display,
    deleteDisabled:root.querySelector('.plaina-canvas-delete').disabled
  }})()`);
}

async function assertNoKeyEdit(before, state = guardedGraph) {
  assert.deepEqual(await canvasAppearance(), before, 'Visible identities, selection, focus and gesture preview survive');
  assert.deepEqual(await cdp.evaluate('[changes,runs,focusCalls]'), [[],[],0]);
  assert.deepEqual(await cdp.evaluate('input'), state, 'Caller graph and metadata remain unchanged');
}

async function assertRetainedGraph(state = guardedGraph) {
  // There is no graph getter: read the complete component-owned graph through
  // the next ordinary edit, comparing it to an independently authored oracle.
  await cdp.evaluate(`document.querySelector('#one article[data-node="source"]').focus()`);
  await key('ArrowRight');
  const expected = structuredClone(state); expected.nodes[0].x++;
  assert.deepEqual(await cdp.evaluate('changes'), [expected]);
  assert.deepEqual(await cdp.evaluate('runs'), []);
  assert.deepEqual(await cdp.evaluate('input'), state);
  await assertWireEndpoints();
}

for (const selector of ['article[data-node="source"]','[data-edge="wire"]']) {
  test(`capturing host cancellation preserves ${selector} during real destructive and activation keys`, async () => {
    await load({state:guardedGraph});
    await observeKeys(selector);
    const before = await canvasAppearance();
    await cdp.evaluate('consumeKeys=true');
    for (const command of ['Delete','Backspace','Escape','Enter',' ']) {
      await key(command,command === ' ' ? 'Space' : command);
      await assertNoKeyEdit(before);
    }
    assert.deepEqual(await cdp.evaluate('keyEvents'), ['Delete','Backspace','Escape','Enter',' '].map(key=>({key,prevented:true})), 'Refused keys still reach the host bubble listener');
    await cdp.evaluate('consumeKeys=false;keyEvents=[]');
    await key('Enter'); await key(' ','Space');
    assert.deepEqual(await cdp.evaluate('[changes,runs,focusCalls,keyEvents]'), [[],[],2,[{key:'Enter',prevented:true},{key:' ',prevented:true}]], 'Ordinary node/edge activation commands retain their own focus handling');
    assert.deepEqual(await canvasAppearance(), before);
    await assertRetainedGraph();
  });

  test(`injected composition lifecycle preserves ${selector} during real destructive keys and recovers`, async () => {
    await load({state:guardedGraph});
    await observeKeys(selector);
    const before = await canvasAppearance();
    // Lifecycle is injected; intervening keys are actual Chromium input, not OS IME conformance.
    await cdp.evaluate(`selectedElement.dispatchEvent(new CompositionEvent('compositionstart',{bubbles:true}))`);
    for (const command of ['Delete','Backspace','Escape','Enter',' ']) {
      await key(command,command === ' ' ? 'Space' : command);
      await assertNoKeyEdit(before);
    }
    assert.deepEqual(await cdp.evaluate('keyEvents'), ['Delete','Backspace','Escape','Enter',' '].map(key=>({key,prevented:false})), 'Canvas neither cancels nor stops composing keys');
    await cdp.evaluate(`selectedElement.dispatchEvent(new CompositionEvent('compositionend',{bubbles:true}))`);
    await assertRetainedGraph();
    await cdp.evaluate(`selectedElement.focus()`);
    await key('Backspace');
    const expected = structuredClone(guardedGraph);
    expected.nodes[0].x++;
    if (selector.startsWith('article')) expected.nodes.shift();
    expected.edges = [];
    assert.deepEqual(await cdp.evaluate('changes.at(-1)'), expected, 'Ordinary deletion works without remounting');
    assert.equal(await cdp.evaluate('changes.length'), 2);
    assert.deepEqual(await cdp.evaluate('runs'), []);
  });
}

test('injected composing, legacy 229 and AltGraph signals and real modifiers refuse nonmovement commands', async () => {
  await load({state:guardedGraph});
  for (const selector of ['article[data-node="source"]','[data-edge="wire"]']) {
    await observeKeys(selector);
    const before = await canvasAppearance();
    for (const command of ['Delete','Backspace','Escape','Enter',' ']) {
      // Shift, Control, Meta and Alt use real Chromium keyboard input.
      for (const modifiers of [8,2,4,1]) {
        if (command === ' ' && selector.startsWith('article') && [2,4].includes(modifiers)) continue; // Command-Space now toggles cards.
        await key(command,command === ' ' ? 'Space' : command,{modifiers});
        await assertNoKeyEdit(before);
      }
      for (const flags of ['{isComposing:true}','{keyCode:229}','{modifierAltGraph:true}']) {
        assert.deepEqual(await cdp.evaluate(`(()=>{const e=new KeyboardEvent('keydown',{key:${JSON.stringify(command)},bubbles:true,cancelable:true,...${flags}});
          const signal=e.isComposing || e.keyCode===229 || e.getModifierState('AltGraph');selectedElement.dispatchEvent(e);return {signal,prevented:e.defaultPrevented}})()`), {signal:true,prevented:false}, 'Injected signal is present and the canvas does not cancel it');
        await assertNoKeyEdit(before);
      }
    }
    assert.equal(await cdp.evaluate('keyEvents.length'), selector.startsWith('article') ? 33 : 35, 'Every refused key continues bubbling');
    assert.equal(await cdp.evaluate('keyEvents.every(e=>!e.prevented)'), true);
  }
  await assertRetainedGraph();
});

for (const refusal of ['host cancellation','injected composition lifecycle']) {
  test(`${refusal} preserves an unfinished real captured drag and its Escape rollback point`, async () => {
    await load({state:guardedGraph});
    await observeKeys('article[data-node="source"]');
    const original = await canvasAppearance();
    await cdp.evaluate(`document.querySelector('.plaina-canvas-viewport').addEventListener('pointerdown',e=>window.pointerId=e.pointerId,{once:true})`);
    const p = await point('[data-node="source"] h3');
    await pointer('mousePressed',p.x,p.y);
    await pointer('mouseMoved',p.x+70,p.y+30);
    await cdp.evaluate('focusCalls=0');
    const preview = await canvasAppearance();
    assert.equal(preview.nodes[0].x, '150px');
    assert.equal(preview.nodes[0].y, '150px');
    if (refusal === 'host cancellation') await cdp.evaluate('consumeKeys=true');
    else await cdp.evaluate(`selectedElement.dispatchEvent(new CompositionEvent('compositionstart',{bubbles:true}))`);
    await key('Escape');
    await assertNoKeyEdit(preview);
    assert.equal(await cdp.evaluate(`document.querySelector('.plaina-canvas-viewport').hasPointerCapture(pointerId)`), true);
    if (refusal === 'host cancellation') await cdp.evaluate('consumeKeys=false');
    else await cdp.evaluate(`selectedElement.dispatchEvent(new CompositionEvent('compositionend',{bubbles:true}))`);
    await key('Escape');
    assert.equal(await cdp.evaluate(`document.querySelector('.plaina-canvas-viewport').hasPointerCapture(pointerId)`), false);
    await pointer('mouseReleased',p.x+70,p.y+30);
    const rolledBack = await canvasAppearance();
    assert.deepEqual(rolledBack.nodes, original.nodes);
    assert.deepEqual(rolledBack.edges, original.edges);
    assert.deepEqual(await cdp.evaluate('[changes,runs]'), [[],[]]);
    await assertRetainedGraph();
  });

  test(`${refusal} preserves the original pending keyboard port until explicit completion`, async () => {
    await load({state:guardedGraph});
    await observeKeys('article[data-node="source"]');
    await cdp.evaluate(`document.querySelector('[data-port="other"]').focus()`);
    await key('Enter');
    await cdp.evaluate(`selectedElement.focus();focusCalls=0`);
    const pending = await canvasAppearance();
    assert.equal(pending.ports.find(p=>p.port==='other').pressed, 'true');
    if (refusal === 'host cancellation') await cdp.evaluate('consumeKeys=true');
    else await cdp.evaluate(`selectedElement.dispatchEvent(new CompositionEvent('compositionstart',{bubbles:true}))`);
    await key('Escape');
    await assertNoKeyEdit(pending);
    if (refusal === 'host cancellation') await cdp.evaluate('consumeKeys=false');
    else await cdp.evaluate(`selectedElement.dispatchEvent(new CompositionEvent('compositionend',{bubbles:true}))`);
    await cdp.evaluate(`document.querySelector('[data-node="sink"] .in').focus()`);
    await key('Enter');
    const expected = structuredClone(guardedGraph);
    expected.edges.push({id:'edge-1',source:{node:'source',port:'other'},target:{node:'sink',port:'in'}});
    assert.deepEqual(await cdp.evaluate('changes'), [expected]);
    assert.deepEqual(await cdp.evaluate('input'), guardedGraph);
    assert.deepEqual(await cdp.evaluate('runs'), []);
    assert.deepEqual(await cdp.evaluate(`Array.from(document.querySelectorAll('.plaina-canvas-edge')).map(e=>e.dataset.edge)`), ['wire','edge-1']);
  });
}

test('composition belongs to each mount, recovers on focus departure and leaves destroyed listeners inactive', async () => {
  await load({state:guardedGraph});
  await observeKeys('article[data-node="source"]');
  await cdp.evaluate(`const second=document.createElement('main');second.id='two';second.style.left='1000px';document.body.append(second);
    window.secondChanges=[];window.secondRuns=[];window.secondView=mountCanvas({container:second,state:input,onChange:s=>secondChanges.push(s),onRun:ids=>secondRuns.push(ids)});
    window.oldRoot=document.querySelector('#one .plaina-canvas');`);
  // A lifecycle in a different mount must not disable the focused first mount.
  await cdp.evaluate(`document.querySelector('#two article').dispatchEvent(new CompositionEvent('compositionstart',{bubbles:true}))`);
  await assertRetainedGraph();
  await cdp.evaluate(`changes.length=0;view.setState(input);selectedElement=document.querySelector('#one article[data-node="source"]');selectedElement.focus();
    selectedElement.dispatchEvent(new CompositionEvent('compositionstart',{bubbles:true}));
    document.querySelector('#one .plaina-canvas-run').focus();selectedElement.focus();focusCalls=0;`);
  const before = await canvasAppearance();
  await key('Delete'); // Moving focus inside the mount does not end composition.
  await assertNoKeyEdit(before);
  // Focus leaving the first mount clears a missed compositionend there, while
  // the second mount's still-active lifecycle continues to protect its graph.
  await cdp.evaluate(`document.querySelector('#two article').focus()`);
  await key('Delete');
  assert.deepEqual(await cdp.evaluate('[secondChanges,secondRuns]'), [[],[]]);
  assert.equal(await cdp.evaluate(`document.querySelectorAll('#two article').length`), 2);
  assert.equal(await cdp.evaluate(`document.querySelectorAll('#two [data-edge="wire"]').length`), 1);
  await cdp.evaluate('selectedElement.focus()');
  await key('Backspace');
  assert.deepEqual(await cdp.evaluate('changes'), [{nodes:[guardedGraph.nodes[1]],edges:[]}]);
  await cdp.evaluate(`window.oldCard=oldRoot.querySelector('article');view.destroy();view.destroy();document.querySelector('#one').append(oldRoot);oldCard.focus();`);
  for (const command of ['Delete','Backspace','Escape','Enter',' ']) {
    assert.equal(await cdp.evaluate(`(()=>{const e=new KeyboardEvent('keydown',{key:${JSON.stringify(command)},bubbles:true,cancelable:true});oldCard.dispatchEvent(e);return e.defaultPrevented})()`), false, 'Destroyed key listeners do not consume events');
  }
  await cdp.evaluate(`oldCard.dispatchEvent(new CompositionEvent('compositionstart',{bubbles:true}));oldCard.dispatchEvent(new CompositionEvent('compositionend',{bubbles:true}));oldRoot.querySelector('.plaina-canvas-run').click();view.setState(input)`);
  assert.deepEqual(await cdp.evaluate('changes'), [{nodes:[guardedGraph.nodes[1]],edges:[]}]);
  assert.deepEqual(await cdp.evaluate('[runs,secondChanges,secondRuns]'), [[],[],[]]);
  assert.deepEqual(await cdp.evaluate('input'), guardedGraph);
  await cdp.evaluate(`document.querySelector('#two article').focus()`); // Departure also recovers the second mount.
  await key('Delete');
  assert.deepEqual(await cdp.evaluate('secondChanges'), [{nodes:[guardedGraph.nodes[1]],edges:[]}]);
});

test('Tab-focused cards move in exact canvas units, repeat once per keydown and detach snapshots', async () => {
  const state = structuredClone(savedGraph);
  state.nodes[0].details = {kind:'text', tags:['draft']};
  state.nodes[0].ports[0].format = {type:'text'};
  state.nodes[1].details = {kind:'display'};
  state.edges[0].details = {label:'Value link'};
  await load({state});
  await cdp.evaluate(`const second=document.createElement('div');second.id='two';second.hidden=true;document.body.append(second);window.secondChanges=[];window.secondRuns=[];window.secondView=mountCanvas({container:second,state:input,onChange:s=>secondChanges.push(s),onRun:ids=>secondRuns.push(ids)});window.focusedCard=document.querySelector('#one article[data-node="source"]')`);
  await tabToCard('source');
  const expected = structuredClone(state);
  const movements = [
    ['ArrowRight',1,0,{}], ['ArrowDown',0,1,{}], ['ArrowLeft',-1,0,{}], ['ArrowUp',0,-1,{}],
    ['ArrowRight',10,0,{modifiers:8}], ['ArrowDown',0,10,{modifiers:8}],
    ['ArrowLeft',-10,0,{modifiers:8}], ['ArrowUp',0,-10,{modifiers:8}],
  ];
  let count = 0;
  for (const [arrow, dx, dy, options] of movements) {
    await key(arrow, arrow, options);
    expected.nodes[0].x += dx; expected.nodes[0].y += dy;
    assert.equal(await cdp.evaluate('changes.length'), ++count);
    assert.deepEqual(await cdp.evaluate('changes.at(-1)'), expected);
    assert.equal(await cdp.evaluate('document.activeElement===focusedCard && focusedCard.classList.contains("is-selected")'), true);
    await assertWireEndpoints();
  }
  // CDP sends real repeated keydown events; the OS repeat timer is not under test.
  for (const autoRepeat of [false, true, true]) {
    await cdp.call('Input.dispatchKeyEvent', {type:'keyDown',key:'ArrowRight',code:'ArrowRight',windowsVirtualKeyCode:39,autoRepeat});
    expected.nodes[0].x++;
    assert.equal(await cdp.evaluate('changes.length'), ++count);
    assert.deepEqual(await cdp.evaluate('changes.at(-1)'), expected);
  }
  await cdp.call('Input.dispatchKeyEvent', {type:'keyUp',key:'ArrowRight',code:'ArrowRight',windowsVirtualKeyCode:39});
  await cdp.evaluate(`changes.at(-1).nodes[0].details.tags.push('host mutation');changes.at(-1).nodes[0].x=999;changes.at(-1).edges.length=0`);
  await key('ArrowDown'); expected.nodes[0].y++;
  assert.equal(await cdp.evaluate('changes.length'), ++count);
  assert.deepEqual(await cdp.evaluate('changes.at(-1)'), expected);
  assert.deepEqual(await cdp.evaluate('input'), state);
  assert.deepEqual(await cdp.evaluate('secondChanges'), []);
  assert.deepEqual(await cdp.evaluate(`Array.from(document.querySelectorAll('#two article')).map(n=>[n.style.left,n.style.top])`), [['80px','120px'],['420px','120px']]);
  assert.deepEqual(await cdp.evaluate('[runs,secondRuns]'), [[],[]]);
  await assertWireEndpoints();
});

test('keyboard positioning after zoom, pan and Tab scrolling changes only graph coordinates', async () => {
  const state = structuredClone(savedGraph);
  state.nodes[1].x = 1400; state.nodes[1].y = 1000;
  await load({state});
  await click('.plaina-canvas-zoom-in');
  const background = await cdp.evaluate(`(()=>{const r=document.querySelector('.plaina-canvas-viewport').getBoundingClientRect();return {x:r.left+400,y:r.bottom-40}})()`);
  await pointer('mousePressed',background.x,background.y);
  await pointer('mouseMoved',background.x+50,background.y+20);
  await pointer('mouseReleased',background.x+50,background.y+20);
  await tabToCard('sink',4);
  assert.equal(await cdp.evaluate(`(()=>{const v=document.querySelector('.plaina-canvas-viewport');return v.scrollLeft>0 && v.scrollTop>0})()`), true);
  assert.equal(await cdp.evaluate(`document.querySelector('.plaina-canvas-zoom-reset').textContent`), '110%');
  const expected = structuredClone(state);
  for (const [i, arrow, dx, dy, modifiers] of [[1,'ArrowLeft',-1,0,0],[2,'ArrowUp',0,-10,8]]) {
    await key(arrow,arrow,{modifiers});
    expected.nodes[1].x+=dx; expected.nodes[1].y+=dy;
    assert.deepEqual(await cdp.evaluate('changes.at(-1)'), expected);
    assert.equal(await cdp.evaluate('changes.length'), i);
    assert.equal(await cdp.evaluate(`document.activeElement.matches('article[data-node="sink"].is-selected')`), true);
    await assertWireEndpoints();
  }
  assert.deepEqual(await cdp.evaluate('runs'), []);
});

test('modified, host-cancelled and injected IME or AltGraph events do not move cards', async () => {
  await load({state:savedGraph});
  await tabToCard('source');
  // These modifiers and cancellation use actual Chromium keyboard input.
  for (const modifiers of [1,2,4,3,10]) await key('ArrowRight','ArrowRight',{modifiers});
  await cdp.evaluate(`document.activeElement.addEventListener('keydown',e=>e.preventDefault(),{once:true})`);
  await key('ArrowRight');
  assert.deepEqual(await cdp.evaluate('changes'), []);
  // IME lifecycle, per-event flags and AltGraph are explicitly injected, not OS IME conformance.
  await cdp.evaluate(`document.activeElement.dispatchEvent(new CompositionEvent('compositionstart',{bubbles:true}))`);
  await key('ArrowDown');
  await cdp.evaluate(`document.activeElement.dispatchEvent(new CompositionEvent('compositionend',{bubbles:true}))`);
  for (const flags of ['{isComposing:true}','{keyCode:229}','{modifierAltGraph:true}']) {
    assert.equal(await cdp.evaluate(`(()=>{const e=new KeyboardEvent('keydown',{key:'ArrowRight',bubbles:true,cancelable:true,...${flags}});const guarded=e.isComposing || e.keyCode===229 || e.getModifierState('AltGraph');document.activeElement.dispatchEvent(e);return guarded})()`), true);
  }
  assert.deepEqual(await cdp.evaluate('changes'), []);
  assert.deepEqual(await cdp.evaluate(`Array.from(document.querySelectorAll('article')).map(n=>[n.style.left,n.style.top])`), [['80px','120px'],['420px','120px']]);
  await key('ArrowRight');
  assert.deepEqual(await cdp.evaluate('changes.at(-1)'), {...savedGraph,nodes:[{...graph.nodes[0],x:81},graph.nodes[1]]});
  assert.equal(await cdp.evaluate('changes.length'), 1);
  assert.deepEqual(await cdp.evaluate('runs'), []);
});

test('ports, edges, background and pending gestures cannot become keyboard movement targets', async () => {
  await load({state:savedGraph});
  await tabToCard('source');
  await key('Tab'); // Source port.
  await key('ArrowRight');
  await key('Enter'); // Pending keyboard connection.
  await key('Tab'); // Sink card.
  await key('ArrowDown');
  assert.deepEqual(await cdp.evaluate('changes'), []);
  await key('Escape');
  await key('ArrowDown'); // Cancellation releases the card for movement.
  assert.equal(await cdp.evaluate('changes.length'), 1);
  assert.equal(await cdp.evaluate('changes[0].nodes[1].y'), 121);
  for (const selector of ['.plaina-canvas-edge','.plaina-canvas-viewport']) {
    await cdp.evaluate(`document.querySelector('${selector}').focus()`);
    await key('ArrowRight');
  }
  const title = '[data-node="source"] .plaina-canvas-node-title';
  const p = await point(title);
  await pointer('mousePressed',p.x,p.y);
  await pointer('mouseMoved',p.x+20,p.y+10);
  await key('ArrowRight'); // Card is focused, but a drag is pending.
  assert.equal(await cdp.evaluate('changes.length'), 1);
  await key('Escape');
  await pointer('mouseReleased',p.x+20,p.y+10);
  assert.deepEqual(await cdp.evaluate(`(()=>{const n=document.querySelector('article[data-node="source"]');return [n.style.left,n.style.top]})()`), ['80px','120px']);
  // A pointer wire and a pan also block a focused card (focus supplied by host).
  const port = await point('[data-node="source"] .out');
  const background = await cdp.evaluate(`(()=>{const r=document.querySelector('.plaina-canvas-viewport').getBoundingClientRect();return {x:r.left+400,y:r.bottom-40}})()`);
  for (const anchor of [port,background]) {
    await pointer('mousePressed',anchor.x,anchor.y);
    await cdp.evaluate(`document.querySelector('article[data-node="source"]').focus()`);
    await key('ArrowRight');
    await key('Escape');
    await pointer('mouseReleased',anchor.x,anchor.y);
  }
  assert.equal(await cdp.evaluate('changes.length'), 1);
  assert.deepEqual(await cdp.evaluate('runs'), []);
  await assertWireEndpoints();
});

for (const override of [false,true]) {
  test(`synchronous host ${override ? 'override' : 'acceptance'} wins and restores stable card focus`, async () => {
    await load({state:savedGraph});
    await cdp.evaluate(`view.destroy();window.view=mountCanvas({container:document.querySelector('#one'),state:input,onChange:s=>{changes.push(structuredClone(s));window.hostState=structuredClone(s);if(${override}){hostState.nodes.reverse();hostState.nodes.find(n=>n.id==='source').x=300;hostState.nodes.find(n=>n.id==='source').label='Accepted by host';}view.setState(hostState);hostState.nodes[0].y=999;},onRun:ids=>runs.push(ids)})`);
    await tabToCard('source');
    await cdp.evaluate(`window.oldCard=document.activeElement`);
    await key('ArrowRight');
    assert.equal(await cdp.evaluate('changes.length'), 1);
    assert.equal(await cdp.evaluate('changes[0].nodes[0].x'), 81);
    assert.equal(await cdp.evaluate(`document.activeElement.matches('article[data-node="source"].is-selected') && document.activeElement!==oldCard`), true);
    assert.equal(await cdp.evaluate('document.activeElement.style.left'), override ? '300px' : '81px');
    assert.equal(await cdp.evaluate('document.activeElement.style.top'), '120px');
    // A retained replaced card cannot dispatch into the mounted graph, even if reattached.
    await cdp.evaluate(`oldCard.dispatchEvent(new KeyboardEvent('keydown',{key:'ArrowRight',bubbles:true}));document.querySelector('.plaina-canvas-scene').append(oldCard);oldCard.focus();oldCard.dispatchEvent(new KeyboardEvent('keydown',{key:'ArrowRight',bubbles:true}));oldCard.remove()`);
    assert.equal(await cdp.evaluate('changes.length'), 1);
    await cdp.evaluate(`document.querySelector('article[data-node="source"]').focus()`);
    assert.equal(await cdp.evaluate(`(()=>{try{view.setState({...input,nodes:[{...input.nodes[0],x:Infinity}]});return false}catch(e){return e instanceof TypeError}})()`), true);
    assert.equal(await cdp.evaluate(`document.activeElement.matches('article[data-node="source"]')`), true);
    await key('ArrowDown');
    assert.equal(await cdp.evaluate('changes.length'), 2);
    const expected = structuredClone(savedGraph);
    expected.nodes[0].x = override ? 300 : 81;
    expected.nodes[0].y = 121;
    if (override) { expected.nodes[0].label='Accepted by host'; expected.nodes.reverse(); }
    assert.deepEqual(await cdp.evaluate('changes[1]'), expected);
    await assertWireEndpoints();
    assert.deepEqual(await cdp.evaluate('runs'), []);
    await click('.plaina-canvas-run');
    assert.deepEqual(await cdp.evaluate('runs'), [['source']]);
    await cdp.evaluate(`window.lastCard=document.querySelector('article[data-node="source"]');view.destroy();document.querySelector('#one').append(lastCard);lastCard.focus();lastCard.dispatchEvent(new KeyboardEvent('keydown',{key:'ArrowRight',bubbles:true}));view.setState(input)`);
    await key('ArrowRight');
    assert.equal(await cdp.evaluate('changes.length'), 2);
    assert.deepEqual(await cdp.evaluate('runs'), [['source']]);
  });
}

test('opening an initially hidden canvas lays out saved wires without editing or running', async () => {
  await load({state:savedGraph, hidden:true});
  await cdp.evaluate(`document.querySelector('#one').style.display=''; new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)))`);
  await assertWireEndpoints();
  assert.deepEqual(await cdp.evaluate('changes'), []);
  assert.deepEqual(await cdp.evaluate('runs'), []);
  // A visible layout change also updates wire positions without a graph edit.
  await cdp.evaluate(`document.querySelector('[data-node="source"] .out').style.fontSize='26px'; new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)))`);
  await assertWireEndpoints();
  assert.deepEqual(await cdp.evaluate('changes'), []);
  assert.deepEqual(await cdp.evaluate('runs'), []);
});

test('Tab navigation to a distant node preserves both wire endpoints after native scrolling', async () => {
  const distant = structuredClone(savedGraph);
  distant.nodes[1].x = 1400;
  distant.nodes[1].y = 1000;
  await load({state:distant});
  await cdp.evaluate(`document.querySelector('.plaina-canvas-viewport').focus()`);
  for (let i = 0; i < 4; i++) await key('Tab'); // Wire, source card, output, sink card.
  assert.equal(await cdp.evaluate('document.activeElement.dataset.node'), 'sink');
  const scroll = await cdp.evaluate(`(()=>{const v=document.querySelector('.plaina-canvas-viewport');return {x:v.scrollLeft,y:v.scrollTop}})()`);
  assert.ok(scroll.x > 0 && scroll.y > 0, JSON.stringify(scroll));
  await assertWireEndpoints();
  assert.deepEqual(await cdp.evaluate('changes'), []);
  assert.deepEqual(await cdp.evaluate('runs'), []);
  const title = '[data-node="sink"] .plaina-canvas-node-title';
  const anchor = await point(title);
  await cdp.call('Input.dispatchMouseEvent', {type:'mouseWheel', x:anchor.x, y:anchor.y, deltaX:0, deltaY:-100});
  await waitFor(() => cdp.evaluate(`document.querySelector('.plaina-canvas-zoom-reset').textContent==='110%'`));
  const zoomed = await point(title);
  assert.ok(Math.abs(zoomed.x - anchor.x) < 0.1);
  assert.ok(Math.abs(zoomed.y - anchor.y) < 0.1);
  await assertWireEndpoints();
  assert.deepEqual(await cdp.evaluate('changes'), []);
  await drag(title, -22, -11);
  const moved = await cdp.evaluate('changes.at(-1).nodes.find(n=>n.id==="sink")');
  assert.ok(Math.abs(moved.x - 1380) < 0.01, JSON.stringify(moved));
  assert.ok(Math.abs(moved.y - 990) < 0.01, JSON.stringify(moved));
  await assertWireEndpoints();
  assert.equal(await cdp.evaluate('changes.length'), 1);
  assert.deepEqual(await cdp.evaluate('input'), distant);
  assert.deepEqual(await cdp.evaluate('runs'), []);
});

for (const zoomed of [false, true]) {
  test(`dragging a Tab-revealed distant node follows every pointer delta${zoomed ? ' while zoomed' : ''}`, async () => {
    const distant = structuredClone(savedGraph);
    distant.nodes[1].x = 1400;
    distant.nodes[1].y = 1000;
    await load({state:distant});
    if (zoomed) await click('.plaina-canvas-zoom-in');
    const zoom = zoomed ? 1.1 : 1;
    await cdp.evaluate(`document.querySelector('.plaina-canvas-viewport').focus()`);
    for (let i = 0; i < 4; i++) await key('Tab');
    assert.equal(await cdp.evaluate('document.activeElement.dataset.node'), 'sink');
    assert.equal(await cdp.evaluate(`(()=>{const v=document.querySelector('.plaina-canvas-viewport');return v.scrollLeft>0 && v.scrollTop>0})()`), true);
    const title = '[data-node="sink"] .plaina-canvas-node-title';
    const before = await point(title);
    await pointer('mousePressed', before.x, before.y);
    const pressed = await point(title);
    assert.ok(Math.abs(pressed.x-before.x)<0.1, 'Starting drag preserves the visible horizontal position');
    assert.ok(Math.abs(pressed.y-before.y)<0.1, 'Starting drag preserves the visible vertical position');
    for (const delta of [20,40,60]) {
      await pointer('mouseMoved', before.x-delta, before.y-delta);
      const during = await point(title);
      assert.ok(Math.abs(during.x-before.x+delta)<0.1, JSON.stringify({before,during,delta}));
      assert.ok(Math.abs(during.y-before.y+delta)<0.1, JSON.stringify({before,during,delta}));
      await assertWireEndpoints();
      assert.deepEqual(await cdp.evaluate('changes'), [], 'Dragging previews without publishing');
    }
    await pointer('mouseReleased', before.x-60, before.y-60);
    const after = await point(title);
    assert.ok(Math.abs(after.x-before.x+60)<0.1);
    assert.ok(Math.abs(after.y-before.y+60)<0.1);
    const moved = await cdp.evaluate('changes.at(-1).nodes[1]');
    assert.ok(Math.abs(moved.x-(1400-60/zoom))<0.01, JSON.stringify(moved));
    assert.ok(Math.abs(moved.y-(1000-60/zoom))<0.01, JSON.stringify(moved));
    assert.equal(await cdp.evaluate('changes.length'), 1);
    await pointer('mousePressed', after.x, after.y);
    await pointer('mouseMoved', after.x-30, after.y-25);
    await key('Escape');
    await pointer('mouseReleased', after.x-30, after.y-25);
    const cancelled = await point(title);
    assert.ok(Math.abs(cancelled.x-after.x)<0.1);
    assert.ok(Math.abs(cancelled.y-after.y)<0.1);
    assert.equal(await cdp.evaluate('changes.length'), 1, 'Cancellation emits no edit');
    await drag(title, -11, -22);
    const again = await cdp.evaluate('changes.at(-1).nodes[1]');
    assert.ok(Math.abs(again.x-(1400-71/zoom))<0.01, JSON.stringify(again));
    assert.ok(Math.abs(again.y-(1000-82/zoom))<0.01, JSON.stringify(again));
    assert.equal(await cdp.evaluate('changes.length'), 2);
    await assertWireEndpoints();
    assert.deepEqual(await cdp.evaluate('input'), distant);
    assert.deepEqual(await cdp.evaluate('runs'), []);
  });

  test(`wheel zoom-out preserves its anchor after Tab reveals a distant node${zoomed ? ' while zoomed' : ''}`, async () => {
    const distant = structuredClone(savedGraph);
    distant.nodes[1].x = 1400;
    distant.nodes[1].y = 1000;
    await load({state:distant});
    if (zoomed) await click('.plaina-canvas-zoom-in');
    await cdp.evaluate(`document.querySelector('.plaina-canvas-viewport').focus()`);
    for (let i = 0; i < 4; i++) await key('Tab');
    assert.equal(await cdp.evaluate('document.activeElement.dataset.node'), 'sink');
    assert.equal(await cdp.evaluate(`(()=>{const v=document.querySelector('.plaina-canvas-viewport');return v.scrollLeft>0 && v.scrollTop>0})()`), true);
    const title = '[data-node="sink"] .plaina-canvas-node-title';
    const center = await point(title);
    // Wheel events use integer client coordinates. Pin that actual screen point,
    // rather than the fractional title center, using the browser's SVG geometry.
    const anchor = {x:Math.round(center.x), y:Math.round(center.y)};
    const pinned = await cdp.evaluate(`(()=>{const p=new DOMPoint(${anchor.x},${anchor.y}).matrixTransform(document.querySelector('.plaina-canvas-edges').getScreenCTM().inverse());return {x:p.x,y:p.y}})()`);
    for (let step = 0; step < 3; step++) {
      const previous = await cdp.evaluate(`document.querySelector('.plaina-canvas-zoom-reset').textContent`);
      await cdp.call('Input.dispatchMouseEvent', {type:'mouseWheel', x:anchor.x, y:anchor.y, deltaX:0, deltaY:100});
      await waitFor(() => cdp.evaluate(`document.querySelector('.plaina-canvas-zoom-reset').textContent!==${JSON.stringify(previous)}`));
      const after = await cdp.evaluate(`(()=>{const p=new DOMPoint(${pinned.x},${pinned.y}).matrixTransform(document.querySelector('.plaina-canvas-edges').getScreenCTM());return {x:p.x,y:p.y}})()`);
      assert.ok(Math.abs(after.x-anchor.x)<0.1, JSON.stringify({anchor,after,step}));
      assert.ok(Math.abs(after.y-anchor.y)<0.1, JSON.stringify({anchor,after,step}));
      await assertWireEndpoints();
    }
    assert.deepEqual(await cdp.evaluate('changes'), []);
    assert.deepEqual(await cdp.evaluate('input'), distant);
    assert.deepEqual(await cdp.evaluate('runs'), []);
  });

  test(`empty-space panning stays continuous after Tab reveals a distant node${zoomed ? ' while zoomed' : ''}`, async () => {
    const distant = structuredClone(savedGraph);
    distant.nodes[1].x = 1400;
    distant.nodes[1].y = 1000;
    await load({state:distant});
    if (zoomed) await click('.plaina-canvas-zoom-in');
    await cdp.evaluate(`document.querySelector('.plaina-canvas-viewport').focus()`);
    for (let i = 0; i < 4; i++) await key('Tab');
    assert.equal(await cdp.evaluate('document.activeElement.dataset.node'), 'sink');
    assert.equal(await cdp.evaluate(`(()=>{const v=document.querySelector('.plaina-canvas-viewport');return v.scrollLeft>0 && v.scrollTop>0})()`), true);
    const title = '[data-node="sink"] .plaina-canvas-node-title';
    const before = await point(title);
    const background = await cdp.evaluate(`(()=>{const r=document.querySelector('.plaina-canvas-viewport').getBoundingClientRect();return {x:r.left+400,y:r.top+200}})()`);
    assert.equal(await cdp.evaluate(`document.elementFromPoint(${background.x},${background.y}).classList.contains('plaina-canvas-viewport')`), true);
    await pointer('mousePressed', background.x, background.y);
    const pressed = await point(title);
    assert.ok(Math.abs(pressed.x-before.x)<0.1, 'Starting pan preserves the visible horizontal position');
    assert.ok(Math.abs(pressed.y-before.y)<0.1, 'Starting pan preserves the visible vertical position');
    for (const [dx, dy] of [[-20,-20],[-50,-35],[10,5]]) {
      await pointer('mouseMoved', background.x+dx, background.y+dy);
      const during = await point(title);
      assert.ok(Math.abs(during.x-before.x-dx)<0.1, JSON.stringify({before,during,dx}));
      assert.ok(Math.abs(during.y-before.y-dy)<0.1, JSON.stringify({before,during,dy}));
      await assertWireEndpoints();
    }
    await pointer('mouseReleased', background.x+10, background.y+5);
    const after = await point(title);
    assert.ok(Math.abs(after.x-before.x-10)<0.1);
    assert.ok(Math.abs(after.y-before.y-5)<0.1);
    await assertWireEndpoints();
    // Cancellation must restore the visible origin, even after scroll was folded
    // into the first pan. Starting another gesture must not snap back either.
    await pointer('mousePressed', background.x, background.y);
    await pointer('mouseMoved', background.x-30, background.y-25);
    await key('Escape');
    await pointer('mouseReleased', background.x-30, background.y-25);
    const cancelled = await point(title);
    assert.ok(Math.abs(cancelled.x-after.x)<0.1);
    assert.ok(Math.abs(cancelled.y-after.y)<0.1);
    await assertWireEndpoints();
    assert.deepEqual(await cdp.evaluate('changes'), []);
    assert.deepEqual(await cdp.evaluate('runs'), []);
    assert.deepEqual(await cdp.evaluate('input'), distant);
  });
}

test('the guide state example mounts as a connected graph', async () => {
  const guide = await readFile(new URL('../../docs/canvas.md', import.meta.url), 'utf8');
  const example = guide.match(/```js\s*([\s\S]*?)```/)[1];
  await load();
  await cdp.evaluate(`view.destroy(); window.view=mountCanvas({container:document.querySelector('#one'),state:(${example}),onChange:s=>changes.push(s),onRun:ids=>runs.push(ids)})`);
  assert.equal(await cdp.evaluate(`document.querySelectorAll('.plaina-canvas-edge').length`), 1);
  await assertWireEndpoints();
  assert.deepEqual(await cdp.evaluate('changes'), []);
  assert.deepEqual(await cdp.evaluate('runs'), []);
});

test('real node selection keeps focus so Delete removes the node and its incident edge', async () => {
  await load();
  await cdp.evaluate(`view.setState({...${JSON.stringify(graph)},edges:[{id:'wire',source:{node:'source',port:'out'},target:{node:'sink',port:'in'}}]})`);
  await click('[data-node="source"] .plaina-canvas-node-title');
  await key('Delete');
  assert.deepEqual(await cdp.evaluate('changes.at(-1)?.nodes.map(n=>n.id)'), ['sink']);
  assert.deepEqual(await cdp.evaluate('changes.at(-1).edges'), []);
  assert.deepEqual(await cdp.evaluate('runs'), []);
});

test('edge endpoints meet the visible port centers for multiple rows', async () => {
  await load();
  await cdp.evaluate(`view.setState({nodes:[{...${JSON.stringify(graph.nodes[0])},ports:[{id:'first',label:'First',direction:'out'},{id:'last',label:'Last',direction:'out'}]},${JSON.stringify(graph.nodes[1])}],edges:[{id:'wire',source:{node:'source',port:'last'},target:{node:'sink',port:'in'}}]})`);
  await assertWireEndpoints('last');
});

test('Escape rolls back an unfinished captured drag without publishing an edit', async () => {
  await load();
  const p = await point('[data-node="source"] .plaina-canvas-node-title');
  await pointer('mousePressed', p.x, p.y);
  await pointer('mouseMoved', p.x + 70, p.y + 30);
  await key('Escape');
  await pointer('mouseReleased', p.x + 70, p.y + 30);
  assert.deepEqual(await cdp.evaluate(`(()=>{const n=document.querySelector('.plaina-canvas-node');return [n.style.left,n.style.top]})()`), ['80px','120px']);
  assert.deepEqual(await cdp.evaluate('changes'), []);
});

test('zoomed drags persist exact graph coordinates across repeated drags and pan', async () => {
  await load();
  await click('.plaina-canvas-zoom-in');
  const title = '[data-node="source"] .plaina-canvas-node-title';
  await drag(title, 110, 55);
  await drag(title, 22, -11);
  const moved = await cdp.evaluate('changes.at(-1).nodes[0]');
  assert.ok(Math.abs(moved.x - 200) < 0.01, JSON.stringify(moved));
  assert.ok(Math.abs(moved.y - 160) < 0.01, JSON.stringify(moved));
  assert.equal(await cdp.evaluate('changes.length'), 2, 'One edit per completed drag');
  const before = await point(title);
  const background = await cdp.evaluate(`(()=>{const r=document.querySelector('.plaina-canvas-viewport').getBoundingClientRect();return {x:r.left+400,y:r.bottom-60}})()`);
  await pointer('mousePressed', background.x, background.y);
  await pointer('mouseMoved', background.x+50, background.y+20);
  await pointer('mouseReleased', background.x+50, background.y+20);
  const after = await point(title);
  assert.ok(Math.abs(after.x - before.x - 50) < 0.01);
  assert.ok(Math.abs(after.y - before.y - 20) < 0.01);
  assert.equal(await cdp.evaluate('changes.length'), 2, 'Pan edits only the local view');
  await drag(title, 11, 22);
  const again = await cdp.evaluate('changes.at(-1).nodes[0]');
  assert.ok(Math.abs(again.x - 210) < 0.01);
  assert.ok(Math.abs(again.y - 180) < 0.01, 'The next drag starts at the committed position');
  assert.deepEqual(await cdp.evaluate('input'), graph, 'Caller state is untouched');
  assert.deepEqual(await cdp.evaluate('runs'), []);
});

test('wheel zoom anchors the pointer and node capture continues outside the viewport', async () => {
  await load();
  const title = '[data-node="source"] .plaina-canvas-node-title';
  const anchor = await point(title);
  await cdp.call('Input.dispatchMouseEvent', {type:'mouseWheel', x:anchor.x, y:anchor.y, deltaX:0, deltaY:-100});
  await waitFor(() => cdp.evaluate(`document.querySelector('.plaina-canvas-zoom-reset').textContent==='110%'`));
  const zoomed = await point(title);
  assert.ok(Math.abs(zoomed.x-anchor.x) < 0.1);
  assert.ok(Math.abs(zoomed.y-anchor.y) < 0.1);
  await cdp.evaluate(`document.querySelector('.plaina-canvas-viewport').addEventListener('pointerdown',e=>window.pointerId=e.pointerId,{once:true})`);
  await pointer('mousePressed', zoomed.x, zoomed.y);
  await pointer('mouseMoved', 970, 740);
  assert.equal(await cdp.evaluate(`document.querySelector('.plaina-canvas-viewport').hasPointerCapture(pointerId)`), true);
  await pointer('mouseReleased', 970, 740);
  const moved = await cdp.evaluate('changes.at(-1).nodes[0]');
  assert.ok(Math.abs(moved.x - (80+(970-zoomed.x)/1.1)) < 0.01);
  assert.ok(Math.abs(moved.y - (120+(740-zoomed.y)/1.1)) < 0.01);
  assert.deepEqual(await cdp.evaluate('runs'), []);
});

async function wire(from, to) {
  const a = await point(from), b = await point(to);
  await pointer('mousePressed', a.x, a.y);
  await pointer('mouseMoved', b.x, b.y);
  await pointer('mouseReleased', b.x, b.y);
}

test('real wire drags validate direction, reject duplicates, and allow edge selection and deletion', async () => {
  await load();
  await cdp.evaluate(`view.setState({...${JSON.stringify(graph)},nodes:[...${JSON.stringify(graph.nodes)},{id:'other',label:'Other output',x:420,y:320,ports:[{id:'out',label:'Other',direction:'out'}]}]})`);
  const out = '[data-node="source"] .out', input = '[data-node="sink"] .in';
  await wire(out, '[data-node="other"] .out');
  assert.equal(await cdp.evaluate('changes.length'), 0, 'Two distinct outputs cannot connect');
  assert.match(await cdp.evaluate(`document.querySelector('[role="status"]').textContent`), /output to an input/);
  await wire(input, out);
  assert.deepEqual(await cdp.evaluate('changes.at(-1).edges.map(e=>({source:e.source,target:e.target}))'),
    [{source:{node:'source',port:'out'},target:{node:'sink',port:'in'}}], 'Reverse drags normalize direction');
  await wire(out, input);
  assert.equal(await cdp.evaluate('changes.length'), 1, 'A duplicate gesture emits no edit');
  assert.equal(await cdp.evaluate('changes.at(-1).edges.length'), 1);
  const p = await point(out);
  await pointer('mousePressed', p.x, p.y);
  await pointer('mouseMoved', p.x+40, p.y+150);
  assert.equal(await cdp.evaluate(`getComputedStyle(document.querySelector('.plaina-canvas-preview')).display!=='none'`), true);
  await pointer('mouseReleased', p.x+40, p.y+150);
  assert.equal(await cdp.evaluate('changes.length'), 1, 'An empty drop emits no edit');
  const middle = await cdp.evaluate(`(()=>{const path=document.querySelector('.plaina-canvas-edge');const p=path.getPointAtLength(path.getTotalLength()/2).matrixTransform(path.getScreenCTM());return {x:p.x,y:p.y}})()`);
  await pointer('mousePressed', middle.x, middle.y);
  await pointer('mouseReleased', middle.x, middle.y);
  await key('Backspace');
  assert.deepEqual(await cdp.evaluate('changes.at(-1).edges'), []);
  assert.equal(await cdp.evaluate('changes.at(-1).nodes.length'), 3);
  assert.deepEqual(await cdp.evaluate('runs'), []);
});

test('Run is the only execution gesture and uses current selection or all nodes', async () => {
  await load();
  await click('[data-node="source"] .plaina-canvas-node-title');
  await click('.plaina-canvas-zoom-in');
  assert.deepEqual(await cdp.evaluate('runs'), []);
  await click('.plaina-canvas-run');
  assert.deepEqual(await cdp.evaluate('runs'), [['source']]);
  const background = await cdp.evaluate(`(()=>{const r=document.querySelector('.plaina-canvas-viewport').getBoundingClientRect();return {x:r.left+400,y:r.bottom-40}})()`);
  await pointer('mousePressed', background.x, background.y);
  await pointer('mouseReleased', background.x, background.y);
  await click('.plaina-canvas-run');
  assert.deepEqual(await cdp.evaluate('runs'), [['source'], ['source','sink']]);
  await cdp.evaluate(`view.setState(${JSON.stringify(graph)})`);
  assert.equal(await cdp.evaluate('runs.length'), 2, 'setState never executes');
  await click('[data-node="sink"] .plaina-canvas-node-title');
  await click('.plaina-canvas-delete');
  assert.equal(await cdp.evaluate('runs.length'), 2, 'Deletion never executes');
  await click('.plaina-canvas-run');
  assert.deepEqual(await cdp.evaluate('runs.at(-1)'), ['source']);
  await cdp.evaluate('view.setState({nodes:[],edges:[]})');
  await assertFitSelectionEnabled(false);
  assert.equal(await cdp.evaluate(`document.querySelector('.plaina-canvas-run').disabled`), false);
  await click('.plaina-canvas-run');
  assert.deepEqual(await cdp.evaluate('runs.at(-1)'), []);
});

test('keyboard users connect ports, select a connection, and delete it', async () => {
  await load();
  // Focus via the public DOM, then activate with actual browser keyboard input.
  await cdp.evaluate(`document.querySelector('[data-node="source"] .out').focus()`);
  await key('Enter');
  await key('Tab'); // Next node card.
  await key('Tab'); // Its input port.
  assert.equal(await cdp.evaluate('document.activeElement.dataset.port'), 'in');
  await key('Enter');
  assert.equal(await cdp.evaluate('changes.at(-1).edges.length'), 1);
  await key('Tab'); // Connection is first in the scene's tab order.
  assert.equal(await cdp.evaluate('document.activeElement.dataset.edge'), 'edge-1');
  await key('Delete');
  assert.deepEqual(await cdp.evaluate('changes.at(-1).edges'), []);
  assert.deepEqual(await cdp.evaluate('runs'), []);
});

test('state replacement validates atomically, detaches values, and cancels a stale drag', async () => {
  await load();
  const badStates = [
    {nodes:[graph.nodes[0],graph.nodes[0]],edges:[]},
    {nodes:[{...graph.nodes[0],x:Infinity}],edges:[]},
    {nodes:[{...graph.nodes[0],ports:[graph.nodes[0].ports[0],graph.nodes[0].ports[0]]}],edges:[]},
    {...graph,edges:[{id:'bad',source:{node:'missing',port:'out'},target:{node:'sink',port:'in'}}]},
    {...graph,edges:[{id:'bad',source:{node:'sink',port:'in'},target:{node:'source',port:'out'}}]},
  ];
  for (const bad of badStates) {
    // JSON has no Infinity; introduce this case explicitly at the browser boundary.
    const expression = JSON.stringify(bad).replace('"x":null', '"x":Infinity');
    assert.equal(await cdp.evaluate(`(()=>{try{view.setState(${expression});return false}catch(e){return e instanceof TypeError}})()`), true);
    assert.equal(await cdp.evaluate(`document.querySelectorAll('.plaina-canvas-node').length`), 2);
  }
  for (const expression of [
    `({nodes:new Array(1),edges:[]})`,
    `({nodes:[],edges:new Array(1)})`,
    `({nodes:[{id:'sparse',label:'Sparse',x:0,y:0,ports:new Array(1)}],edges:[]})`,
  ]) {
    assert.equal(await cdp.evaluate(`(()=>{try{view.setState(${expression});return false}catch(e){return e instanceof TypeError}})()`), true);
    assert.equal(await cdp.evaluate(`document.querySelectorAll('.plaina-canvas-node').length`), 2);
  }
  await cdp.evaluate(`window.metadataState={nodes:[{id:'meta',label:'Metadata',x:10,y:20,kind:'custom',ports:[{id:'out',label:'Value',direction:'out',format:'text'}]}],edges:[]};view.setState(metadataState);metadataState.nodes[0].kind='changed';metadataState.nodes[0].ports[0].format='changed'`);
  await drag('[data-node="meta"] .plaina-canvas-node-title',20,10);
  assert.equal(await cdp.evaluate('changes.at(-1).nodes[0].kind'), 'custom');
  assert.equal(await cdp.evaluate('changes.at(-1).nodes[0].ports[0].format'), 'text');
  await cdp.evaluate('changes.length=0');
  await cdp.evaluate(`view.setState(${JSON.stringify(graph)})`);
  const p = await point('[data-node="source"] .plaina-canvas-node-title');
  await pointer('mousePressed',p.x,p.y);
  await pointer('mouseMoved',p.x+80,p.y+40);
  await cdp.evaluate(`window.replacement=${JSON.stringify(graph)};replacement.nodes[0].label='<img src=x onerror=alert(1)>';view.setState(replacement);replacement.nodes[0].x=999;replacement.nodes[0].label='Mutated'`);
  await pointer('mouseReleased',p.x+80,p.y+40);
  assert.equal(await cdp.evaluate('changes.length'), 0);
  assert.equal(await cdp.evaluate(`document.querySelector('.plaina-canvas-node-title').textContent`), '<img src=x onerror=alert(1)>');
  assert.equal(await cdp.evaluate(`document.querySelector('.plaina-canvas-node img')`), null);
  await drag('[data-node="source"] .plaina-canvas-node-title',20,10);
  assert.equal(await cdp.evaluate('changes.at(-1).nodes[0].x'), 100);
  await cdp.evaluate(`changes.at(-1).nodes[0].x=555`);
  await drag('[data-node="source"] .plaina-canvas-node-title',20,10);
  assert.equal(await cdp.evaluate('changes.at(-1).nodes[0].x'), 120, 'Callback snapshots cannot mutate local graph');
});

test('mounted instances and destroy own their DOM, gestures, and callbacks', async () => {
  await load();
  await cdp.evaluate(`const second=document.createElement('main');second.id='two';second.style.cssText='left:500px;top:20px;width:450px;height:400px';document.body.append(second);window.secondChanges=[];window.secondRuns=[];window.secondView=mountCanvas({container:second,state:${JSON.stringify(graph)},onChange:s=>secondChanges.push(s),onRun:ids=>secondRuns.push(ids)});window.oldRoot=document.querySelector('#one .plaina-canvas');window.oldRun=oldRoot.querySelector('.plaina-canvas-run');`);
  await click('#two [data-node="source"] .plaina-canvas-node-title');
  await click('#two .plaina-canvas-run');
  assert.deepEqual(await cdp.evaluate('secondRuns'), [['source']]);
  assert.deepEqual(await cdp.evaluate('runs'), []);
  await cdp.evaluate('view.destroy();view.destroy();oldRun.click();view.setState({nodes:[],edges:[]})');
  assert.equal(await cdp.evaluate(`document.querySelector('#one').children.length`), 0);
  assert.deepEqual(await cdp.evaluate('runs'), [], 'Detached controls have no callbacks');
  await click('#two .plaina-canvas-delete');
  assert.deepEqual(await cdp.evaluate('secondChanges.at(-1).nodes.map(n=>n.id)'), ['sink']);
  assert.deepEqual(await cdp.evaluate('changes'), []);
  await cdp.evaluate('secondView.destroy()');
});

// Complete independent oracles: never derive expected positions or topology
// from a callback argument or the component's DOM.
const reportMoved = {
  nodes: [
    {id:'source',label:'Source',x:110,y:140,ports:[{id:'out',label:'Value',direction:'out'}]},
    {id:'sink',label:'Sink',x:420,y:120,ports:[{id:'in',label:'Input',direction:'in'}]},
  ], edges: [],
};
const reportKeyboard = {
  nodes: [
    {id:'source',label:'Source',x:81,y:120,ports:[{id:'out',label:'Value',direction:'out'}]},
    {id:'sink',label:'Sink',x:420,y:120,ports:[{id:'in',label:'Input',direction:'in'}]},
  ], edges: [],
};
const reportConnected = {
  nodes: [
    {id:'source',label:'Source',x:80,y:120,ports:[{id:'out',label:'Value',direction:'out'}]},
    {id:'sink',label:'Sink',x:420,y:120,ports:[{id:'in',label:'Input',direction:'in'}]},
  ], edges: [{id:'edge-1',source:{node:'source',port:'out'},target:{node:'sink',port:'in'}}],
};
const reportDeleted = {
  nodes: [{id:'sink',label:'Sink',x:420,y:120,ports:[{id:'in',label:'Input',direction:'in'}]}], edges: [],
};
const reportReplacement = {
  nodes: [
    {id:'sink',label:'Host sink',x:400,y:100,ports:[{id:'in',label:'Input',direction:'in'}]},
    {id:'source',label:'Host source',x:200,y:160,ports:[{id:'out',label:'Value',direction:'out'}]},
  ], edges: [{id:'host-wire',source:{node:'source',port:'out'},target:{node:'sink',port:'in'}}],
};

async function loadReporting({state = graph, action = '', mutate = false, form = false} = {}) {
  await load({state, setup:`
    window.failReport=true;window.effects=[];window.submissions=0;
    window.reportArguments=[];window.reportBytes=[];
    // Observe real APIs without replacing their behavior or contacting a backend.
    for(const [owner,name] of [[window,'fetch'],[XMLHttpRequest.prototype,'send'],
      [Navigator.prototype,'sendBeacon'],[Storage.prototype,'setItem'],
      [Storage.prototype,'removeItem'],[Storage.prototype,'clear'],
      [IDBFactory.prototype,'open'],[IDBFactory.prototype,'deleteDatabase'],
      [CacheStorage.prototype,'open']]) {
      const original=owner[name];owner[name]=function(...args){effects.push(name);return Reflect.apply(original,this,args)};
    }
    if(${form}){const form=document.createElement('form');container.before(form);form.append(container);
      form.addEventListener('submit',e=>{e.preventDefault();submissions++})}
  `, onChange:`value=>{
    reportArguments.push(value);reportBytes.push(JSON.stringify(value));
    changes.push(structuredClone(value));
    ${mutate ? "value.nodes[0].x=999;value.nodes[0].ports[0].label='Callback mutation';value.nodes.splice(1);value.edges.length=0;" : ''}
    ${action}
    if(failReport)throw new Error('FAKE_PRIVATE_ERROR graph='+JSON.stringify(value));
    return false; // A normal return, including false, is not an acknowledgement.
  }`});
}

async function assertReporting(available, scope = '#one') {
  const observed = await cdp.evaluate(`(()=>{const r=document.querySelector('${scope} .plaina-canvas-retry');
    const s=document.querySelector('${scope} .plaina-canvas-report-status');return {
      available:!!r && !r.disabled && !r.hidden && r.getClientRects().length>0,
      type:r?.type,label:r?.textContent,status:s?.textContent,role:s?.getAttribute('role')
    }})()`);
  assert.equal(observed.available, available);
  assert.equal(observed.type, 'button');
  assert.equal(observed.label, 'Retry edit');
  assert.equal(observed.role, 'status');
  if (available) {
    assert.equal(observed.status, 'Edit reporting is unconfirmed. Check with the host before choosing Retry edit.');
    assert.doesNotMatch(observed.status, /FAKE_PRIVATE_ERROR|Error:|stack|nodes|ports|source|sink/);
  } else assert.equal(observed.status, '');
}

async function assertVisibleGraph(expected, scope = '#one') {
  assert.deepEqual(await cdp.evaluate(`Array.from(document.querySelectorAll('${scope} .plaina-canvas-node')).map(n=>({id:n.dataset.node,label:n.querySelector('h3').textContent,x:n.style.left,y:n.style.top}))`),
    expected.nodes.map(n=>({id:n.id,label:n.label,x:`${n.x}px`,y:`${n.y}px`})), 'Completed edit remains visible');
  assert.deepEqual(await cdp.evaluate(`Array.from(document.querySelectorAll('${scope} .plaina-canvas-edge')).map(e=>e.dataset.edge)`), expected.edges.map(e=>e.id));
}

async function assertPresentationOnly(input = graph) {
  assert.deepEqual(await cdp.evaluate('input'), input, 'Caller input is unchanged');
  assert.deepEqual(await cdp.evaluate('[runs,effects,submissions]'), [[],[],0], 'Recovery performs no execution, network/storage call or form submission');
}

async function tabToRetry() {
  // Native Tab traverses the toolbar after Run; hidden/disabled controls cannot
  // pass this check. Activate with an actual browser Enter event.
  await cdp.evaluate(`document.querySelector('#one .plaina-canvas-run').focus()`);
  for (let i = 0; i < 6; i++) {
    await key('Tab');
    if (await cdp.evaluate(`document.activeElement.matches('#one .plaina-canvas-retry')`)) return;
  }
  assert.fail('Retry edit is not reachable by Tab');
}

for (const operation of ['drag','keyboard','wire','node deletion','edge deletion']) {
  test(`failed reporting retains exact ${operation} proposal for pointer retry`, async () => {
    const initial = operation.endsWith('deletion') ? savedGraph : graph;
    await loadReporting({state:initial,form:true});
    await assertReporting(false);
    let expected;
    if (operation === 'drag') {
      await drag('[data-node="source"] .plaina-canvas-node-title',30,20);
      expected = reportMoved;
    } else if (operation === 'keyboard') {
      await tabToCard('source',1); await key('ArrowRight');
      expected = reportKeyboard;
    } else if (operation === 'wire') {
      await wire('[data-node="source"] .out','[data-node="sink"] .in');
      expected = reportConnected;
    } else if (operation === 'node deletion') {
      await click('[data-node="source"] .plaina-canvas-node-title'); await key('Delete');
      expected = reportDeleted;
    } else {
      const middle = await cdp.evaluate(`(()=>{const path=document.querySelector('.plaina-canvas-edge');const p=path.getPointAtLength(path.getTotalLength()/2).matrixTransform(path.getScreenCTM());return {x:p.x,y:p.y}})()`);
      await pointer('mousePressed',middle.x,middle.y); await pointer('mouseReleased',middle.x,middle.y);
      await key('Backspace'); expected = graph;
    }
    assert.deepEqual(await cdp.evaluate('changes'), [expected]);
    await assertVisibleGraph(expected); await assertReporting(true);
    // Deletion leaves no selection: Retry still reports its entire proposal.
    if (operation.endsWith('deletion')) assert.equal(await cdp.evaluate(`document.querySelector('.plaina-canvas-delete').disabled`), true);
    await click('.plaina-canvas-retry');
    assert.deepEqual(await cdp.evaluate('changes'), [expected,expected]);
    await assertReporting(true); await assertVisibleGraph(expected);
    await cdp.evaluate('failReport=false');
    await click('.plaina-canvas-retry');
    assert.deepEqual(await cdp.evaluate('changes'), [expected,expected,expected]);
    await assertReporting(false); await assertVisibleGraph(expected);
    await assertPresentationOnly(initial);
    await click('.plaina-canvas-run');
    assert.equal(await cdp.evaluate('runs.length'), 1, 'Only the explicit Run control calls its handler');
    assert.equal(await cdp.evaluate('changes.length'), 3);
    assert.deepEqual(await cdp.evaluate('[effects,submissions]'), [[],0]);
  });
}

test('Tab and Enter retry detached proposals despite callback mutation and repeated throws', async () => {
  await loadReporting({mutate:true,form:true});
  await wire('[data-node="source"] .out','[data-node="sink"] .in');
  assert.deepEqual(await cdp.evaluate('changes'), [reportConnected]);
  await assertVisibleGraph(reportConnected); await assertWireEndpoints();
  await tabToRetry(); await key('Enter');
  assert.deepEqual(await cdp.evaluate('changes'), [reportConnected,reportConnected]);
  await assertReporting(true); await assertVisibleGraph(reportConnected);
  await cdp.evaluate('failReport=false');
  await tabToRetry(); await key('Enter');
  await assertReporting(false);
  assert.deepEqual(await cdp.evaluate('reportBytes'), Array(3).fill(JSON.stringify(reportConnected)), 'Retry preserves exact proposal bytes before callback mutation');
  assert.equal(await cdp.evaluate('new Set(reportArguments).size'), 3, 'Every report receives a fresh detached object');
  await cdp.evaluate(`document.querySelector('article[data-node="source"]').focus()`);
  await key('ArrowRight');
  const further = {
    nodes:[
      {id:'source',label:'Source',x:81,y:120,ports:[{id:'out',label:'Value',direction:'out'}]},
      {id:'sink',label:'Sink',x:420,y:120,ports:[{id:'in',label:'Input',direction:'in'}]},
    ],edges:[{id:'edge-1',source:{node:'source',port:'out'},target:{node:'sink',port:'in'}}],
  };
  assert.deepEqual(await cdp.evaluate('changes'), [reportConnected,reportConnected,reportConnected,further]);
  await assertVisibleGraph(further); await assertReporting(false);
  await assertPresentationOnly();
});

test('later ordinary edits replace the failed proposal and normal reporting clears it', async () => {
  await loadReporting();
  await drag('[data-node="source"] .plaina-canvas-node-title',30,20);
  await key('ArrowRight');
  const latest = {
    nodes:[
      {id:'source',label:'Source',x:111,y:140,ports:[{id:'out',label:'Value',direction:'out'}]},
      {id:'sink',label:'Sink',x:420,y:120,ports:[{id:'in',label:'Input',direction:'in'}]},
    ],edges:[],
  };
  await click('.plaina-canvas-retry');
  assert.deepEqual(await cdp.evaluate('changes'), [reportMoved,latest,latest]);
  await assertVisibleGraph(latest); await assertReporting(true);
  await cdp.evaluate('failReport=false');
  await click('[data-node="source"] .plaina-canvas-node-title'); await key('Delete');
  assert.deepEqual(await cdp.evaluate('changes'), [reportMoved,latest,latest,reportDeleted]);
  await assertReporting(false); await assertPresentationOnly();
});

test('view changes, selection, focus and cancellation preserve a completed failed proposal', async () => {
  await loadReporting();
  await drag('[data-node="source"] .plaina-canvas-node-title',30,20);
  await click('.plaina-canvas-zoom-in'); await click('.plaina-canvas-zoom-reset');
  const background = await cdp.evaluate(`(()=>{const r=document.querySelector('.plaina-canvas-viewport').getBoundingClientRect();return {x:r.left+700,y:r.top+400}})()`);
  await pointer('mousePressed',background.x,background.y);
  await pointer('mouseMoved',background.x+20,background.y+10);
  await pointer('mouseReleased',background.x+20,background.y+10);
  await click('[data-node="sink"] .plaina-canvas-node-title');
  const p = await point('[data-node="source"] .plaina-canvas-node-title');
  await pointer('mousePressed',p.x,p.y); await pointer('mouseMoved',p.x+50,p.y+30);
  await key('Escape'); await pointer('mouseReleased',p.x+50,p.y+30);
  await cdp.evaluate(`document.querySelector('.plaina-canvas-run').focus()`);
  assert.deepEqual(await cdp.evaluate('changes'), [reportMoved]);
  await assertReporting(true); await assertVisibleGraph(reportMoved);
  await click('.plaina-canvas-retry');
  assert.deepEqual(await cdp.evaluate('changes'), [reportMoved,reportMoved]);
  await assertPresentationOnly();
});

test('invalid replacement preserves recovery while authoritative replacement supersedes it silently', async () => {
  await loadReporting();
  await drag('[data-node="source"] .plaina-canvas-node-title',30,20);
  assert.equal(await cdp.evaluate(`(()=>{try{view.setState({nodes:[],edges:[{id:'bad'}]});return false}catch(e){return e instanceof TypeError}})()`), true);
  await assertVisibleGraph(reportMoved); await assertReporting(true);
  await click('.plaina-canvas-retry');
  assert.deepEqual(await cdp.evaluate('changes'), [reportMoved,reportMoved]);
  await assertFitSelectionEnabled(true);
  await cdp.evaluate(`window.oldRetry=document.querySelector('.plaina-canvas-retry');window.replacement=${JSON.stringify(reportReplacement)};view.setState(replacement);replacement.nodes[0].x=999;oldRetry.click()`);
  await assertFitSelectionEnabled(false);
  await assertVisibleGraph(reportReplacement); await assertReporting(false);
  assert.deepEqual(await cdp.evaluate('changes'), [reportMoved,reportMoved]);
  await assertPresentationOnly();
});

for (const duringRetry of [false,true]) {
  test(`synchronous authoritative replacement wins over a subsequent throw${duringRetry ? ' during retry' : ''}`, async () => {
    await loadReporting({action:`if(${duringRetry ? 'changes.length===2' : 'true'})view.setState(${JSON.stringify(reportReplacement)});`});
    await tabToCard('source',1); await key('ArrowRight');
    if (duringRetry) { await assertReporting(true); await tabToRetry(); await key('Enter'); }
    await assertVisibleGraph(reportReplacement); await assertReporting(false);
    assert.deepEqual(await cdp.evaluate('changes'), duringRetry ? [reportKeyboard,reportKeyboard] : [reportKeyboard]);
    if (!duringRetry) assert.equal(await cdp.evaluate(`document.activeElement.matches('article[data-node="source"]')`), true, 'Replacement preserves focus by stable ID');
    await cdp.evaluate(`document.querySelector('.plaina-canvas-retry').click()`);
    assert.equal(await cdp.evaluate('changes.length'), duringRetry ? 2 : 1);
    await assertPresentationOnly();
  });
}

test('an invalid synchronous replacement followed by a throw retains the attempted proposal', async () => {
  await loadReporting({action:`try{view.setState({nodes:[],edges:[{id:'bad'}]})}catch(e){if(!(e instanceof TypeError))throw e}`});
  await tabToCard('source',1); await key('ArrowRight');
  await assertVisibleGraph(reportKeyboard); await assertReporting(true);
  await click('.plaina-canvas-retry');
  assert.deepEqual(await cdp.evaluate('changes'), [reportKeyboard,reportKeyboard]);
  await assertPresentationOnly();
});

for (const unfinished of ['node drag','pointer wire','keyboard wire']) {
  test(`retry cancels an unfinished ${unfinished} before reporting the completed proposal`, async () => {
    await loadReporting();
    await drag('[data-node="source"] .plaina-canvas-node-title',30,20);
    let p;
    if (unfinished === 'keyboard wire') {
      await cdp.evaluate(`document.querySelector('[data-node="source"] .out').focus()`); await key('Enter');
      assert.equal(await cdp.evaluate(`document.querySelector('[data-node="source"] .out').getAttribute('aria-pressed')`), 'true');
    } else {
      p = await point(unfinished === 'node drag' ? '[data-node="source"] .plaina-canvas-node-title' : '[data-node="source"] .out');
      await cdp.evaluate(`document.querySelector('.plaina-canvas-viewport').addEventListener('pointerdown',e=>window.capturedId=e.pointerId,{once:true})`);
      await pointer('mousePressed',p.x,p.y); await pointer('mouseMoved',p.x+50,p.y+30);
      assert.equal(await cdp.evaluate(`document.querySelector('.plaina-canvas-viewport').hasPointerCapture(capturedId)`), true);
    }
    // Keyboard activation works while the original pointer is still captured.
    await tabToRetry(); await key('Enter');
    assert.deepEqual(await cdp.evaluate('changes'), [reportMoved,reportMoved]);
    await assertVisibleGraph(reportMoved); await assertReporting(true);
    assert.equal(await cdp.evaluate(`document.querySelector('.plaina-canvas-preview').style.display`), 'none');
    assert.equal(await cdp.evaluate(`document.querySelector('.plaina-canvas-port[aria-pressed="true"]')`), null);
    if (p) {
      assert.equal(await cdp.evaluate(`document.querySelector('.plaina-canvas-viewport').hasPointerCapture(capturedId)`), false);
      // Drop on a valid target: a stale wire would otherwise publish a connection.
      const end = await point('[data-node="sink"] .in');
      await pointer('mouseReleased',end.x,end.y);
    } else {
      await cdp.evaluate(`document.querySelector('[data-node="sink"] .in').focus()`); await key('Enter');
    }
    assert.deepEqual(await cdp.evaluate('changes'), [reportMoved,reportMoved], 'No stale gesture publishes after retry');
    await assertPresentationOnly();
  });
}

for (const duringRetry of [false,true]) {
  test(`destroy during reporting prevents subsequent writes and disables retained Retry DOM${duringRetry ? ' during retry' : ''}`, async () => {
    await loadReporting({action:`if(${duringRetry ? 'changes.length===2' : 'true'}){window.detachedRoot=document.querySelector('.plaina-canvas');window.detachedRetry=detachedRoot.querySelector('.plaina-canvas-retry');view.destroy();
      window.destroyWrites=[];window.destroyObserver=new MutationObserver(records=>destroyWrites.push(...records.map(r=>r.type)));destroyObserver.observe(detachedRoot,{subtree:true,childList:true,attributes:true,characterData:true});}`});
    await tabToCard('source',1); await key('ArrowRight');
    if (duringRetry) await click('.plaina-canvas-retry');
    assert.equal(await cdp.evaluate(`document.querySelector('#one').children.length`), 0);
    assert.deepEqual(await cdp.evaluate('destroyWrites'), [], 'No reporting status/DOM writes after callback destruction');
    await cdp.evaluate(`destroyObserver.disconnect();document.querySelector('#one').append(detachedRoot);detachedRetry.hidden=false;detachedRetry.disabled=false;view.setState(${JSON.stringify(graph)})`);
    await click('.plaina-canvas-retry');
    await cdp.evaluate('detachedRetry.focus()'); await key('Enter');
    assert.deepEqual(await cdp.evaluate('changes'), duringRetry ? [reportKeyboard,reportKeyboard] : [reportKeyboard], 'Reinserted controls have no listener');
    await assertPresentationOnly();
  });
}

test('two mounts own independent failed proposals and authoritative recovery', async () => {
  await loadReporting();
  await cdp.evaluate(`const second=document.createElement('main');second.id='two';second.style.cssText='left:500px;top:20px;width:450px;height:400px';document.body.append(second);
    window.secondChanges=[];window.secondRuns=[];window.secondView=mountCanvas({container:second,state:input,
      onChange:s=>{secondChanges.push(structuredClone(s));throw new Error('FAKE_PRIVATE_ERROR')},onRun:ids=>secondRuns.push(ids)})`);
  await cdp.evaluate(`document.querySelector('#one article[data-node="source"]').focus()`); await key('ArrowRight');
  await cdp.evaluate(`document.querySelector('#two article[data-node="source"]').focus()`); await key('ArrowRight');
  await assertReporting(true); await assertReporting(true,'#two');
  await cdp.evaluate(`view.setState(${JSON.stringify(reportReplacement)})`);
  await assertReporting(false); await assertReporting(true,'#two');
  await click('#two .plaina-canvas-retry');
  assert.deepEqual(await cdp.evaluate('changes'), [reportKeyboard]);
  assert.deepEqual(await cdp.evaluate('secondChanges'), [reportKeyboard,reportKeyboard]);
  await assertVisibleGraph(reportReplacement); await assertVisibleGraph(reportKeyboard,'#two');
  await assertPresentationOnly(); assert.deepEqual(await cdp.evaluate('secondRuns'), []);
});

async function tabToFit(scope = '#one') {
  await cdp.evaluate(`document.querySelector('${scope} .plaina-canvas-run').focus()`);
  for (let i = 0; i < 6; i++) {
    await key('Tab');
    if (await cdp.evaluate(`document.activeElement.matches('${scope} .plaina-canvas-fit')`)) return;
  }
  assert.fail('Fit graph is not reachable by Tab');
}

async function camera(scope = '#one') {
  return cdp.evaluate(`(()=>{const v=document.querySelector('${scope} .plaina-canvas-viewport');return {
    transform:v.querySelector('.plaina-canvas-scene').style.transform,
    zoom:new DOMMatrix(getComputedStyle(v.querySelector('.plaina-canvas-scene')).transform).a,
    scroll:[v.scrollLeft,v.scrollTop]}})()`);
}

async function assertFitted(scope = '#one') {
  // Read screen geometry independently of the component's camera calculation.
  const geometry = await cdp.evaluate(`(()=>{const v=document.querySelector('${scope} .plaina-canvas-viewport').getBoundingClientRect();
    const rect=r=>({left:r.left,top:r.top,right:r.right,bottom:r.bottom,width:r.width,height:r.height});
    return {viewport:rect(v),nodes:[...document.querySelectorAll('${scope} article')].map(n=>rect(n.getBoundingClientRect()))}})()`);
  const { viewport: v, nodes } = geometry;
  assert.ok(nodes.length > 0);
  for (const n of nodes) {
    assert.ok(n.left >= v.left + 23.9 && n.top >= v.top + 23.9
      && n.right <= v.right - 23.9 && n.bottom <= v.bottom - 23.9, JSON.stringify(geometry));
  }
  assert.ok(Math.abs((Math.min(...nodes.map(n=>n.left)) + Math.max(...nodes.map(n=>n.right))) / 2 - (v.left + v.right) / 2) < 0.15, 'Horizontal bounds are centered');
  assert.ok(Math.abs((Math.min(...nodes.map(n=>n.top)) + Math.max(...nodes.map(n=>n.bottom))) / 2 - (v.top + v.bottom) / 2) < 0.15, 'Vertical bounds are centered');
  assert.deepEqual((await camera(scope)).scroll, [0,0]);
  return geometry;
}

const distantFitGraph = {
  nodes: [
    {id:'source',label:'Literal records',x:-240,y:-180,details:{kind:'text',draft:'a,b'},ports:[
      {id:'unused',label:'Other',direction:'out'},
      {id:'out',label:'Records',direction:'out',format:{type:'text'}},
      {id:'third',label:'Third output',direction:'out'},
    ]},
    {id:'sink',label:'List preview',x:1400,y:1000,details:{kind:'preview'},ports:[
      {id:'in',label:'Records',direction:'in'},
      {id:'other',label:'Options',direction:'in'},
    ]},
    {id:'note',label:'Disconnected note',x:650,y:-210,ports:[],details:{tags:['retained']}},
  ],
  edges:[{id:'records-wire',source:{node:'source',port:'out'},target:{node:'sink',port:'in'},details:{label:'Literal data'}}],
};

test('Fit graph recovers measured disconnected and connected cards after zoom, pan and real Tab scrolling', async () => {
  await loadReporting({state:distantFitGraph,form:true});
  await cdp.evaluate(`failReport=false;document.querySelector('[data-node="note"]').style.width='237.5px'`);
  await click('.plaina-canvas-zoom-in');
  const background = await cdp.evaluate(`(()=>{const r=document.querySelector('.plaina-canvas-viewport').getBoundingClientRect();return {x:r.left+400,y:r.bottom-40}})()`);
  await pointer('mousePressed',background.x,background.y);
  await pointer('mouseMoved',background.x+40,background.y+25);
  await pointer('mouseReleased',background.x+40,background.y+25);
  await tabToCard('sink',6);
  assert.equal(await cdp.evaluate(`(()=>{const v=document.querySelector('.plaina-canvas-viewport');return v.scrollLeft>0 && v.scrollTop>0})()`), true);
  const heights = await cdp.evaluate(`Array.from(document.querySelectorAll('article')).map(n=>n.getBoundingClientRect().height)`);
  assert.ok(new Set(heights).size === 3, 'Real port rows produce varying measured card heights');
  await tabToFit(); await key('Enter');
  await assertFitted(); await assertWireEndpoints();
  await assertVisibleGraph(distantFitGraph); await assertPresentationOnly(distantFitGraph);
  assert.deepEqual(await cdp.evaluate('changes'), []);
  assert.equal(await cdp.evaluate(`document.activeElement.matches('.plaina-canvas-fit')`), true);
  assert.equal(await cdp.evaluate(`document.querySelector('[data-node="sink"]').classList.contains('is-selected')`), true, 'Fitting preserves stable selection');
  const zoom = (await camera()).zoom;
  await drag('[data-node="sink"] h3',-30,-20);
  const edited = await cdp.evaluate('changes');
  assert.equal(edited.length,1);
  const expected = structuredClone(distantFitGraph);
  const moved = edited[0].nodes[1];
  assert.ok(Math.abs(moved.x-(1400-30/zoom))<0.01);
  assert.ok(Math.abs(moved.y-(1000-20/zoom))<0.01);
  // Compare every other literal field, including metadata, labels and ports.
  expected.nodes[1].x=moved.x; expected.nodes[1].y=moved.y;
  assert.deepEqual(edited,[expected]);
  await assertWireEndpoints(); await assertPresentationOnly(distantFitGraph);
  await click('.plaina-canvas-run');
  assert.deepEqual(await cdp.evaluate('runs'),[['sink']]);
});

test('Fit graph selects the largest padded zoom using current fractional measured widths', async () => {
  const state = {nodes:[
    {id:'left',label:'Left',x:-100,y:-50,ports:[]},
    {id:'right',label:'Right',x:720,y:200,ports:[]},
  ],edges:[]};
  await loadReporting({state,form:true});
  await cdp.evaluate(`document.querySelector('[data-node="right"]').style.width='240.5px'`);
  await click('.plaina-canvas-fit');
  const geometry = await assertFitted();
  // Authored occupied width: -100 through 720 + 240.5 = 1060.5.
  // At 900 CSS px wide, 852 remain after the two 24px margins.
  assert.ok(Math.abs((await camera()).zoom - 852/1060.5)<0.000001);
  assert.ok(Math.abs(geometry.nodes[0].left-geometry.viewport.left-24)<0.1);
  assert.ok(Math.abs(geometry.viewport.right-geometry.nodes[1].right-24)<0.1);
  assert.deepEqual(await cdp.evaluate('changes'),[]);
  await assertPresentationOnly(state);
});

for (const axis of ['vertical','horizontal']) {
  test(`Fit graph uses the final narrow viewport when the zoom label changes ${axis === 'vertical' ? 'from two to three' : 'from three to two'} digits`, async () => {
    const state = {nodes:[
      {id:'first',label:'First',x:-100,y:0,ports:[],details:{tags:['retained']}},
      {id:'second',label:'Second',x:axis === 'vertical' ? -100 : 520,y:axis === 'vertical' ? 318 : 0,ports:[]},
    ],edges:[]};
    await loadReporting({state,form:true});
    await cdp.evaluate(`document.querySelector('#one').style.width='387px'`);
    if (axis === 'vertical') {
      for (let i = 0; i < 12; i++) await click('.plaina-canvas-zoom-out');
    }
    assert.equal(await cdp.evaluate(`document.querySelector('.plaina-canvas-zoom-reset').textContent`),axis === 'vertical' ? '35%' : '100%');
    // Actual pointer input and supplied CSS reproduce the label-dependent
    // toolbar wrapping. Read the final viewport, not the pre-Fit dimensions.
    await click('.plaina-canvas-fit');
    const geometry = await assertFitted();
    assert.equal(geometry.viewport.width,387);
    // Literal card bounds: 318 + 82 = 400 high, or 620 + 180 = 800 wide.
    const expectedZoom = axis === 'vertical' ? (geometry.viewport.height - 48)/400 : 339/800;
    assert.ok(Math.abs((await camera()).zoom - expectedZoom)<0.000001,'Largest zoom uses the final usable viewport');
    assert.equal(await cdp.evaluate(`document.querySelector('.plaina-canvas-zoom-reset').textContent`),`${Math.round(expectedZoom*100)}%`);
    assert.equal(await cdp.evaluate(`document.querySelector('.plaina-canvas-status').textContent`),'Graph fitted.');
    assert.deepEqual(await cdp.evaluate('changes'),[]);
    await assertVisibleGraph(state); await assertPresentationOnly(state);
  });
}

test('Fit graph preserves padding and centering in a fractional-width panel', async () => {
  const state = {nodes:[
    {id:'left',label:'Left',x:-100,y:-50,ports:[]},
    {id:'right',label:'Right',x:1720,y:200,ports:[]},
  ],edges:[]};
  await loadReporting({state,form:true});
  await cdp.evaluate(`document.querySelector('#one').style.width='900.5px'`);
  await tabToFit(); await key('Enter');
  const geometry = await assertFitted();
  assert.equal(geometry.viewport.width,900.5);
  // The 2000-unit authored span has 852.5 CSS pixels available at this width.
  assert.ok(Math.abs((await camera()).zoom - 0.42625)<0.000001);
  assert.deepEqual(await cdp.evaluate('changes'),[]);
  await assertVisibleGraph(state); await assertPresentationOnly(state);
});

for (const resize of [false,true]) {
  test(`Fit graph preserves fractional-height padding and centering${resize ? ' after an explicit width resize' : ''}`, async () => {
    const state = {nodes:[
      {id:'top',label:'Top',x:-100,y:-100,ports:[]},
      {id:'bottom',label:'Bottom',x:200,y:1120,ports:[]},
    ],edges:[]};
    await loadReporting({state,form:true});
    await cdp.evaluate(`document.querySelector('#one').style.height='700.5px';
      document.querySelectorAll('article').forEach(n=>n.style.height='180px')`);
    await click('.plaina-canvas-fit');
    if (resize) {
      const before = await camera();
      await cdp.evaluate(`document.querySelector('#one').style.width='650.25px'`);
      await cdp.evaluate('new Promise(requestAnimationFrame)');
      assert.deepEqual(await camera(),before,'Resizing never silently refits');
      await tabToFit(); await key('Enter');
      const resized = await assertFitted();
      assert.equal(resized.viewport.height % 1,0.5,'Toolbar reflow retains fractional viewport height');
    } else {
      const geometry = await assertFitted();
      // The real toolbar and status leave 621.5px. The two 180px-tall cards
      // occupy -100 through 1300, so the padded height selects 573.5 / 1400.
      assert.equal(geometry.viewport.height,621.5);
      assert.ok(Math.abs((await camera()).zoom - 573.5/1400)<0.000001);
    }
    assert.deepEqual(await cdp.evaluate('changes'),[]);
    await assertVisibleGraph(state); await assertPresentationOnly(state);
  });
}

for (const width of [900,900.25,901]) {
  for (const zoomSteps of [0,2,3,-3]) {
    test(`Fit graph respects the exact minimum-zoom boundary in a ${width}px panel after ${zoomSteps} zoom steps`, async () => {
      const state = {nodes:[
        {id:'left',label:'Left',x:-100,y:-50,ports:[]},
        {id:'right',label:'Right',x:2155,y:200,ports:[]},
      ],edges:[]};
      await loadReporting({state,form:true});
      await cdp.evaluate(`document.querySelector('#one').style.width='${width}px'`);
      for (let i = 0; i < Math.abs(zoomSteps); i++) {
        await click(zoomSteps > 0 ? '.plaina-canvas-zoom-in' : '.plaina-canvas-zoom-out');
      }
      await tabToFit();
      const before = await camera();
      await key('Enter');
      // This 2435-unit span needs exactly 852.25px at 35%, plus 48px padding.
      if (width === 900) {
        assert.deepEqual(await camera(),before);
        assert.match(await cdp.evaluate(`document.querySelector('.plaina-canvas-status').textContent`),/too large.*35%/);
      } else {
        const geometry = await assertFitted();
        assert.equal(geometry.viewport.width,width);
        assert.ok(Math.abs((await camera()).zoom - (width === 900.25 ? 0.35 : 853/2435))<0.000001);
        assert.equal(await cdp.evaluate(`document.querySelector('.plaina-canvas-status').textContent`),'Graph fitted.');
      }
      assert.deepEqual(await cdp.evaluate('changes'),[]);
      await assertVisibleGraph(state); await assertPresentationOnly(state);
    });
  }
}

for (const width of [900,900.125,900.25]) {
  for (const zoomSteps of [0,2,-3]) {
    test(`Fit graph validates fractional-origin cards at minimum zoom in a ${width}px panel after ${zoomSteps} zoom steps`, async () => {
      const state = {nodes:[
        {id:'left',label:'Left',x:-386.82,y:-50,ports:[],details:{tags:['retained']}},
        {id:'right',label:'Right',x:1868.18,y:200,ports:[]},
      ],edges:[]};
      await loadReporting({state,form:true});
      await cdp.evaluate(`document.querySelector('#one').style.width='${width}px'`);
      for (let i = 0; i < Math.abs(zoomSteps); i++) {
        await click(zoomSteps > 0 ? '.plaina-canvas-zoom-in' : '.plaina-canvas-zoom-out');
      }
      if (zoomSteps === 0) await tabToFit();
      const before = await camera();
      if (zoomSteps === 0) await key('Enter');
      else await click('.plaina-canvas-fit');
      // Literal decimal extent: 1868.18 + 180 - (-386.82) = 2435.
      // At 35% it needs 852.25px, plus 48px padding. Neither 900 nor
      // 900.125px is enough; allowing arithmetic roundoff must not relax padding.
      if (width < 900.25) {
        assert.deepEqual(await camera(),before,'A real minimum-zoom refusal preserves the camera');
        assert.match(await cdp.evaluate(`document.querySelector('.plaina-canvas-status').textContent`),/too large.*35%/);
      } else {
        const geometry = await assertFitted();
        assert.equal(geometry.viewport.width,900.25);
        assert.equal((await camera()).zoom,0.35);
        for (const rect of geometry.nodes) {
          assert.ok(rect.left >= geometry.viewport.left + 24 - 0.001
            && rect.right <= geometry.viewport.right - 24 + 0.001,JSON.stringify(geometry));
        }
        assert.equal(await cdp.evaluate(`document.querySelector('.plaina-canvas-status').textContent`),'Graph fitted.');
      }
      await assertVisibleGraph(state);
      assert.deepEqual(await cdp.evaluate('changes'),[]);
      await assertPresentationOnly(state);
      // A later separate edit exposes the entire retained graph, including the
      // fractional coordinates and metadata, without a private state getter.
      await cdp.evaluate(`failReport=false;document.querySelector('article[data-node="left"]').focus()`);
      await key('ArrowRight');
      const edited = structuredClone(state); edited.nodes[0].x = -385.82;
      assert.deepEqual(await cdp.evaluate('changes'),[edited]);
      await assertPresentationOnly(state);
    });
  }
}

test('a compact negative-coordinate graph fits at the 250% limit and ordinary zoom stays compatible', async () => {
  const state={nodes:[{id:'compact',label:'Compact',x:-320,y:-850,ports:[]}],edges:[]};
  await loadReporting({state,form:true});
  await click('.plaina-canvas-fit'); await assertFitted();
  assert.equal((await camera()).zoom,2.5);
  await click('.plaina-canvas-zoom-in');
  assert.equal((await camera()).zoom,2.5);
  await click('.plaina-canvas-zoom-reset');
  assert.deepEqual(await camera(),{transform:'translate(0px, 0px) scale(1)',zoom:1,scroll:[0,0]});
  await click('.plaina-canvas-fit');
  const anchor=await point('article h3');
  await cdp.call('Input.dispatchMouseEvent',{type:'mouseWheel',x:anchor.x,y:anchor.y,deltaX:0,deltaY:100});
  await waitFor(async()=> (await camera()).zoom<2.5);
  const after=await point('article h3');
  assert.ok(Math.abs(after.x-anchor.x)<0.1 && Math.abs(after.y-anchor.y)<0.1);
  for(let i=0;i<30;i++) await click('.plaina-canvas-zoom-out');
  assert.equal((await camera()).zoom,0.35);
  assert.deepEqual(await cdp.evaluate('changes'),[]); await assertPresentationOnly(state);
});

test('Fit graph retains a failed proposal and selected Run IDs without retrying or discarding the edit', async () => {
  await loadReporting({state:guardedGraph,form:true});
  await drag('[data-node="source"] h3',30,20);
  const expected=structuredClone(guardedGraph);expected.nodes[0].x=110;expected.nodes[0].y=140;
  await assertReporting(true);
  await click('.plaina-canvas-fit'); await assertFitted(); await assertReporting(true);
  await click('.plaina-canvas-fit-selection');
  assert.equal(await canvasText('.plaina-canvas-status'),'Selection fitted.');
  await assertReporting(true);
  await assertVisibleGraph(expected);
  assert.deepEqual(await cdp.evaluate('changes'),[expected]);
  await assertPresentationOnly(guardedGraph);
  await click('.plaina-canvas-run');
  assert.deepEqual(await cdp.evaluate('runs'),[['source']]);
  await assertReporting(true);
  await click('.plaina-canvas-retry');
  assert.deepEqual(await cdp.evaluate('changes'),[expected,expected], 'Later explicit retry gets the original full proposal');
  assert.deepEqual(await cdp.evaluate('[effects,submissions]'),[[],0]);
});

for(const unfinished of ['node drag','pointer wire','keyboard wire','pan']) {
  test(`Fit graph cancels an unfinished ${unfinished} without stale publication`, async () => {
    await loadReporting({state:guardedGraph,form:true});
    let p;
    if(unfinished==='keyboard wire') {
      await cdp.evaluate(`document.querySelector('[data-node="source"] .out').focus()`); await key('Enter');
      assert.equal(await cdp.evaluate(`document.querySelector('.plaina-canvas-port[aria-pressed="true"]')!==null`),true);
    } else {
      p=unfinished==='pan' ? {x:800,y:550} : await point(unfinished==='node drag' ? '[data-node="source"] h3' : '[data-node="source"] .out');
      await cdp.evaluate(`document.querySelector('.plaina-canvas-viewport').addEventListener('pointerdown',e=>window.capturedId=e.pointerId,{once:true})`);
      await pointer('mousePressed',p.x,p.y); await pointer('mouseMoved',p.x+50,p.y+30);
      assert.equal(await cdp.evaluate(`document.querySelector('.plaina-canvas-viewport').hasPointerCapture(capturedId)`),true);
    }
    await tabToFit(); await key('Enter');
    await assertFitted(); await assertVisibleGraph(guardedGraph); await assertWireEndpoints();
    assert.equal(await cdp.evaluate(`document.querySelector('.plaina-canvas-preview').style.display`),'none');
    assert.equal(await cdp.evaluate(`document.querySelector('.plaina-canvas-port[aria-pressed="true"]')`),null);
    if(p) {
      assert.equal(await cdp.evaluate(`document.querySelector('.plaina-canvas-viewport').hasPointerCapture(capturedId)`),false);
      const end=await point('[data-node="sink"] .in');
      await pointer('mouseReleased',end.x,end.y);
    } else {
      await cdp.evaluate(`document.querySelector('[data-node="sink"] .in').focus()`); await key('Enter');
      assert.equal(await cdp.evaluate(`document.querySelector('[data-node="sink"] .in').getAttribute('aria-pressed')`),'true','The next port starts a fresh connection');
      await key('Escape');
    }
    assert.deepEqual(await cdp.evaluate('changes'),[]);
    await assertPresentationOnly(guardedGraph);
  });
}

test('hidden and resized views require an explicit Fit retry against their current geometry', async () => {
  await loadReporting({state:savedGraph,form:true});
  await cdp.evaluate(`view.destroy();document.querySelector('#one').style.cssText+=';display:none;width:450px';window.view=mountCanvas({container:document.querySelector('#one'),state:input,onChange:s=>changes.push(s),onRun:ids=>runs.push(ids)})`);
  const initial=await camera();
  // Hidden controls cannot receive real input; programmatic activation exercises
  // the same refusal, followed by actual input once the host reveals the canvas.
  await cdp.evaluate(`document.querySelector('.plaina-canvas-fit').click()`);
  assert.deepEqual(await camera(),initial);
  assert.match(await cdp.evaluate(`document.querySelector('.plaina-canvas-status').textContent`),/Show or enlarge.*Fit graph again/);
  await cdp.evaluate(`document.querySelector('#one').style.display=''`);
  await cdp.evaluate('new Promise(requestAnimationFrame)');
  assert.deepEqual(await camera(),initial,'Becoming visible never refits');
  await click('.plaina-canvas-fit'); await assertFitted(); await assertWireEndpoints();
  const fitted=await camera();
  await cdp.evaluate(`document.querySelector('#one').style.width='700px';document.querySelector('#one').style.height='550px'`);
  await cdp.evaluate('new Promise(requestAnimationFrame)');
  assert.deepEqual(await camera(),fitted,'Resize only refreshes wires');
  await tabToFit(); await key('Enter'); await assertFitted(); await assertWireEndpoints();
  assert.notEqual((await camera()).zoom,fitted.zoom);
  assert.deepEqual(await cdp.evaluate('changes'),[]); await assertPresentationOnly(savedGraph);
});

test('empty Fit resets pan, zoom and native scroll without editing', async () => {
  await loadReporting({state:savedGraph,form:true});
  await click('.plaina-canvas-zoom-in');
  await pointer('mousePressed',800,550); await pointer('mouseMoved',850,575); await pointer('mouseReleased',850,575);
  await cdp.evaluate(`view.setState({nodes:[],edges:[]});const spacer=document.createElement('div');spacer.style.cssText='position:absolute;left:2000px;top:2000px;width:20px;height:20px';document.querySelector('.plaina-canvas-viewport').append(spacer);document.querySelector('.plaina-canvas-viewport').scrollTo(100,100)`);
  assert.notDeepEqual((await camera()).scroll,[0,0]);
  await click('.plaina-canvas-fit');
  assert.deepEqual(await camera(),{transform:'translate(0px, 0px) scale(1)',zoom:1,scroll:[0,0]});
  assert.match(await cdp.evaluate(`document.querySelector('.plaina-canvas-status').textContent`),/Empty.*100%/);
  assert.deepEqual(await cdp.evaluate('changes'),[]); await assertPresentationOnly(savedGraph);
});

test('Fit refuses oversized and unrepresentable graphs, preserves camera and recovers with authoritative state', async () => {
  await loadReporting({state:savedGraph,form:true});
  await click('.plaina-canvas-zoom-in');
  await pointer('mousePressed',800,550); await pointer('mouseMoved',850,575); await pointer('mouseReleased',850,575);
  const before=await camera();
  const oversized=structuredClone(savedGraph);oversized.nodes[1].x=10000;
  await cdp.evaluate(`view.setState(${JSON.stringify(oversized)})`);
  await click('.plaina-canvas-fit');
  assert.deepEqual(await camera(),before); await assertVisibleGraph(oversized);
  assert.match(await cdp.evaluate(`document.querySelector('.plaina-canvas-status').textContent`),/too large.*35%.*Fit graph again/);
  for(const x of [1e100,Number.MAX_VALUE]) {
    const huge=structuredClone(graph);huge.nodes[0].x=x;
    await cdp.evaluate(`view.setState(${JSON.stringify(huge)})`);
    await tabToFit(); await key('Enter');
    assert.deepEqual(await camera(),before);
    assert.match(await cdp.evaluate(`document.querySelector('.plaina-canvas-status').textContent`),/geometry.*Correct.*Fit graph again/);
  }
  await cdp.evaluate(`view.setState(${JSON.stringify(savedGraph)});window.replacementRefused=false;try{view.setState({nodes:[{id:'bad',x:null}],edges:[]})}catch{replacementRefused=true}`);
  assert.equal(await cdp.evaluate('replacementRefused'),true);
  await assertVisibleGraph(savedGraph);
  await click('.plaina-canvas-fit'); await assertFitted(); await assertWireEndpoints();
  assert.deepEqual(await cdp.evaluate('changes'),[]); await assertPresentationOnly(savedGraph);
});

test('a too-small Fit refusal cancels a drag but preserves its accepted camera and graph', async () => {
  await loadReporting({form:true});
  await click('.plaina-canvas-zoom-in');
  const before=await camera();
  const p=await point('[data-node="source"] h3');
  await pointer('mousePressed',p.x,p.y); await pointer('mouseMoved',p.x+50,p.y+30);
  await cdp.evaluate(`document.querySelector('.plaina-canvas-viewport').style.flex='0 0 40px'`);
  await tabToFit(); await key('Enter');
  assert.deepEqual(await camera(),before); await assertVisibleGraph(graph);
  assert.match(await cdp.evaluate(`document.querySelector('.plaina-canvas-status').textContent`),/enlarge.*Fit graph again/);
  await pointer('mouseReleased',p.x+50,p.y+30);
  await cdp.evaluate(`document.querySelector('.plaina-canvas-viewport').style.flex=''`);
  await click('.plaina-canvas-fit'); await assertFitted();
  assert.deepEqual(await cdp.evaluate('changes'),[]); await assertPresentationOnly();
});

test('Fit refusal preserves native Tab scrolling and browser precision failures leave no invalid camera', async () => {
  const state=structuredClone(savedGraph);state.nodes[1].x=10000;state.nodes[1].y=1000;
  await loadReporting({state,form:true});
  await tabToCard('sink',4);
  assert.ok((await camera()).scroll[0]>0);
  await tabToFit();
  const before=await camera();
  await key('Enter');
  assert.deepEqual(await camera(),before); await assertWireEndpoints();
  await assertVisibleGraph(state);
  const precisionGraph={nodes:[{id:'far',label:'Far',x:30000001.25,y:30000001.25,ports:[]}],edges:[]};
  await cdp.evaluate(`view.setState(${JSON.stringify(precisionGraph)})`);
  const prior=await camera();
  await click('.plaina-canvas-fit');
  assert.deepEqual(await camera(),prior);
  assert.match(await cdp.evaluate(`document.querySelector('.plaina-canvas-status').textContent`),/geometry.*Correct/);
  assert.deepEqual(await cdp.evaluate('changes'),[]); await assertPresentationOnly(state);
});

test('two Fit controls keep cameras and focus independent and retained controls are inert after destroy', async () => {
  await loadReporting({state:savedGraph,form:true});
  await cdp.evaluate(`const second=document.createElement('main');second.id='two';second.style.cssText='left:510px;top:30px;width:450px;height:500px';document.body.append(second);
    window.secondChanges=[];window.secondRuns=[];window.secondView=mountCanvas({container:second,state:input,onChange:s=>secondChanges.push(s),onRun:ids=>secondRuns.push(ids)})`);
  const secondBefore=await camera('#two');
  await tabToFit(); await key('Enter'); await assertFitted();
  assert.deepEqual(await camera('#two'),secondBefore);
  assert.equal(await cdp.evaluate(`document.activeElement.matches('#one .plaina-canvas-fit')`),true);
  const firstFitted=await camera();
  await click('#two .plaina-canvas-fit'); await assertFitted('#two');
  assert.deepEqual(await camera(),firstFitted);
  assert.equal(await cdp.evaluate(`document.activeElement.matches('#two .plaina-canvas-fit')`),true);
  await cdp.evaluate(`window.oldRoot=document.querySelector('#one .plaina-canvas');window.oldFit=oldRoot.querySelector('.plaina-canvas-fit');view.destroy();view.destroy();document.querySelector('#one').append(oldRoot);
    window.destroyWrites=[];window.destroyObserver=new MutationObserver(records=>destroyWrites.push(...records.map(r=>r.type)));destroyObserver.observe(oldRoot,{subtree:true,childList:true,attributes:true,characterData:true});`);
  await click('#one .plaina-canvas-fit'); await tabToFit(); await key('Enter');
  await cdp.evaluate(`document.querySelector('#one').style.width='650px';oldRoot.querySelector('article').style.width='210px';oldFit.click();view.setState({nodes:[],edges:[]})`);
  // Exclude only the explicit host mutation above; subsequent observer callbacks
  // must produce no paint, status or control updates on the destroyed mount.
  await cdp.evaluate('new Promise(requestAnimationFrame)');
  assert.deepEqual(await cdp.evaluate('destroyWrites'),['attributes']);
  assert.deepEqual(await camera(),firstFitted);
  await cdp.evaluate('destroyObserver.disconnect();secondView.destroy()');
  assert.deepEqual(await cdp.evaluate('[changes,secondChanges,secondRuns]'),[[],[],[]]);
  await assertPresentationOnly(savedGraph);
});

// Literal independent group oracles: order, metadata and crossing topology are
// part of the assertion, not reconstructed from component-owned coordinates.
const groupGraph = {
  nodes: [
    {id:'a',label:'A',x:20,y:30,ports:[{id:'out',label:'Out',direction:'out',data:null}],data:{value:false,amount:7}},
    {id:'b',label:'B',x:120,y:80,ports:[{id:'in',label:'In',direction:'in'},{id:'out',label:'Out',direction:'out'}],data:null},
    {id:'c',label:'C',x:300,y:90,ports:[{id:'in',label:'In',direction:'in'}],data:false},
  ],
  edges:[
    {id:'internal',source:{node:'a',port:'out'},target:{node:'b',port:'in'},data:0},
    {id:'crossing',source:{node:'b',port:'out'},target:{node:'c',port:'in'},data:{keep:null}},
    {id:'untouched',source:{node:'a',port:'out'},target:{node:'c',port:'in'},data:false},
  ],
};
const groupMoved = {
  nodes: [
    {id:'a',label:'A',x:45,y:20,ports:[{id:'out',label:'Out',direction:'out',data:null}],data:{value:false,amount:7}},
    {id:'b',label:'B',x:145,y:70,ports:[{id:'in',label:'In',direction:'in'},{id:'out',label:'Out',direction:'out'}],data:null},
    {id:'c',label:'C',x:300,y:90,ports:[{id:'in',label:'In',direction:'in'}],data:false},
  ],
  edges:[
    {id:'internal',source:{node:'a',port:'out'},target:{node:'b',port:'in'},data:0},
    {id:'crossing',source:{node:'b',port:'out'},target:{node:'c',port:'in'},data:{keep:null}},
    {id:'untouched',source:{node:'a',port:'out'},target:{node:'c',port:'in'},data:false},
  ],
};
async function shiftClickCard(id, scope = '#one') {
  const p=await point(`${scope} article[data-node="${id}"] h3`);
  await pointer('mousePressed',p.x,p.y,{modifiers:8});
  await pointer('mouseReleased',p.x,p.y,{modifiers:8});
}
async function selectGroup() {
  await shiftClickCard('b'); await shiftClickCard('a');
  await assertGroup(['a','b'],'a');
}
async function assertGroup(ids, focused, scope = '#one') {
  assert.deepEqual(await cdp.evaluate(`Array.from(document.querySelectorAll('${scope} article.is-selected')).map(n=>n.dataset.node)`),ids);
  assert.deepEqual(await cdp.evaluate(`Array.from(document.querySelectorAll('${scope} article[aria-pressed="true"]')).map(n=>n.dataset.node)`),ids);
  if(focused) assert.equal(await cdp.evaluate('document.activeElement.dataset.node'),focused);
}
async function groupPositions(scope = '#one') {
  return cdp.evaluate(`Array.from(document.querySelectorAll('${scope} article')).map(n=>[n.dataset.node,n.style.left,n.style.top])`);
}
async function assertGroupWires() {
  const wires=await cdp.evaluate(`Array.from(document.querySelectorAll('#one .plaina-canvas-edge')).map(path=>{
    const ends={internal:['a','out','b','in'],crossing:['b','out','c','in'],untouched:['a','out','c','in']}[path.dataset.edge];
    const source=document.querySelector('article[data-node="'+ends[0]+'"] [data-port="'+ends[1]+'"]').getBoundingClientRect();
    const target=document.querySelector('article[data-node="'+ends[2]+'"] [data-port="'+ends[3]+'"]').getBoundingClientRect();
    const matrix=path.getScreenCTM();const start=path.getPointAtLength(0).matrixTransform(matrix),end=path.getPointAtLength(path.getTotalLength()).matrixTransform(matrix);
    return [start.x-source.right,start.y-source.top-source.height/2,end.x-target.left,end.y-target.top-target.height/2];
  })`);
  assert.equal(wires.length,3);
  for(const differences of wires) for(const difference of differences) assert.ok(Math.abs(difference)<0.15,JSON.stringify(wires));
}

test('real Shift primary toggles drag a frozen connected group once and Run uses graph order', async () => {
  await load({state:groupGraph,setup:`(function freeze(v){if(v && typeof v==='object'){Object.values(v).forEach(freeze);Object.freeze(v)}})(input)`});
  await selectGroup();
  assert.deepEqual(await cdp.evaluate('[changes,runs]'),[[],[]]);
  await drag('article[data-node="a"] h3',25,-10);
  assert.deepEqual(await cdp.evaluate('changes'),[groupMoved]);
  assert.deepEqual(await groupPositions(),[['a','45px','20px'],['b','145px','70px'],['c','300px','90px']]);
  await assertGroup(['a','b'],'a'); // Includes the drag's trailing physical click.
  await assertGroupWires();
  assert.deepEqual(await cdp.evaluate('[input,runs]'),[groupGraph,[]]);
  await click('.plaina-canvas-run');
  assert.deepEqual(await cdp.evaluate('runs'),[['a','b']]);
  assert.deepEqual(await cdp.evaluate('changes'),[groupMoved]);
  await cdp.evaluate(`changes[0].nodes[0].data.amount=999;changes[0].edges.length=0`);
  await drag('article[data-node="a"] h3',-25,10);
  assert.deepEqual(await cdp.evaluate('changes.at(-1)'),groupGraph,'Reports detach all records');
});

test('real Tab and both command-Space modifiers preserve group focus, membership removal and empty Run', async () => {
  await load({state:groupGraph});
  // Real Tab walks connections before cards. Focus initially selects a singleton.
  await tabToCard('a',4);
  await key(' ','Space',{modifiers:2}); // Remove A, leaving an explicit empty set.
  await key('Tab'); await key('Tab');
  assert.equal(await cdp.evaluate('document.activeElement.dataset.node'),'b');
  await assertGroup([],'b');
  await key(' ','Space',{modifiers:2});
  await key('Tab','Tab',{modifiers:8}); await key('Tab','Tab',{modifiers:8});
  assert.equal(await cdp.evaluate('document.activeElement.dataset.node'),'a');
  await assertGroup(['b'],'a');
  await key(' ','Space',{modifiers:4});
  await assertGroup(['a','b'],'a');
  // Tab across ports, cards and a connection must not change group membership.
  for(let i=0;i<5;i++) await key('Tab');
  await assertGroup(['a','b']);
  await shiftClickCard('b'); await assertGroup(['a'],'b');
  await shiftClickCard('a'); await assertGroup([],'a');
  assert.deepEqual(await cdp.evaluate('[changes,runs,input]'),[[],[],groupGraph]);
  await click('.plaina-canvas-run');
  assert.deepEqual(await cdp.evaluate('runs'),[['a','b','c']]);
  await click('article[data-node="b"] h3'); await assertGroup(['b'],'b');
  await click('.plaina-canvas-run');
  assert.deepEqual(await cdp.evaluate('runs'),[['a','b','c'],['b']]);
});

test('group arrows retain complete topology and focus while an unselected focused card positions alone', async () => {
  await load({state:groupGraph}); await selectGroup();
  await key('ArrowRight'); await key('ArrowUp','ArrowUp',{modifiers:8});
  const expected={nodes:[
    {id:'a',label:'A',x:21,y:20,ports:[{id:'out',label:'Out',direction:'out',data:null}],data:{value:false,amount:7}},
    {id:'b',label:'B',x:121,y:70,ports:[{id:'in',label:'In',direction:'in'},{id:'out',label:'Out',direction:'out'}],data:null},
    {id:'c',label:'C',x:300,y:90,ports:[{id:'in',label:'In',direction:'in'}],data:false},
  ],edges:groupGraph.edges};
  assert.equal(await cdp.evaluate('changes.length'),2);
  assert.deepEqual(await cdp.evaluate('changes.at(-1)'),expected);
  await assertGroup(['a','b'],'a'); await assertGroupWires();
  await cdp.evaluate(`document.querySelector('article[data-node="c"]').focus()`);
  await assertGroup(['a','b'],'c'); await key('ArrowLeft');
  assert.deepEqual(await cdp.evaluate('changes.at(-1)'),{nodes:[expected.nodes[0],expected.nodes[1],{id:'c',label:'C',x:299,y:90,ports:[{id:'in',label:'In',direction:'in'}],data:false}],edges:groupGraph.edges});
  await assertGroup(['c'],'c');
  assert.deepEqual(await cdp.evaluate('[runs,input]'),[[],groupGraph]);
});

for(const action of ['Delete','Backspace','button']) {
  test(`group ${action} removes internal and crossing edges once in one detached edit`, async () => {
    await load({state:groupGraph}); await selectGroup();
    if(action==='button') await click('.plaina-canvas-delete'); else await key(action);
    assert.deepEqual(await cdp.evaluate('changes'),[{nodes:[{id:'c',label:'C',x:300,y:90,ports:[{id:'in',label:'In',direction:'in'}],data:false}],edges:[]}]);
    assert.deepEqual(await cdp.evaluate('[runs,input]'),[[],groupGraph]);
    await assertGroup([]);
  });
}

for(const cancellation of ['Escape','injected pointercancel','injected lostpointercapture','Fit','setState','destroy']) {
  test(`group ${cancellation} rolls back all provisional members with no stale release`, async () => {
    await load({state:groupGraph}); await selectGroup();
    await cdp.evaluate(`window.oldRoot=document.querySelector('.plaina-canvas');window.oldRun=oldRoot.querySelector('.plaina-canvas-run');oldRoot.addEventListener('pointerdown',e=>window.capturedId=e.pointerId,{once:true})`);
    const p=await point('article[data-node="a"] h3');
    await pointer('mousePressed',p.x,p.y); await pointer('mouseMoved',p.x+25,p.y-10);
    assert.deepEqual(await groupPositions(),[['a','45px','20px'],['b','145px','70px'],['c','300px','90px']]);
    if(cancellation==='Escape') await key('Escape');
    else if(cancellation.startsWith('injected')) {
      // Inject lifecycle evidence only: initial hit testing and movement are CDP mouse input.
      await cdp.evaluate(`document.querySelector('.plaina-canvas-viewport').dispatchEvent(new PointerEvent('${cancellation.split(' ')[1]}',{pointerId:capturedId,bubbles:true}))`);
    } else if(cancellation==='Fit') await cdp.evaluate(`document.querySelector('.plaina-canvas-fit').click()`);
    else if(cancellation==='setState') await cdp.evaluate('view.setState(input)');
    else await cdp.evaluate(`window.oldCards=[...oldRoot.querySelectorAll('article')];view.destroy();document.querySelector('#one').append(oldRoot);oldRun.click();oldRoot.querySelector('.plaina-canvas-fit').click();oldCards[0].focus();oldCards[0].dispatchEvent(new KeyboardEvent('keydown',{key:' ',ctrlKey:true,bubbles:true}));view.setState(input)`);
    assert.equal(await cdp.evaluate(`oldRoot.querySelector('.plaina-canvas-viewport').hasPointerCapture(capturedId)`),false);
    await pointer('mouseReleased',p.x+25,p.y-10);
    assert.deepEqual(await groupPositions(),[['a','20px','30px'],['b','120px','80px'],['c','300px','90px']]);
    if(cancellation==='setState') await assertGroup(['a'],'a');
    else if(cancellation!=='destroy') await assertGroup(['a','b']);
    assert.deepEqual(await cdp.evaluate('[changes,runs,input]'),[[],[],groupGraph]);
    if(cancellation!=='destroy') {
      await click('article[data-node="a"] h3'); await key('ArrowRight');
      assert.equal(await cdp.evaluate('changes.length'),1,'A corrected gesture remains available');
    }
  });
}

test('group toggle guards refuse consumed, composing and held keys without touching a provisional gesture', async () => {
  await load({state:groupGraph}); await selectGroup();
  await cdp.evaluate(`window.selectedElement=document.activeElement`);
  const before=await canvasAppearance();
  for(const modifiers of [6,10,12,3,5]) { await key(' ','Space',{modifiers}); assert.deepEqual(await canvasAppearance(),before); }
  await cdp.evaluate(`selectedElement.addEventListener('keydown',e=>e.preventDefault(),{once:true})`);
  await key(' ','Space',{modifiers:2}); assert.deepEqual(await canvasAppearance(),before);
  // Explicitly injected IME/AltGraph per-event and lifecycle signals, real intervening keys.
  for(const flags of ['isComposing:true','keyCode:229','modifierAltGraph:true']) {
    await cdp.evaluate(`selectedElement.dispatchEvent(new KeyboardEvent('keydown',{key:' ',ctrlKey:true,bubbles:true,cancelable:true,${flags}}))`);
    assert.deepEqual(await canvasAppearance(),before);
  }
  await cdp.evaluate(`selectedElement.dispatchEvent(new CompositionEvent('compositionstart',{bubbles:true}))`);
  await key(' ','Space',{modifiers:2}); assert.deepEqual(await canvasAppearance(),before);
  await cdp.evaluate(`selectedElement.dispatchEvent(new CompositionEvent('compositionend',{bubbles:true}))`);
  for(const autoRepeat of [false,true,false]) await cdp.call('Input.dispatchKeyEvent',{type:'keyDown',key:' ',code:'Space',windowsVirtualKeyCode:32,modifiers:2,autoRepeat});
  await assertGroup(['b'],'a');
  await cdp.call('Input.dispatchKeyEvent',{type:'keyUp',key:' ',code:'Space',windowsVirtualKeyCode:32,modifiers:2});
  await key(' ','Space',{modifiers:2}); await assertGroup(['a','b'],'a');
  const p=await point('article[data-node="a"] h3');
  await pointer('mousePressed',p.x,p.y);await pointer('mouseMoved',p.x+25,p.y-10);
  const provisional=await canvasAppearance();
  await key(' ','Space',{modifiers:2});assert.deepEqual(await canvasAppearance(),provisional);
  await cdp.evaluate(`selectedElement.dispatchEvent(new CompositionEvent('compositionstart',{bubbles:true}))`);
  await key('Escape');await key('Delete');await key('ArrowRight');await key(' ','Space',{modifiers:4});
  assert.deepEqual(await canvasAppearance(),provisional);
  await cdp.evaluate(`selectedElement.dispatchEvent(new CompositionEvent('compositionend',{bubbles:true}));window.consumeGroup=e=>e.preventDefault();document.addEventListener('keydown',consumeGroup,true)`);
  await key('Escape');await key('Delete');await key('ArrowRight');
  assert.deepEqual(await canvasAppearance(),provisional);
  await cdp.evaluate(`document.removeEventListener('keydown',consumeGroup,true)`);
  await key('Escape'); await pointer('mouseReleased',p.x+25,p.y-10);
  assert.deepEqual(await groupPositions(),[['a','20px','30px'],['b','120px','80px'],['c','300px','90px']]);
  assert.deepEqual(await cdp.evaluate('[changes,runs,input]'),[[],[],groupGraph]);
});

for(const edit of ['drag','delete']) {
  test(`failed group ${edit} retries one complete proposal and cancels a later provisional drag in a form`, async () => {
    await loadReporting({state:groupGraph,form:true});await selectGroup();
    const proposal=edit==='drag' ? groupMoved : {nodes:[groupGraph.nodes[2]],edges:[]};
    if(edit==='drag') await drag('article[data-node="a"] h3',25,-10);else await key('Delete');
    assert.deepEqual(await cdp.evaluate('changes'),[proposal]);
    const selector=edit==='drag' ? 'article[data-node="a"] h3' : 'article[data-node="c"] h3';
    const p=await point(selector);
    await pointer('mousePressed',p.x,p.y);await pointer('mouseMoved',p.x+40,p.y+10);
    await cdp.evaluate(`document.querySelector('.plaina-canvas-retry').click()`);
    await pointer('mouseReleased',p.x+40,p.y+10);
    assert.deepEqual(await cdp.evaluate('changes'),[proposal,proposal]);
    await cdp.evaluate('failReport=false');await click('.plaina-canvas-retry');
    assert.deepEqual(await cdp.evaluate('changes'),[proposal,proposal,proposal]);
    assert.deepEqual(await cdp.evaluate('[effects,submissions,runs,input]'),[[],0,[],groupGraph]);
    assert.equal(await cdp.evaluate(`document.querySelector('.plaina-canvas-retry').hidden`),true);
    if(edit==='drag') {await assertGroup(['a','b']);await assertGroupWires();}
  });
}

test('invalid group setState retains gesture and retry while valid replacement keeps only surviving focused singleton', async () => {
  await loadReporting({state:groupGraph});await selectGroup();
  await drag('article[data-node="a"] h3',25,-10);
  const p=await point('article[data-node="a"] h3');await pointer('mousePressed',p.x,p.y);await pointer('mouseMoved',p.x+10,p.y+10);
  assert.equal(await cdp.evaluate(`(()=>{try{view.setState({nodes:[],edges:[{id:'bad'}]});return false}catch(e){return e instanceof TypeError}})()`),true);
  await assertGroup(['a','b'],'a');
  await pointer('mouseMoved',p.x+20,p.y+20);await pointer('mouseReleased',p.x+20,p.y+20);
  const expected={nodes:[{...groupMoved.nodes[0],x:65,y:40},{...groupMoved.nodes[1],x:165,y:90},groupGraph.nodes[2]],edges:groupGraph.edges};
  assert.deepEqual(await cdp.evaluate('changes'),[groupMoved,expected]);
  await cdp.evaluate('view.setState(input)');await assertGroup(['a'],'a');
  await assertFitSelectionEnabled(true);
  assert.equal(await cdp.evaluate(`document.querySelector('.plaina-canvas-retry').hidden`),true);
  await click('.plaina-canvas-run');assert.deepEqual(await cdp.evaluate('runs'),[['a']]);
});

for(const action of ['replace','destroy']) {
  test(`synchronous host ${action} followed by throw wins over the complete group proposal`, async () => {
    await loadReporting({state:groupGraph,action:action==='replace' ? 'view.setState(input)' : `window.oldRoot=document.querySelector('.plaina-canvas');view.destroy();document.querySelector('#one').append(oldRoot)`});
    await selectGroup();await drag('article[data-node="a"] h3',25,-10);
    assert.deepEqual(await cdp.evaluate('changes'),[groupMoved]);
    assert.equal(await cdp.evaluate(`document.querySelector('.plaina-canvas-retry').hidden`),true);
    if(action==='replace') {await assertGroup(['a'],'a');assert.deepEqual(await groupPositions(),[['a','20px','30px'],['b','120px','80px'],['c','300px','90px']]);}
    else await click('.plaina-canvas-run');
    assert.deepEqual(await cdp.evaluate('[runs,input]'),[[],groupGraph]);
  });
}

test('two mounts retain independent node sets and group edits', async () => {
  await load({state:groupGraph});await selectGroup();
  await cdp.evaluate(`const second=document.createElement('div');second.id='two';second.style.cssText='position:absolute;left:40px;top:400px;width:900px;height:350px';document.body.append(second);window.secondChanges=[];window.secondRuns=[];window.secondView=mountCanvas({container:second,state:input,onChange:s=>secondChanges.push(s),onRun:ids=>secondRuns.push(ids)})`);
  await shiftClickCard('c','#two');await shiftClickCard('b','#two');
  await assertGroup(['a','b'],null);await assertGroup(['b','c'],'b','#two');
  await cdp.evaluate(`document.querySelector('#one article[data-node="a"]').focus()`);await key('ArrowRight');
  assert.deepEqual(await cdp.evaluate('changes'),[{nodes:[{...groupGraph.nodes[0],x:21},{...groupGraph.nodes[1],x:121},groupGraph.nodes[2]],edges:groupGraph.edges}]);
  assert.deepEqual(await cdp.evaluate('secondChanges'),[]);
  await click('#two .plaina-canvas-run');assert.deepEqual(await cdp.evaluate('[runs,secondRuns]'),[[],[['b','c']]]);
});

for(const zoomed of [false,true]) {
  test(`group dragging respects pan and actual native scroll${zoomed ? ' at 110% zoom' : ''}`, async () => {
    await load({state:groupGraph});
    if(zoomed) await click('.plaina-canvas-zoom-in');
    const background={x:820,y:520};
    await pointer('mousePressed',background.x,background.y);await pointer('mouseMoved',background.x+50,background.y+20);await pointer('mouseReleased',background.x+50,background.y+20);
    await selectGroup();
    await cdp.evaluate(`const spacer=document.createElement('div');spacer.style.cssText='position:absolute;left:2000px;top:2000px;width:20px;height:20px';document.querySelector('.plaina-canvas-viewport').append(spacer);document.querySelector('.plaina-canvas-viewport').scrollTo(30,15)`);
    assert.deepEqual(await cdp.evaluate(`(()=>{const v=document.querySelector('.plaina-canvas-viewport');return [v.scrollLeft,v.scrollTop]})()`),[30,15]);
    const a=await point('article[data-node="a"] h3'),b=await point('article[data-node="b"] h3'),c=await point('article[data-node="c"] h3');
    const zoom=zoomed ? 1.1 : 1;
    await drag('article[data-node="a"] h3',25*zoom,-10*zoom);
    const afterA=await point('article[data-node="a"] h3'),afterB=await point('article[data-node="b"] h3'),afterC=await point('article[data-node="c"] h3');
    for(const [before,after] of [[a,afterA],[b,afterB]]) {assert.ok(Math.abs(after.x-before.x-25*zoom)<0.05);assert.ok(Math.abs(after.y-before.y+10*zoom)<0.05);}
    assert.ok(Math.abs(afterC.x-c.x)<0.05 && Math.abs(afterC.y-c.y)<0.05);
    const observed=await cdp.evaluate('changes');assert.equal(observed.length,1);
    // Allow transform inversion roundoff, then compare every complete record.
    for(const [i,x,y] of [[0,45,20],[1,145,70]]) {assert.ok(Math.abs(observed[0].nodes[i].x-x)<1e-10);assert.ok(Math.abs(observed[0].nodes[i].y-y)<1e-10);observed[0].nodes[i].x=x;observed[0].nodes[i].y=y;}
    assert.deepEqual(observed,[groupMoved]);await assertGroup(['a','b'],'a');await assertGroupWires();
    assert.deepEqual(await cdp.evaluate('[runs,input]'),[[],groupGraph]);
  });
}

test('injected overflow movement preserves every group preimage and a corrected pointer gesture succeeds', async () => {
  const huge={nodes:[groupGraph.nodes[0],{...groupGraph.nodes[1],x:1e308},groupGraph.nodes[2]],edges:groupGraph.edges};
  await load({state:huge});
  await shiftClickCard('a'); // Explicit set prevents focus navigation from changing membership.
  await cdp.evaluate(`document.querySelector('article[data-node="b"]').focus({preventScroll:true})`);await key(' ','Space',{modifiers:2});
  await cdp.evaluate(`document.querySelector('article[data-node="a"]').focus({preventScroll:true});document.querySelector('.plaina-canvas-viewport').addEventListener('pointerdown',e=>window.capturedId=e.pointerId,{once:true})`);
  await assertGroup(['a','b'],'a');
  const preimage=await groupPositions(); // Chromium clamps huge CSS values, independently of the JSON graph.
  const p=await point('article[data-node="a"] h3');await pointer('mousePressed',p.x,p.y);await pointer('mouseMoved',p.x+25,p.y-10);
  // Extreme numeric coordinates cannot be produced by a physical screen. Only
  // this pointermove is injected; capture and corrected input use real CDP mouse.
  await cdp.evaluate(`document.querySelector('.plaina-canvas-viewport').dispatchEvent(new PointerEvent('pointermove',{pointerId:capturedId,clientX:1e308,clientY:100,bubbles:true}))`);
  assert.deepEqual(await groupPositions(),preimage);
  await pointer('mouseMoved',p.x+25,p.y-10);await pointer('mouseReleased',p.x+25,p.y-10);
  assert.deepEqual(await cdp.evaluate('changes'),[{nodes:[groupMoved.nodes[0],{...groupMoved.nodes[1],x:1e308},groupGraph.nodes[2]],edges:groupGraph.edges}]);
  assert.deepEqual(await cdp.evaluate('[runs,input]'),[[],huge]);
});

test('group deletion preserves untouched node and edge records in source order', async () => {
  const state={nodes:[...groupGraph.nodes.slice(0,2),{id:'c',label:'C',x:300,y:90,ports:[{id:'in',label:'In',direction:'in'},{id:'out',label:'Out',direction:'out'}],data:false}],edges:[
    groupGraph.edges[0],
    {id:'survivor',source:{node:'c',port:'out'},target:{node:'c',port:'in'},data:{falseValue:false,nullValue:null,number:42}},
    groupGraph.edges[1],groupGraph.edges[2],
  ]};
  await load({state});await selectGroup();await key('Delete');
  assert.deepEqual(await cdp.evaluate('changes'),[{
    nodes:[{id:'c',label:'C',x:300,y:90,ports:[{id:'in',label:'In',direction:'in'},{id:'out',label:'Out',direction:'out'}],data:false}],
    edges:[{id:'survivor',source:{node:'c',port:'out'},target:{node:'c',port:'in'},data:{falseValue:false,nullValue:null,number:42}}],
  }]);
  assert.deepEqual(await cdp.evaluate('[input,runs]'),[state,[]]);
});

test('group arrow repeats report once per eligible keydown without collapsing membership', async () => {
  await load({state:groupGraph});await selectGroup();
  for(const autoRepeat of [false,true,true]) await cdp.call('Input.dispatchKeyEvent',{type:'keyDown',key:'ArrowRight',code:'ArrowRight',windowsVirtualKeyCode:39,autoRepeat});
  await cdp.call('Input.dispatchKeyEvent',{type:'keyUp',key:'ArrowRight',code:'ArrowRight',windowsVirtualKeyCode:39});
  assert.deepEqual(await cdp.evaluate('changes'),[
    {nodes:[{...groupGraph.nodes[0],x:21},{...groupGraph.nodes[1],x:121},groupGraph.nodes[2]],edges:groupGraph.edges},
    {nodes:[{...groupGraph.nodes[0],x:22},{...groupGraph.nodes[1],x:122},groupGraph.nodes[2]],edges:groupGraph.edges},
    {nodes:[{...groupGraph.nodes[0],x:23},{...groupGraph.nodes[1],x:123},groupGraph.nodes[2]],edges:groupGraph.edges},
  ]);
  await assertGroup(['a','b'],'a');assert.deepEqual(await cdp.evaluate('[input,runs]'),[groupGraph,[]]);
});

test('explicit edge activation and background clearing remain exclusive with a selected group', async () => {
  await load({state:groupGraph});await selectGroup();
  await cdp.evaluate(`document.querySelector('[data-edge="internal"]').focus()`);
  await assertGroup(['a','b']);
  await key('Enter');await assertGroup([]);
  assert.equal(await cdp.evaluate(`document.querySelector('[data-edge="internal"]').classList.contains('is-selected')`),true);
  await assertFitSelectionEnabled(false);
  await key('Delete');
  assert.deepEqual(await cdp.evaluate('changes'),[{nodes:groupGraph.nodes,edges:[groupGraph.edges[1],groupGraph.edges[2]]}]);
  assert.deepEqual(await cdp.evaluate('runs'),[]);
  await click('.plaina-canvas-run');assert.deepEqual(await cdp.evaluate('runs'),[['a','b','c']]);
  await selectGroup();
  await pointer('mousePressed',820,520);await pointer('mouseReleased',820,520);
  await assertGroup([]);
  assert.equal(await cdp.evaluate(`document.querySelector('.plaina-canvas-delete').disabled`),true);
  assert.equal(await cdp.evaluate('changes.length'),1);
});

const oversizedGraph = {
  nodes: [
    {...graph.nodes[0],x:0,y:0},
    {...graph.nodes[1],x:320,y:0},
    {id:'far',label:'Distant note',x:10000,y:0,ports:[]},
  ],
  edges:savedGraph.edges,
};

const selectionPath = '/selection.html?state=' + encodeURIComponent(JSON.stringify(oversizedGraph));
const selectionPage = `<!doctype html><meta charset="utf-8"><link rel="icon" href="data:,">
  <link rel="stylesheet" href="/canvas.css">
  <form><main id="one" style="width:900px;height:600px"></main></form>
  <output></output>
  <script type="module">
    import {mountCanvas} from '/canvas.js';
    const state = JSON.parse(new URLSearchParams(location.search).get('state'));
    const changes = [], runs = [];
    function report() {
      document.querySelector('output').value = JSON.stringify({changes,runs,state});
    }
    mountCanvas({container:document.querySelector('#one'),state,
      onChange(value) { changes.push(structuredClone(value)); report(); },
      onRun(ids) { runs.push([...ids]); report(); }
    });
    report();
    const viewport = document.querySelector('.plaina-canvas-viewport');
    let pointerId;
    viewport.addEventListener('pointerdown',event => { pointerId = event.pointerId; });
    document.addEventListener('keydown',() => {
      document.querySelector('output').dataset.captured = viewport.hasPointerCapture(pointerId);
    });
    document.querySelector('.plaina-canvas-fit-selection').addEventListener('click',() => {
      document.querySelector('output').dataset.captured = viewport.hasPointerCapture(pointerId);
    });
  </script>`;

async function canvasElement(selector) {
  const {root} = await cdp.call('DOM.getDocument');
  const {nodeId} = await cdp.call('DOM.querySelector',{nodeId:root.nodeId,selector});
  assert.ok(nodeId,selector);
  return nodeId;
}

async function canvasText(selector) {
  const {node} = await cdp.call('DOM.describeNode',{nodeId:await canvasElement(selector),depth:1});
  return node.children.map(child=>child.nodeValue).join('');
}

async function loadOversizedGraph() {
  await cdp.call('Page.enable');
  await cdp.call('Page.setLifecycleEventsEnabled',{enabled:true});
  const loaded = new Set();
  function observeLoad(event) {
    const {method,params} = JSON.parse(event.data);
    if (method === 'Page.lifecycleEvent' && params.name === 'load') loaded.add(params.loaderId);
  }
  cdp.socket.addEventListener('message',observeLoad);
  try {
    const {loaderId,errorText} = await cdp.call('Page.navigate',{url:origin+selectionPath});
    assert.ok(loaderId,errorText);
    await waitFor(() => loaded.has(loaderId));
  } finally {
    cdp.socket.removeEventListener('message',observeLoad);
    await cdp.call('Page.setLifecycleEventsEnabled',{enabled:false});
    await cdp.call('Page.disable');
  }
  assert.deepEqual(JSON.parse(await canvasText('output')),{changes:[],runs:[],state:oversizedGraph});
}

async function assertFitSelectionEnabled(enabled) {
  const selector = 'button.plaina-canvas-fit-selection[type="button"]';
  assert.equal(await canvasText(selector + (enabled ? ':enabled' : ':disabled')),'Fit selection');
}

async function renderedRect(selector) {
  const {model} = await cdp.call('DOM.getBoxModel',{nodeId:await canvasElement(selector)});
  const [left,top,right,,,bottom] = model.border;
  return {left,top,right,bottom,width:right-left,height:bottom-top};
}

async function assertSelectionFitted(ids,original) {
  const status = await canvasText('.plaina-canvas-status');
  assert.equal(status,'Selection fitted.');
  await assertGroup(ids);
  await assertVisibleGraph(oversizedGraph);
  await assertWireEndpoints();
  const viewport = await renderedRect('.plaina-canvas-viewport');
  const selected = [], visible = [];
  const cards = [];
  for (const node of oversizedGraph.nodes) {
    const selector = 'article[data-node="'+node.id+'"]';
    const card = await renderedRect(selector);
    if (card.left < viewport.right && card.right > viewport.left && card.top < viewport.bottom && card.bottom > viewport.top) {
      visible.push(node.id);
    }
    const {attributes} = await cdp.call('DOM.getAttributes',{nodeId:await canvasElement(selector)});
    if (attributes[attributes.indexOf('aria-pressed')+1] === 'true') {
      selected.push(attributes[attributes.indexOf('data-node')+1]);
      cards.push(card);
    }
  }
  assert.deepEqual(selected,ids);
  const left = Math.min(...cards.map(card=>card.left)), right = Math.max(...cards.map(card=>card.right));
  const top = Math.min(...cards.map(card=>card.top)), bottom = Math.max(...cards.map(card=>card.bottom));
  assert.ok(left >= viewport.left+23.999 && right <= viewport.right-23.999);
  assert.ok(top >= viewport.top+23.999 && bottom <= viewport.bottom-23.999);
  assert.ok(Math.abs(left+right-viewport.left-viewport.right) < 0.01);
  assert.ok(Math.abs(top+bottom-viewport.top-viewport.bottom) < 0.01);
  const current = await camera();
  assert.deepEqual(current.scroll,[0,0]);
  const zoom = Math.min(2.5,(viewport.width-48)/(original.at(-1).right-original[0].left),
    (viewport.height-48)/Math.max(...original.map(card=>card.height)));
  assert.ok(zoom >= 0.35 && Math.abs(current.zoom-zoom) < 0.000001);
  for (const [index,card] of cards.entries()) {
    assert.ok(Math.abs(card.width-original[index].width*zoom) < 0.001);
    assert.ok(Math.abs(card.height-original[index].height*zoom) < 0.001);
  }
  const log = JSON.parse(await canvasText('output'));
  assert.deepEqual(log,{changes:[],runs:[],state:oversizedGraph});
  return {status,visible,selected,edits:log.changes.length,runs:log.runs.length};
}

test('Fit selection frames connected cards', async () => {
  await loadOversizedGraph();
  await assertFitSelectionEnabled(false);
  await shiftClickCard('sink'); await shiftClickCard('source');
  await assertGroup(['source','sink'],'source'); await assertFitSelectionEnabled(true);
  const original = [await renderedRect('article[data-node="source"]'),await renderedRect('article[data-node="sink"]')];
  await tabToCard('far',6);
  const before = await camera();
  assert.ok(before.scroll[0] > 0);
  await click('.plaina-canvas-fit');
  assert.match(await canvasText('.plaina-canvas-status'),/Graph is too large.*35%/);
  assert.deepEqual(await camera(),before);
  await assertGroup(['source','sink']);
  await key('Tab'); await canvasElement('.plaina-canvas-fit-selection:focus'); await key('Enter');
  const {status,visible,edits,runs} = await assertSelectionFitted(['source','sink'],original);
  assert.deepEqual(visible,['source','sink']);
  assert.deepEqual([edits,runs],[0,0]);
  console.log('%s visible=%s edits=%d runs=%d',status,visible.join(','),edits,runs);
  await click('.plaina-canvas-run');
  assert.deepEqual(JSON.parse(await canvasText('output')),{changes:[],runs:[['source','sink']],state:oversizedGraph});
});

test('Fit selection recovers after refusal', async () => {
  await loadOversizedGraph();
  const original = [await renderedRect('article[data-node="source"]')];
  await click('.plaina-canvas-zoom-in');
  await tabToCard('source'); await key(' ','Space',{modifiers:2});
  await assertFitSelectionEnabled(false);
  await key(' ','Space',{modifiers:2});
  await tabToCard('far',6); await key(' ','Space',{modifiers:2});
  await assertGroup(['source','far'],'far');
  const before = await camera();
  assert.ok(before.scroll[0] > 0 && before.zoom > 1);
  await click('.plaina-canvas-fit-selection');
  assert.match(await canvasText('.plaina-canvas-status'),/Selection.*35%.*fewer.*Fit selection again/);
  const afterRefusal = await camera();
  const cameraRestored = isDeepStrictEqual(afterRefusal,before);
  assert.deepEqual(afterRefusal,before);
  await assertGroup(['source','far']); await assertVisibleGraph(oversizedGraph);
  await tabToCard('far',6); await key(' ','Space',{modifiers:2});
  await assertGroup(['source'],'far');
  await click('.plaina-canvas-fit-selection');
  const {selected,edits,runs} = await assertSelectionFitted(['source'],original);
  assert.equal((await camera()).zoom,2.5);
  assert.deepEqual([selected,edits,runs],[['source'],0,0]);
  console.log('cameraRestored=%s selected=%s edits=%d runs=%d',cameraRestored,selected.join(','),edits,runs);
});

test('Fit selection cancels a group drag before framing and ignores stale release', async () => {
  await loadOversizedGraph();
  await shiftClickCard('sink'); await shiftClickCard('source');
  const original = [await renderedRect('article[data-node="source"]'),await renderedRect('article[data-node="sink"]')];
  const start = await point('article[data-node="source"] h3');
  await pointer('mousePressed',start.x,start.y); await pointer('mouseMoved',start.x+25,start.y+10);
  assert.deepEqual(await groupPositions(),[['source','25px','10px'],['sink','345px','10px'],['far','10000px','0px']]);
  await tabToFit(); await key('Tab');
  await canvasElement('output[data-captured="true"]');
  await key('Enter');
  await canvasElement('output[data-captured="false"]');
  await assertSelectionFitted(['source','sink'],original);
  await pointer('mouseReleased',start.x+25,start.y+10);
  await assertSelectionFitted(['source','sink'],original);
});
