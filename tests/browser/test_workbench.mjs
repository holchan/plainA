import assert from 'node:assert/strict';
import { after, before, beforeEach, test } from 'node:test';
import { createServer } from 'node:http';
import { spawn } from 'node:child_process';
import { access, mkdir, mkdtemp, readFile, rm, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { once } from 'node:events';
import { fileURLToPath } from 'node:url';

const assets = process.env.PLAINA_WORKSPACE_ASSETS || fileURLToPath(new URL('../../src/plaina/web/', import.meta.url));
// Explicit fixtures qualify shell ownership and adapter wiring at named boundaries.
// Default mode requires all five real modules and never substitutes fixtures.
const fixtureMode = process.env.PLAINA_WORKSPACE_CONTRACT_FIXTURES === '1';
const components = ['canvas', 'tabs', 'inspector', 'palette', 'dashboard'];
const fixtureComponents = new Set(fixtureMode ? components
  : (process.env.PLAINA_WORKSPACE_FIXTURE_COMPONENTS || '').split(',').filter(Boolean));
for (const name of fixtureComponents) assert.ok(components.includes(name), `Unknown fixture component: ${name}`);
const canvasFixture = fixtureComponents.has('canvas');
const mode = fixtureComponents.size ? `explicit ${[...fixtureComponents].join(',')} fixtures in real Chromium` : 'real component integration';
const delay = ms => new Promise(resolve => setTimeout(resolve, ms));
let server, browser, profile, cdp, origin, browserExited;
const browserErrors = [];
const portHitsUrl = process.env.PLAINA_PORT_HITS_URL;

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


// Minimal DOM boundaries with the exact published callbacks; these do not claim
// real canvas geometry, inspector validation, palette navigation or dashboard conformance.
const fixtures = `
const clone = value => JSON.parse(JSON.stringify(value));
function mount(options, render) {
  if (!options.container.isConnected) throw Error('Components require a connected container for geometry');
  const doc = options.container.ownerDocument, root = doc.createElement('section');
  const abort = new AbortController();
  let state = clone(options.state), dead = false;
  const button = (text, callback) => {
    const node = doc.createElement('button'); node.type = 'button'; node.textContent = text;
    node.addEventListener('click', callback, {signal: abort.signal}); return node;
  };
  function draw() { root.replaceChildren(); render({root, doc, button, state, publish(next) {state=clone(next); draw(); options.onChange(clone(next));}}); }
  options.container.append(root); draw();
  return {setState(next) {if(!dead) {state=clone(next); draw();}}, destroy() {dead=true; abort.abort(); root.remove();}};
}
export function mountCanvas(options) {
  canvasBoundary.propose = next => options.onChange(clone(next));
  const handle = mount(options, ({root, doc, button, state, publish}) => {
    for(const node of state.nodes) {const item=doc.createElement('p'); item.textContent=node.label; root.append(item);}
    const links=doc.createElement('p'); links.textContent=state.edges.length+' connections'; root.append(links);
    root.append(button('Run selection', ()=>options.onRun(state.nodes.map(node=>node.id))));
    root.append(button('Shift first node', ()=> {
      const next=clone(state); next.nodes[0].x+=40;
      delete next.nodes[0].inputs; delete next.nodes[0].definitionId; publish(next);
    }));
  });
  return {...handle, setState(next) {
    handle.setState(next);
    if (canvasBoundary.failNext || canvasBoundary.failuresRemaining > 0) {
      canvasBoundary.failNext=false; canvasBoundary.failuresRemaining--;
      throw Error('Injected canvas application failure');
    }
  }};
}
export const canvasBoundary = {};
export function mountTabs(options) {
  let closed=[];
  return mount(options, ({root, button, state, publish}) => {
    for(const tab of state.tabs) {
      root.append(button(tab.title,()=>publish({...state,activeId:tab.id})));
      const close=button('Close '+tab.title,()=> {
        closed.push({tab:clone(tab),index:state.tabs.indexOf(tab)}); const tabs=state.tabs.filter(item=>item.id!==tab.id);
        publish({...state,tabs,activeId:state.activeId===tab.id?(tabs[0]?.id||null):state.activeId});
      }); close.setAttribute('aria-label','Close '+tab.title); root.append(close);
    }
    root.append(button('Reopen closed tab',()=> {
      const entry=closed.pop(); if(!entry)return;
      const tabs=[...state.tabs]; tabs.splice(Math.min(entry.index,tabs.length),0,entry.tab);
      publish({...state,tabs,activeId:entry.tab.id});
    }));
  });
}
export function mountPalette(options) {
  return mount(options, ({root, doc, button, state}) => {
    const search=doc.createElement('input'); search.type='search'; search.setAttribute('aria-label','Find a node');
    const list=doc.createElement('div');
    const draw=()=> {list.replaceChildren(); for(const def of state.definitions.filter(d=>d.title.toLowerCase().includes(search.value.toLowerCase())))list.append(button(def.title,()=>options.onSelect(clone(def))));};
    search.addEventListener('keydown',event=>{if(event.key==='Enter') {event.preventDefault(); const def=state.definitions.find(d=>d.title.toLowerCase().includes(search.value.toLowerCase())); if(def)options.onSelect(clone(def));}});
    search.addEventListener('input',draw); root.append(search,list); draw();
  });
}
export function mountInspector(options) {
  return mount(options, ({root, doc, button, state}) => {
    if(!state.node) {root.textContent='No selected node'; return;}
    const label=doc.createElement('textarea'); label.name='label'; label.value=state.node.label;
    const inputs=doc.createElement('textarea'); inputs.name='inputs'; inputs.value=JSON.stringify(state.node.inputs);
    const labelField=doc.createElement('label'); labelField.textContent='Label'; labelField.append(label);
    const inputsField=doc.createElement('label'); inputsField.textContent='Inputs (JSON object)'; inputsField.append(inputs);
    root.append(labelField,inputsField,button('Apply changes',()=>options.onChange({...state.node,label:label.value,inputs:JSON.parse(inputs.value)})));
  });
}
export function mountDashboard(options) {
  return mount(options, ({root, doc, state}) => {
    for(const item of state.executions) {const row=doc.createElement('p'); row.textContent=item.id+' '+item.status; root.append(row);}
  });
}
`;

before(async () => {
  const files = new Map();
  for (const name of ['index.html', 'workbench.js', 'workbench.css']) files.set('/'+name, await readFile(join(assets, name)));
  for (const component of components) {
    if (fixtureComponents.has(component)) {
      files.set('/'+component+'.js', fixtures); files.set('/'+component+'.css', '');
    } else {
      // Missing prerequisites fail; a fixture-only pass cannot qualify integration.
      for (const ext of ['js','css']) files.set('/'+component+'.'+ext, await readFile(join(assets, component+'.'+ext)));
    }
  }
  server = createServer((request, response) => {
    const path = request.url === '/' ? '/index.html' : request.url;
    if (path === '/blank') { response.writeHead(200, {'Content-Type':'text/html'}).end('<!doctype html><div id="host"><p id="existing">Existing host content</p></div>'); return; }
    if (!files.has(path)) { response.writeHead(404).end(); return; }
    response.writeHead(200, {'Content-Type':path.endsWith('.js')?'text/javascript':path.endsWith('.css')?'text/css':'text/html'}).end(files.get(path));
  });
  server.listen(0,'127.0.0.1'); await once(server,'listening');
  origin = `http://127.0.0.1:${server.address().port}`;
  const scratch = process.env.PLAINA_TEST_TMPDIR || tmpdir();
  await mkdir(scratch, {recursive:true}); profile = await mkdtemp(join(scratch,'plaina-workspace-browser-'));
  browser = spawn(await executable(), ['--headless=new','--no-first-run','--no-default-browser-check','--disable-background-networking','--remote-debugging-address=127.0.0.1','--remote-debugging-port=0',`--user-data-dir=${profile}`,'about:blank'], {windowsHide:true,stdio:'ignore'});
  browserExited = new Promise((resolve,reject) => {browser.once('exit',resolve); browser.once('error',reject);});
  browserExited.catch(()=>{});
  const port = await until(async () => {
    try {const value=(await readFile(join(profile,'DevToolsActivePort'),'utf8')).split('\n')[0]; return /^\d+$/.test(value)&&value;}
    catch(error) {if(!['ENOENT','EBUSY'].includes(error.code))throw error; return false;}
  },'Browser did not publish debugging port');
  const pages=await(await fetch(`http://127.0.0.1:${port}/json/list`)).json();
  const socket=new WebSocket(pages.find(page=>page.type==='page').webSocketDebuggerUrl);
  await once(socket,'open'); cdp=new CDP(socket);
  await cdp.call('Page.enable'); await cdp.call('Runtime.enable');
  await cdp.call('Emulation.setDeviceMetricsOverride',{width:1500,height:1400,deviceScaleFactor:1,mobile:false});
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
  assert.deepEqual(browserErrors,[],'No uncaught browser exceptions');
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


async function navigate(path) {
  await cdp.call('Page.navigate',{url:origin+path});
  await until(()=>cdp.evaluate(`location.href === ${JSON.stringify(origin+path)} && document.readyState === 'complete'`),'Page failed to load');
}
beforeEach(async () => {
  if (portHitsUrl) return;
  await navigate('/blank');
  await cdp.evaluate(`(async()=>{ localStorage.clear();
    window.fetchCalls=[]; window.fetch=(...args)=>{fetchCalls.push(args[0]); throw Error('Unexpected fetch');};
    window.importBefore=document.body.innerHTML; window.api=await import('/workbench.js');
    window.importAfter=document.body.innerHTML;
    window.original=api.createExampleState(); window.calls={load:[],save:[],run:[],reconcile:[]}; window.receipts={};
    window.adapter={
      load:()=>{calls.load.push(true);return new Promise((resolve,reject)=>receipts.load={resolve,reject});},
      save:state=>{calls.save.push(state);return new Promise((resolve,reject)=>receipts.save={resolve,reject});},
      run:request=>{calls.run.push(request);return new Promise((resolve,reject)=>receipts.run={resolve,reject});},
      reconcile:request=>{calls.reconcile.push(request);return new Promise((resolve,reject)=>receipts.reconcile={resolve,reject});}
    };
    window.view=api.mountWorkspace({container:document.querySelector('#host'),state:original,adapter}); })()`);
});

async function click(selector) {
  const point=await cdp.evaluate(`(()=>{const node=document.querySelector(${JSON.stringify(selector)}); if(!node)throw Error('Missing '+${JSON.stringify(selector)}); node.scrollIntoView({block:'center'}); const box=node.getBoundingClientRect(); return {x:box.x+box.width/2,y:box.y+box.height/2};})()`);
  await cdp.call('Input.dispatchMouseEvent',{type:'mousePressed',...point,button:'left',clickCount:1});
  await cdp.call('Input.dispatchMouseEvent',{type:'mouseReleased',...point,button:'left',clickCount:1});
}
async function button(text, scope='.wb-workspace') {
  const selector=await cdp.evaluate(`(()=>{const nodes=[...document.querySelectorAll(${JSON.stringify(scope+' button')})]; const node=nodes.find(n=>n.textContent.trim()===${JSON.stringify(text)}); if(!node)throw Error('Missing button '+${JSON.stringify(text)}); node.setAttribute('data-test-target','yes'); return '[data-test-target="yes"]';})()`);
  await click(selector); await cdp.evaluate(`document.querySelector('[data-test-target="yes"]')?.removeAttribute('data-test-target')`);
}
async function key(key, modifiers=0) {
  const codes={Enter:13,Tab:9,ArrowRight:39,ArrowDown:40,Delete:46,Home:36,End:35,a:65};
  await cdp.call('Input.dispatchKeyEvent',{type:'keyDown',key,code:key.length===1?'Key'+key.toUpperCase():key,windowsVirtualKeyCode:codes[key],modifiers,...(key==='Enter'?{text:'\r'}:{})});
  await cdp.call('Input.dispatchKeyEvent',{type:'keyUp',key,modifiers});
}
async function replace(selector,text) {
  await click(selector); await key('a',process.platform==='darwin'?4:2); await cdp.call('Input.insertText',{text});
}
async function eventTypes(expression) {
  const {result}=await cdp.call('Runtime.evaluate',{expression});
  try {
    const {listeners}=await cdp.call('DOMDebugger.getEventListeners',{objectId:result.objectId});
    return listeners.map(listener=>listener.type);
  } finally {await cdp.call('Runtime.releaseObject',{objectId:result.objectId});}
}
async function settle(name, result) {await cdp.evaluate(`receipts[${JSON.stringify(name)}].resolve(${JSON.stringify(result)})`);}
const status = () => cdp.evaluate(`document.querySelector('.wb-status').textContent`);
const titleField = '.wb-toolbar label input[type="text"]';
const noCalls = {load:[],save:[],run:[],reconcile:[]};

function measurePortLayout() {
  const rows = ['out', 'in'].map(direction => {
    const port = document.querySelector('.plaina-canvas-port.' + direction);
    const card = port.closest('article');
    const bounds = port.getBoundingClientRect();
    const scale = bounds.width / port.offsetWidth;
    const range = document.createRange();
    range.selectNodeContents(port);
    const lines = [...range.getClientRects()];
    const side = direction === 'out' ? 'right' : 'left';
    const outward = direction === 'out' ? 1 : -1;
    const dot = getComputedStyle(port, '::before');
    const overhang = -parseFloat(dot[side]) * scale;
    const anchor = {x:bounds[side], y:bounds.top + bounds.height / 2};
    const hit = {x:anchor.x + outward * overhang / 2, y:anchor.y};
    return {
      node:card.dataset.node, label:port.textContent, width:card.offsetWidth, scale,
      bounds:bounds.toJSON(), card:card.getBoundingClientRect().toJSON(), anchor, hit, lines:lines.length,
      contained:lines.every(line => line.left >= bounds.left && line.right <= bounds.right
        && line.top >= bounds.top && line.bottom <= bounds.bottom),
      dotVisible:dot.content !== 'none' && dot.visibility === 'visible' && dot.opacity !== '0'
        && parseFloat(dot.borderWidth) > 0 && overhang > 0,
      dotHit:document.elementFromPoint(hit.x, hit.y) === port,
    };
  });
  const [output, input] = rows;
  const center = (output.card.right + input.card.left) / 2;
  const gapHits = rows.map(row => document.elementFromPoint(center, row.anchor.y)?.className);
  const crossHits = rows.some((row, index) => {
    const other = rows[1 - index].card;
    const nearSide = index === 0 ? other.left + 1 : other.right - 1;
    return document.elementsFromPoint(nearSide, row.anchor.y).some(element =>
      element.matches('.plaina-canvas-port') && element.dataset.node === row.node);
  });
  const endpoints = [...document.querySelectorAll('.plaina-canvas-edge')].map(path =>
    [0, path.getTotalLength()].map(length => {
      const point = path.getPointAtLength(length).matrixTransform(path.getScreenCTM());
      return {x:point.x, y:point.y};
    }));
  return {rows, gapHits, crossHits, endpoints};
}

let pageWorld = null;
async function inPage(pageFunction, ...values) {
  if (pageWorld === null) {
    const {frameTree} = await cdp.call('Page.getFrameTree');
    const response = await cdp.call('Page.createIsolatedWorld', {frameId:frameTree.frame.id});
    pageWorld = response.executionContextId;
  }
  const response = await cdp.call('Runtime.callFunctionOn', {
    executionContextId:pageWorld, functionDeclaration:pageFunction.toString(),
    arguments:values.map(value => ({value})), awaitPromise:true, returnByValue:true,
  });
  if (response.exceptionDetails) {
    throw new Error(response.exceptionDetails.exception?.description || response.exceptionDetails.text);
  }
  return response.result.value;
}

function resetPageWorld() {
  pageWorld = null;
}

function notesGraphReady() {
  return document.readyState === 'complete'
    && document.querySelector('.plaina-canvas-port.out')?.textContent === 'Text';
}

async function preparePortLabels(labels) {
  const rows = [...document.querySelectorAll('.plaina-canvas-port')].map(port => ({
    height:port.offsetHeight, minimum:Math.round(parseFloat(getComputedStyle(port).minHeight)),
  }));
  const state = JSON.parse(localStorage.getItem('plaina.workspace.v1'));
  const graph = state.pages[0].graph;
  graph.edges = [];
  graph.nodes[1].y = 70;
  graph.nodes.forEach((node, index) => {
    node.ports[0].label = state.definitions[index].ports[0].label = labels[index];
  });
  localStorage.setItem('plaina.workspace.v1', JSON.stringify(state));
  return rows;
}

function settledPortLayout() {
  return new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(() => resolve(true))));
}

function storedGraph() {
  return JSON.parse(localStorage.getItem('plaina.workspace.v1')).pages[0].graph;
}


function focusPort(direction) {
  document.querySelector('.plaina-canvas-port.' + direction).focus();
}

if (portHitsUrl) test('long port labels keep the gap clear', async context => {
  assert.equal(fixtureComponents.size, 0, 'Port hits require real components');
  const commands = [];
  cdp.socket.addEventListener('message', event => {
    const message = JSON.parse(event.data);
    if (message.method === 'Network.requestWillBeSent') {
      const url = new URL(message.params.request.url);
      if (url.pathname === '/api/command') commands.push(url.href);
    }
  });
  await cdp.call('Network.enable');
  await cdp.call('Emulation.setDeviceMetricsOverride',{width:1440,height:900,deviceScaleFactor:1,mobile:false});
  await cdp.call('Page.navigate', {url:portHitsUrl});
  await until(() => inPage(notesGraphReady), 'Packaged notes graph did not open');
  const labels = ['out.' + 'result_'.repeat(13), 'in.' + 'request_'.repeat(12)];
  await button('Save');
  const shortRows = await inPage(preparePortLabels, labels);
  await button('Load');
  assert.equal(await status(), 'Loaded workspace.');
  assert.equal(shortRows.length, 2);
  for (const row of shortRows) assert.equal(row.height, row.minimum);

  async function checkLayout(stage, wired) {
    await inPage(settledPortLayout);
    const {rows, gapHits, crossHits, endpoints} = await inPage(measurePortLayout);
    const [output, input] = rows;
    const gap = input.card.left - output.card.right;
    context.diagnostic(stage + ': gap ' + gap + 'px, hits ' + gapHits + ', lines '
      + rows.map(row => row.lines) + ', endpoints ' + JSON.stringify(endpoints));
    const screenshot = await cdp.call('Page.captureScreenshot');
    await writeFile(join(process.env.PLAINA_TEST_TMPDIR, 'ports-' + stage + '.png'), Buffer.from(screenshot.data, 'base64'));
    assert.ok(gap > 0);
    if (!wired) assert.deepEqual(gapHits, ['plaina-canvas-viewport', 'plaina-canvas-viewport']);
    assert.equal(crossHits, false, 'No port may intercept hits on the opposite card');
    assert.deepEqual(rows.map(row => row.node), ['notes-text', 'notes-display']);
    assert.deepEqual(rows.map(row => row.label), labels);
    const tree = await cdp.call('Accessibility.getFullAXTree');
    const names = tree.nodes.filter(node => node.role.value === 'button').map(node => node.name?.value);
    assert.ok(names.includes('Output ' + labels[0]) && names.includes('Input ' + labels[1]));
    for (const row of rows) {
      assert.equal(row.width, 180);
      assert.ok(row.bounds.left >= row.card.left && row.bounds.right <= row.card.right);
      assert.ok(row.lines > 1 && row.contained, row.node + ' text must wrap within its row');
      assert.ok(row.dotVisible && row.dotHit, row.node + ' dot must be reachable outside the row');
    }
    assert.equal(endpoints.length, wired ? 1 : 0);
    if (wired) endpoints[0].forEach((point, index) => {
      const anchor = rows[index].anchor;
      assert.ok(Math.hypot(point.x - anchor.x, point.y - anchor.y) <= 2, stage + ': wire end ' + index);
    });
    return {output, input, gap};
  }

  const edges = async () => {
    await button('Save');
    const graph = await inPage(storedGraph);
    return graph.edges.map(({source,target}) => ({source,target}));
  };
  const expected = [{source:{node:'notes-text',port:'text'}, target:{node:'notes-display',port:'text'}}];
  assert.deepEqual(await edges(), []);
  const initial = await checkLayout('initial', false);
  assert.equal(initial.gap, 130);
  const placed = await inPage(storedGraph);
  assert.deepEqual(placed.nodes.map(node => [node.x, node.y]), [[60,70], [370,70]]);
  await click('.plaina-canvas-fit');
  const fit = await checkLayout('fit', false);
  assert.notEqual(fit.output.scale, initial.output.scale);
  await click('.plaina-canvas-zoom-out');
  const {output, input} = await checkLayout('zoom', false);
  assert.ok(output.scale < fit.output.scale);
  await cdp.call('Input.dispatchMouseEvent', {type:'mousePressed', ...output.hit, button:'left', clickCount:1});
  await cdp.call('Input.dispatchMouseEvent', {type:'mouseMoved', ...input.hit, button:'left', buttons:1});
  await cdp.call('Input.dispatchMouseEvent', {type:'mouseReleased', ...input.hit, button:'left', clickCount:1});
  assert.deepEqual(await edges(), expected);
  await checkLayout('drag', true);
  await click('.plaina-canvas-edge');
  await click('.plaina-canvas-delete');
  assert.deepEqual(await edges(), []);
  for (const direction of ['out', 'in']) {
    await inPage(focusPort, direction);
    await key('Enter');
  }
  assert.deepEqual(await edges(), expected);
  await checkLayout('keyboard', true);
  await button('Save');
  assert.equal(await status(), 'Saved workspace.');
  const saved = await inPage(storedGraph);
  await button('Load');
  assert.equal(await status(), 'Loaded workspace.');
  assert.deepEqual(saved.edges.map(({source,target}) => ({source,target})), expected);
  assert.deepEqual(saved.nodes.map(node => node.ports[0].label), labels);
  resetPageWorld();
  await cdp.call('Page.reload');
  await until(() => inPage(notesGraphReady), 'The default graph did not reopen');
  await button('Load');
  assert.equal(await status(), 'Loaded workspace.');
  assert.deepEqual((await inPage(storedGraph)).nodes.map(node => node.ports[0].label), labels);
  await checkLayout('loaded', true);
  assert.deepEqual(await edges(), expected);
  assert.deepEqual(commands, []);
});

async function addText() { await replace('.wb-palette input', 'Text'); await key('Enter'); }

async function workspaceStyles() {
  await cdp.evaluate(`Promise.all(${JSON.stringify(['workbench',...components])}.map(name=>new Promise((resolve,reject)=>{
    const link=document.createElement('link'); link.rel='stylesheet'; link.href='/'+name+'.css';
    link.onload=resolve; link.onerror=()=>reject(Error('Missing stylesheet '+name)); document.head.append(link);
  })))`);
}

async function observeRunIdentities() {
  await cdp.evaluate(`window.runIdentities=[]; window.nativeRunUUID=crypto.randomUUID;
    crypto.randomUUID=function(...args) {
      const value=Reflect.apply(nativeRunUUID,this,args); runIdentities.push(value); return value;
    }; window.observedRunUUID=crypto.randomUUID;`);
}

async function keyboardRun(scope='#host') {
  // Save is immediately before Run in the native tab order. No DOM key events.
  await button('Save',scope); await key('Tab');
  assert.equal(await cdp.evaluate(`document.activeElement===document.querySelector(${JSON.stringify(scope)}).querySelector('.wb-toolbar button:nth-child(3)')`),true);
  await key('Enter');
}

// Authored independently of the example state, canvas projections and callback data.
function metadataWorkspace() {
  return {
    version:1, metadata:{owner:'Équipe 日本語 🧭'},
    tabs:{tabs:[{id:'review',title:'Review metadata'}],activeId:'review'},
    pages:[{id:'review',selectedId:'branch',graph:{
      title:'Révision 日本語 🧭', nothing:null, enabled:false, count:0, note:'',
      viewport:{zoom:1.25,pan:{x:12,y:-4}},
      panels:{inspector:{open:false,width:0},notes:['ação',{text:''}]},
      nodes:[
        {id:'source',definitionId:'authored-source',label:'Source',x:30,y:40,
          inputs:{text:'Données 日本語',nothing:null,enabled:false,count:0,note:''},
          metadata:{file:'drafts/révision.txt'},
          ports:[{id:'out',label:'Value',direction:'out',format:'text',optional:false,rank:0,note:'',schema:null}]},
        {id:'sink',definitionId:'authored-sink',label:'Review',x:300,y:80,
          inputs:{settings:{visible:false,limit:0,caption:'',fallback:null}},metadata:{role:'review'},
          ports:[{id:'in',label:'Input',direction:'in',format:'text',metadata:{accepts:['text'],fallback:null}},
            {id:'alternate',label:'Alternate',direction:'in',format:'text',rank:0}]},
        {id:'branch',definitionId:'authored-branch',label:'Branch',x:40,y:240,
          inputs:{text:'Unsent branch'},metadata:{temporary:true},
          ports:[{id:'in',label:'Input',direction:'in',note:''},
            {id:'out',label:'Output',direction:'out',optional:false}]},
      ],
      edges:[
        {id:'kept',source:{node:'source',port:'out',annotation:'origine 日本語',nothing:null,enabled:false,count:0,note:''},
          target:{node:'sink',port:'in',annotation:{owner:'révision',tags:[]},nothing:null,enabled:false,count:0,note:''},
          style:{colour:'#123456',width:0,dashed:false},nothing:null,enabled:false,count:0,note:'',metadata:{route:['a','b']}},
        {id:'incident',source:{node:'branch',port:'out',annotation:{branch:true}},
          target:{node:'sink',port:'alternate',annotation:'second input'},style:{colour:'blue'},metadata:{order:2}},
      ],
    }}],
    definitions:[
      {id:'authored-source',title:'Source',ports:[{id:'out',label:'Value',direction:'out'}]},
      {id:'authored-sink',title:'Review',ports:[{id:'in',label:'Input',direction:'in'},{id:'alternate',label:'Alternate',direction:'in'}]},
      {id:'authored-branch',title:'Branch',ports:[{id:'in',label:'Input',direction:'in'},{id:'out',label:'Output',direction:'out'}]},
    ], executions:[],
  };
}

if (!canvasFixture) test('real canvas: movement, wiring, deletion, storage and Run preserve complete authored metadata', async () => {
  // Geometry needs the same styles as the shipped page, not an unstyled DOM stand-in.
  await workspaceStyles();
  const authored=metadataWorkspace(), expected=metadataWorkspace();
  await cdp.evaluate(`view.destroy(); window.authored=${JSON.stringify(authored)};
    window.local=api.createLocalAdapter(localStorage,'metadata-workspace');
    adapter.save=state=>{calls.save.push(state);return local.save(state)};
    adapter.load=()=>{calls.load.push(true);return local.load()};
    window.view=api.mountWorkspace({container:document.querySelector('#host'),state:authored,adapter});
    window.otherHost=document.createElement('div'); document.body.append(otherHost);
    window.other=api.mountWorkspace({container:otherHost,state:authored,adapter:api.createLocalAdapter(localStorage,'other-workspace')});`);
  const assertAccepted = async message => {
    assert.deepEqual(await cdp.evaluate('view.getState()'),expected,message);
    assert.deepEqual(await cdp.evaluate('other.getState()'),authored,'The second mount is unchanged');
    assert.deepEqual(await cdp.evaluate('authored'),authored,'Caller inputs remain unchanged');
  };
  await assertAccepted('The complete authored graph is accepted');
  await click('#host article[data-node="source"] .plaina-canvas-node-title');
  assert.equal(await cdp.evaluate('document.activeElement.dataset.node'),'source','An existing card has native focus');
  await key('ArrowRight');
  expected.pages[0].graph.nodes[0].x=31;
  await assertAccepted('Keyboard movement changes only source.x');

  const point=await cdp.evaluate(`(()=>{const node=document.querySelector('#host article[data-node="sink"] .plaina-canvas-node-title');
    node.scrollIntoView({block:'center'}); const box=node.getBoundingClientRect(); return {x:box.x+35,y:box.y+15};})()`);
  await cdp.call('Input.dispatchMouseEvent',{type:'mousePressed',...point,button:'left',clickCount:1});
  await cdp.call('Input.dispatchMouseEvent',{type:'mouseMoved',x:point.x+40,y:point.y+30,button:'left',buttons:1});
  await cdp.call('Input.dispatchMouseEvent',{type:'mouseReleased',x:point.x+40,y:point.y+30,button:'left',clickCount:1});
  expected.pages[0].graph.nodes[1].x=340; expected.pages[0].graph.nodes[1].y=110;
  await assertAccepted('Pointer drag changes only the requested sink coordinates');

  await click('#host [aria-label="Source output"]'); await key('Home'); await key('Enter');
  await click('#host [aria-label="Target input"]'); await key('End'); await key('Enter');
  await button('Connect','#host');
  expected.pages[0].graph.edges.push({id:'edge-1',source:{node:'source',port:'out'},target:{node:'branch',port:'in'}});
  await assertAccepted('Connect appends one structural wire and retains both existing records');

  await click('#host article[data-node="branch"] .plaina-canvas-node-title');
  await key('Delete');
  expected.pages[0].graph.nodes.pop(); expected.pages[0].graph.edges.splice(1); expected.pages[0].selectedId=null;
  await assertAccepted('Deletion removes the selected node and its two incident wires only');
  assert.deepEqual(await cdp.evaluate('calls'),noCalls);
  assert.equal(await cdp.evaluate('localStorage.length'),0);

  await button('Save','#host');
  assert.deepEqual(await cdp.evaluate('calls.save'),[expected],'Save receives the independently expected complete graph');
  assert.deepEqual(JSON.parse(await cdp.evaluate(`localStorage.getItem('metadata-workspace')`)),expected,'Read browser storage independently');
  // A later edit is explicitly replaced by Load, not silently restored at mount.
  await click('#host article[data-node="source"] .plaina-canvas-node-title'); await key('ArrowRight');
  const unsaved=structuredClone(expected); unsaved.pages[0].graph.nodes[0].x=32;
  assert.deepEqual(await cdp.evaluate('view.getState()'),unsaved);
  await button('Load','#host');
  await assertAccepted('Explicit Load restores every saved field');
  await click('#host .wb-tabs [aria-label="Close Review metadata"]');
  const closed=structuredClone(expected); closed.tabs={tabs:[],activeId:null};
  assert.deepEqual(await cdp.evaluate('view.getState()'),closed,'Closing retains the entire edited page');
  await button('Reopen closed tab','#host .wb-tabs');
  await assertAccepted('Reopening retains the edited page');
  assert.deepEqual(await cdp.evaluate('[calls.run,calls.reconcile,fetchCalls]'),[[],[],[]],'All editing and storage operations are inert toward execution');

  await button('Run graph','#host'); await button('Run graph','#host');
  const request=await cdp.evaluate('calls.run[0]');
  assert.deepEqual(request,{id:request.id,pageId:'review',ids:['source','sink'],graph:expected.pages[0].graph});
  assert.equal(typeof request.id,'string'); assert.ok(request.id.length);
  assert.deepEqual(await cdp.evaluate('calls.run'),[request],'One explicit Run captures one complete graph');
  await click('#host article[data-node="source"] .plaina-canvas-node-title'); await key('ArrowRight');
  await cdp.evaluate(`window.detached=view.getState(); detached.pages[0].graph.title='Detached mutation';
    detached.pages[0].graph.edges[0].target.annotation.owner='Detached mutation';
    calls.save[0].pages[0].graph.nodes[0].inputs.text='Save argument mutation';`);
  assert.deepEqual(await cdp.evaluate('calls.run'),[request],'Later edits and detached/save argument mutations cannot rewrite the captured Run');
  expected.pages[0].graph.nodes[0].x=32;
  await assertAccepted('Only the later coordinate edit changes the workspace');
  // The adapter also receives a detached request: reconciliation must use the original capture.
  await cdp.evaluate(`calls.run[0].graph.title='Run argument mutation';
    calls.run[0].graph.edges[0].source.annotation='Run argument mutation'; receipts.run.resolve({status:'unknown'});`);
  await button('Run graph','#host'); await button('Load','#host');
  assert.deepEqual(await cdp.evaluate('[calls.run.length,calls.load.length,calls.reconcile.length]'),[1,1,0]);
  await button('Check run outcome','#host');
  assert.deepEqual(await cdp.evaluate('calls.reconcile'),[request],'Unknown-run recovery retains the original full graph despite adapter mutation');
  await settle('reconcile',{status:'rejected'});
  await assertAccepted('A receipt never rewrites authored graph metadata');
  const stored=metadataWorkspace(); stored.pages[0].graph.nodes[0].x=31;
  stored.pages[0].graph.nodes[1].x=340; stored.pages[0].graph.nodes[1].y=110;
  stored.pages[0].graph.nodes.pop(); stored.pages[0].graph.edges.pop(); stored.pages[0].selectedId=null;
  assert.deepEqual(JSON.parse(await cdp.evaluate(`localStorage.getItem('metadata-workspace')`)),stored);
  assert.deepEqual(await cdp.evaluate('fetchCalls'),[]);
  await cdp.evaluate('other.destroy()');
});

if (canvasFixture) test('contract fixture: stale structural proposals preserve current opaque metadata and respect endpoint identity', async () => {
  const authored=metadataWorkspace(), expected=metadataWorkspace();
  await cdp.evaluate(`view.setState(${JSON.stringify(authored)}); window.stale=${JSON.stringify(authored.pages[0].graph)};
    import('/canvas.js').then(module=>{window.boundary=module.canvasBoundary});`);
  // A host-authoritative update arrives after the canvas captured its proposal.
  expected.pages[0].graph.title='Latest accepted 日本語';
  expected.pages[0].graph.panels.inspector={open:true,width:180};
  expected.pages[0].graph.nodes[0].inputs={text:'Latest inputs',enabled:false};
  expected.pages[0].graph.nodes[0].definitionId='latest-definition';
  expected.pages[0].graph.edges[0].style={colour:'green',width:2};
  expected.pages[0].graph.edges[0].metadata={route:['latest']};
  expected.pages[0].graph.edges[0].source.annotation='Latest source';
  expected.pages[0].graph.edges[0].target.annotation={owner:'Latest target'};
  await cdp.evaluate(`view.setState(${JSON.stringify(expected)});
    delete stale.viewport; delete stale.panels; delete stale.edges[0].source.nothing;
    stale.unowned='callback graph field'; stale.nodes[0].unowned='callback node field';
    stale.edges[0].unowned='callback edge field'; stale.edges[0].source.unowned='callback endpoint field';
    stale.nodes[0].x=90; boundary.propose(stale);`);
  expected.pages[0].graph.nodes[0].x=90;
  assert.deepEqual(await cdp.evaluate('view.getState()'),expected,'Only structural fields supersede current accepted data');

  await cdp.evaluate(`stale.edges[0].source={node:'branch',port:'out',annotation:'wrong source',unowned:42}; boundary.propose(stale)`);
  expected.pages[0].graph.edges[0].source={node:'branch',port:'out'};
  assert.deepEqual(await cdp.evaluate('view.getState()'),expected,'A changed source drops its annotations while the unchanged target retains current metadata');
  await cdp.evaluate(`stale.edges[0].target={node:'sink',port:'alternate',annotation:'wrong input'}; boundary.propose(stale)`);
  expected.pages[0].graph.edges[0].target={node:'sink',port:'alternate'};
  assert.deepEqual(await cdp.evaluate('view.getState()'),expected,'A changed port on the same target node does not inherit annotations');

  await cdp.evaluate(`stale.edges.push({id:'new-wire',source:{node:'source',port:'out',annotation:'unowned'},
    target:{node:'branch',port:'in',annotation:'unowned'},style:{colour:'unowned'},unowned:false}); boundary.propose(stale)`);
  expected.pages[0].graph.edges.push({id:'new-wire',source:{node:'source',port:'out'},target:{node:'branch',port:'in'}});
  assert.deepEqual(await cdp.evaluate('view.getState()'),expected,'A new wire accepts valid structural fields without granting authority to callback extras');

  await cdp.evaluate(`stale.nodes[1].y=160; stale.edges[0].target.port='missing'; boundary.propose(stale)`);
  assert.match(await status(),/Change rejected/);
  assert.deepEqual(await cdp.evaluate('view.getState()'),expected,'An invalid proposal cannot partially replace any accepted field');
  await cdp.evaluate(`stale.edges[0].target.port='alternate'; boundary.propose(stale)`);
  expected.pages[0].graph.nodes[1].y=160;
  assert.deepEqual(await cdp.evaluate('view.getState()'),expected,'A corrected later proposal succeeds');
  await cdp.evaluate(`stale.nodes=[stale.nodes[2],stale.nodes[0],stale.nodes[1]];
    stale.edges=[stale.edges[2],stale.edges[0],stale.edges[1]]; boundary.propose(stale)`);
  const graph=expected.pages[0].graph;
  graph.nodes=[graph.nodes[2],graph.nodes[0],graph.nodes[1]];
  graph.edges=[graph.edges[2],graph.edges[0],graph.edges[1]];
  assert.deepEqual(await cdp.evaluate('view.getState()'),expected,'Proposed collection order changes without moving metadata between identities');
  await button('Save'); assert.deepEqual(await cdp.evaluate('calls.save'),[expected]);
  await settle('save',{status:'saved'});
  assert.deepEqual(await cdp.evaluate('[calls.run,calls.reconcile,fetchCalls]'),[[],[],[]]);
});

test(`${mode}: explicit rename changes only the active title and preserves drafts and closed history`, async () => {
  await cdp.evaluate(`window.rich=api.createExampleState(); rich.metadata={owner:'workspace'};
    rich.tabs.metadata={order:'authored'}; rich.tabs.tabs[0].metadata={colour:'blue'};
    rich.pages[0].metadata={folder:'drafts'}; rich.pages[0].graph.metadata={description:'Retain graph metadata'};
    rich.pages[0].graph.nodes[0].metadata={source:'authored'}; rich.pages[0].graph.edges[0].metadata={route:2};
    for(const [id,title] of [['plans','Plans'],['archive','Archive']]) {
      rich.pages.push({...structuredClone(rich.pages[0]),id}); rich.tabs.tabs.push({id,title,metadata:{owner:id}});
    }
    view.setState(rich);`);
  await click('.wb-tabs [aria-label="Close Archive"]');
  const before=await cdp.evaluate('view.getState()');
  await replace('.wb-inspector [name=label]','Unsent inspector label');
  await replace('.wb-inspector [name=inputs]','{"unfinished":');
  const hostile='  Δοκιμή 日本語 🧭 <img src=x onerror="window.titleInjected=true">  ';
  await replace(titleField,hostile);
  assert.deepEqual(await cdp.evaluate('view.getState()'),before,'Typing is only a draft');
  assert.deepEqual(await cdp.evaluate('calls'),noCalls);
  await button('Rename graph');
  const expected=structuredClone(before); expected.tabs.tabs[0].title=hostile;
  assert.deepEqual(await cdp.evaluate('view.getState()'),expected,'The title is the only accepted change');
  assert.deepEqual(await cdp.evaluate(`[
    [...document.querySelectorAll('.wb-tabs button')].some(node=>node.textContent===${JSON.stringify(hostile)}),
    [...document.querySelectorAll('.wb-tabs button')].some(node=>node.getAttribute('aria-label')===${JSON.stringify('Close '+hostile)}),
    document.querySelector('.wb-inspector [name=label]').value,
    document.querySelector('.wb-inspector [name=inputs]').value,
    document.querySelectorAll('img').length,Boolean(window.titleInjected)]`),
    [true,true,'Unsent inspector label','{"unfinished":',0,false]);
  assert.deepEqual(await cdp.evaluate('calls'),noCalls);
  await button('Reopen closed tab','.wb-tabs');
  const reopened=structuredClone(expected);
  reopened.tabs.tabs.push({id:'archive',title:'Archive',metadata:{owner:'archive'}}); reopened.tabs.activeId='archive';
  assert.deepEqual(await cdp.evaluate('view.getState()'),reopened,'Rename keeps pre-existing close history');
  await button(hostile.trim(),'.wb-tabs');
  await click(`.wb-tabs [aria-label=${JSON.stringify('Close '+hostile)}]`);
  await button('Reopen closed tab','.wb-tabs');
  reopened.tabs.activeId='notes';
  assert.deepEqual(await cdp.evaluate('view.getState()'),reopened,'Close/reopen retains the renamed title and original tab order');
});

test(`${mode}: blank title recovery, keyboard activation and graph switching retain the right title`, async () => {
  const before=await cdp.evaluate('view.getState()');
  assert.deepEqual(await cdp.evaluate(`(()=>{const field=document.querySelector(${JSON.stringify(titleField)});
    const rename=[...document.querySelectorAll('.wb-toolbar button')].find(node=>node.textContent==='Rename graph');
    return [field.labels[0].textContent.trim(),field.value,rename.type];})()`),['Graph title','Notes graph','button']);
  for(const blank of ['', '   \u2003  ']) {
    await replace(titleField,blank);
    await key('Tab');
    assert.equal(await cdp.evaluate('document.activeElement.textContent'),'Rename graph');
    await key('Enter');
    assert.deepEqual(await cdp.evaluate('view.getState()'),before);
    assert.equal(await cdp.evaluate(`document.querySelector(${JSON.stringify(titleField)}).value`),blank);
    assert.match(await cdp.evaluate('document.querySelector(".wb-title-error").textContent'),/Enter.*non-whitespace.*Rename graph/);
    assert.equal(await cdp.evaluate(`document.querySelector(${JSON.stringify(titleField)}).getAttribute('aria-invalid')`),'true');
  }
  await replace(titleField,'  Keyboard title Ω  '); await key('Tab'); await key('Enter');
  const expected=structuredClone(before); expected.tabs.tabs[0].title='  Keyboard title Ω  ';
  assert.deepEqual(await cdp.evaluate('view.getState()'),expected);
  assert.equal(await cdp.evaluate('document.querySelector(".wb-title-error").hidden'),true);
  await button('New graph');
  assert.equal(await cdp.evaluate(`document.querySelector(${JSON.stringify(titleField)}).value`),'Untitled graph');
  await replace(titleField,'Draft for the new graph');
  await button('Keyboard title Ω','.wb-tabs');
  assert.equal(await cdp.evaluate(`document.querySelector(${JSON.stringify(titleField)}).value`),'  Keyboard title Ω  ');
  const switched=await cdp.evaluate('view.getState()');
  await button('Rename graph');
  assert.deepEqual(await cdp.evaluate('view.getState()'),switched);
  await click('.wb-tabs [aria-label="Close   Keyboard title Ω  "]');
  await click('.wb-tabs [aria-label="Close Untitled graph"]');
  assert.deepEqual(await cdp.evaluate(`[document.querySelector(${JSON.stringify(titleField)}).disabled,
    [...document.querySelectorAll('.wb-toolbar button')].find(node=>node.textContent==='Rename graph').disabled]`),[true,true]);
  const empty=await cdp.evaluate('view.getState()'); await button('Rename graph');
  assert.deepEqual(await cdp.evaluate('view.getState()'),empty);
  assert.deepEqual(await cdp.evaluate('calls'),noCalls);
});

test(`${mode}: rename participates in Save and Load revision checks while same-title activation is a no-op`, async () => {
  await button('Save');
  await button('Rename graph');
  assert.match(await status(),/save pending/,'Same title leaves status unchanged');
  await settle('save',{status:'saved'});
  assert.equal(await status(),'Saved workspace.','Same title does not advance the revision');
  const before=await cdp.evaluate('view.getState()');
  await button('Save');
  await replace(titleField,'Newer than Save'); await button('Rename graph');
  assert.deepEqual(await cdp.evaluate('calls.save'),[before,before]);
  await settle('save',{status:'saved'});
  assert.match(await status(),/newer local changes remain unsaved/);
  const afterSave=structuredClone(before); afterSave.tabs.tabs[0].title='Newer than Save';
  assert.deepEqual(await cdp.evaluate('view.getState()'),afterSave);
  await button('Load');
  await replace(titleField,'Newer than Load'); await button('Rename graph');
  await settle('load',before);
  assert.match(await status(),/Load not applied/);
  const afterLoad=structuredClone(before); afterLoad.tabs.tabs[0].title='Newer than Load';
  assert.deepEqual(await cdp.evaluate('view.getState()'),afterLoad);
  assert.equal(await cdp.evaluate(`document.querySelector(${JSON.stringify(titleField)}).value`),'Newer than Load');
  await button('Save');
  assert.deepEqual(await cdp.evaluate('calls.save.at(-1)'),afterLoad);
  await settle('save',{status:'saved'});
  assert.deepEqual(await cdp.evaluate('[calls.run,calls.reconcile]'),[[],[]]);
});

test(`${mode}: authoritative titles replace drafts and invalid replacements retain usable state`, async () => {
  for(const operation of ['setState','Load']) {
    await replace(titleField,'Unaccepted draft');
    const accepted=await cdp.evaluate('api.createExampleState()'); accepted.tabs.tabs[0].title=`  Accepted ${operation} ✓  `;
    if(operation==='setState') await cdp.evaluate(`view.setState(${JSON.stringify(accepted)})`);
    else {await button('Load'); await settle('load',accepted);}
    assert.deepEqual(await cdp.evaluate('view.getState()'),accepted);
    assert.equal(await cdp.evaluate(`document.querySelector(${JSON.stringify(titleField)}).value`),accepted.tabs.tabs[0].title);
    assert.equal(await cdp.evaluate(`document.querySelector('.wb-tabs button[aria-label]').getAttribute('aria-label')==='Close '+${JSON.stringify(accepted.tabs.tabs[0].title)}`),true);
    for(const invalid of [42,null]) {
      const rejected=structuredClone(accepted); rejected.tabs.tabs[0].title=invalid;
      if(operation==='setState') await assert.rejects(cdp.evaluate(`view.setState(${JSON.stringify(rejected)})`),/title/);
      else {await button('Load'); await settle('load',rejected); assert.match(await status(),/Load failed/);}
      assert.deepEqual(await cdp.evaluate('view.getState()'),accepted);
      assert.equal(await cdp.evaluate(`document.querySelector(${JSON.stringify(titleField)}).value`),accepted.tabs.tabs[0].title);
    }
  }
  assert.deepEqual(await cdp.evaluate('[calls.save,calls.run,calls.reconcile]'),[[],[],[]]);
});

test(`${mode}: renaming preserves a captured Run and its unknown-outcome fence`, async () => {
  const before=await cdp.evaluate('view.getState()');
  await button('Run graph'); const request=await cdp.evaluate('calls.run[0]');
  await replace(titleField,'Renamed while running'); await button('Rename graph');
  assert.deepEqual(await cdp.evaluate('calls.run'),[request]);
  await settle('run',{status:'unknown'});
  await replace(titleField,'Renamed while unknown'); await button('Rename graph');
  const expected=structuredClone(before); expected.tabs.tabs[0].title='Renamed while unknown';
  assert.deepEqual(await cdp.evaluate('view.getState()'),expected);
  assert.deepEqual(await cdp.evaluate(`['Run graph','Load','Check run outcome'].map(text=>{
    const button=[...document.querySelectorAll('.wb-toolbar button')].find(node=>node.textContent===text);
    return [button.disabled,button.hidden];})`),[[true,false],[true,false],[false,false]]);
  await button('Run graph'); await button('Load');
  assert.deepEqual(await cdp.evaluate('calls'),{load:[],save:[],run:[request],reconcile:[]});
  await button('Check run outcome');
  assert.deepEqual(await cdp.evaluate('calls.reconcile'),[request]);
  assert.deepEqual(request.graph,before.pages[0].graph);
  await settle('reconcile',{status:'accepted'});
});

test(`${mode}: rename isolates mounts, never submits a surrounding form and detaches listeners on destroy`, async () => {
  await cdp.evaluate(`window.form=document.createElement('form'); document.body.append(form);
    form.append(document.querySelector('#host')); window.submissions=0;
    form.addEventListener('submit',event=>{event.preventDefault();submissions++});
    window.otherHost=document.createElement('div'); document.body.append(otherHost);
    window.other=api.mountWorkspace({container:otherHost,adapter:api.createLocalAdapter(localStorage)});`);
  const otherBefore=await cdp.evaluate('other.getState()');
  await replace('#host '+titleField,'Only this mount'); await button('Rename graph','#host');
  assert.deepEqual(await cdp.evaluate('other.getState()'),otherBefore);
  assert.equal(await cdp.evaluate(`otherHost.querySelector(${JSON.stringify(titleField)}).value`),'Notes graph');
  await replace('#host '+titleField,'Keyboard in a form'); await key('Tab'); await key('Enter');
  assert.equal(await cdp.evaluate('view.getState().tabs.tabs[0].title'),'Keyboard in a form');
  assert.equal(await cdp.evaluate('submissions'),0);
  const beforeDestroy=await cdp.evaluate('view.getState()');
  await cdp.evaluate(`window.retainedTitle=document.querySelector('#host '+${JSON.stringify(titleField)});
    window.retainedRename=[...document.querySelectorAll('#host .wb-toolbar button')].find(node=>node.textContent==='Rename graph');
    window.retainedError=document.querySelector('#host .wb-title-error');`);
  assert.deepEqual(await eventTypes('retainedRename'),['click']);
  await cdp.evaluate(`view.destroy();
    retainedTitle.value=''; retainedTitle.dispatchEvent(new Event('input',{bubbles:true})); retainedRename.click();
    retainedTitle.value='Detached rename'; retainedTitle.dispatchEvent(new Event('change',{bubbles:true})); retainedRename.click();`);
  assert.deepEqual(await eventTypes('retainedRename'),[],'Destroy removes the listener even from a retained detached button');
  assert.deepEqual(await eventTypes('retainedTitle'),[]);
  assert.deepEqual(await cdp.evaluate('view.getState()'),beforeDestroy);
  assert.equal(await cdp.evaluate('retainedError.textContent'),'');
  assert.deepEqual(await cdp.evaluate('calls'),noCalls);
  assert.deepEqual(await cdp.evaluate('other.getState()'),otherBefore);
  assert.equal(await cdp.evaluate('submissions'),0);
  await cdp.evaluate('other.destroy()');
});


test(`${mode}: imports are inert, snapshots are detached and invalid updates retain the workspace`, async () => {
  assert.deepEqual(await cdp.evaluate('[calls,original===view.getState(),document.querySelectorAll(".wb-workspace").length,document.querySelector("#existing").textContent]'),[
    {load:[],save:[],run:[],reconcile:[]},false,1,'Existing host content',
  ]);
  assert.equal(await cdp.evaluate('importBefore===importAfter'),true);
  assert.deepEqual(await cdp.evaluate('fetchCalls'),[]);
  await cdp.evaluate(`window.changed=view.getState(); changed.pages[0].graph.nodes[0].label='External mutation'; original.pages[0].graph.nodes[0].label='Caller mutation';`);
  assert.equal(await cdp.evaluate('view.getState().pages[0].graph.nodes[0].label'),'Release notes');
  await assert.rejects(cdp.evaluate(`const invalid=view.getState(); invalid.pages[0].graph.edges[0].target.port='missing'; view.setState(invalid)`),/Edge must connect/);
  assert.equal(await cdp.evaluate('view.getState().pages[0].graph.edges.length'),1);
  await assert.rejects(cdp.evaluate(`view.setState({...view.getState(),version:99})`),/Unsupported workspace version/);
  await button('Save');
  assert.equal(await cdp.evaluate('calls.save[0].pages[0].graph.nodes[0].label'),'Release notes');
  await settle('save',{status:'saved'});
});

test(`${mode}: add, edit, connect and explicit Run capture the actual graph without executing edits`, async () => {
  await addText();
  assert.equal(await cdp.evaluate('view.getState().pages[0].graph.nodes.length'),3);
  const hostile='<img src=x onerror="window.injected=true">';
  await replace('.wb-inspector [name=label]',hostile);
  await replace('.wb-inspector [name=inputs]','{"text":"Approved release notes","tags":["release",2]}');
  await button('Apply changes','.wb-inspector');
  assert.deepEqual(await cdp.evaluate(`view.getState().pages[0].graph.nodes.at(-1).inputs`),{text:'Approved release notes',tags:['release',2]});
  // Native select keyboard input chooses the newly added output.
  await click('[aria-label="Source output"]'); await key('End'); await key('Enter');
  await button('Connect');
  assert.equal(await cdp.evaluate('view.getState().pages[0].graph.edges.length'),2);
  await button('Connect');
  assert.equal(await cdp.evaluate('view.getState().pages[0].graph.edges.length'),2,'Duplicate connection is not added');
  assert.deepEqual(await cdp.evaluate('[calls.run.length,document.querySelectorAll("img").length,Boolean(window.injected)]'),[0,0,false]);
  await button('Save');
  assert.equal(await cdp.evaluate('calls.save[0].pages[0].graph.nodes.at(-1).label'),hostile);
  await settle('save',{status:'saved'});
  await button('Run graph');
  await button('Run graph');
  assert.equal(await cdp.evaluate('calls.run.length'),1);
  assert.deepEqual(await cdp.evaluate('calls.run[0].graph.nodes.at(-1).inputs'),{text:'Approved release notes',tags:['release',2]});
  assert.equal(await cdp.evaluate('calls.run[0].graph.edges.at(-1).source.node===calls.run[0].graph.nodes.at(-1).id'),true);
  assert.equal(await cdp.evaluate('view.getState().executions.length'),0,'A submission attempt is not execution evidence');
  await replace('.wb-inspector [name=label]','A later unsent edit'); await button('Apply changes','.wb-inspector');
  assert.equal(await cdp.evaluate('calls.run[0].graph.nodes.at(-1).label'),hostile);
  await settle('run',{status:'accepted',executions:[{id:'actual-queue-record',status:'queued'}]});
  assert.match(await status(),/Run accepted/);
  assert.match(await cdp.evaluate('document.querySelector(".wb-dashboard").textContent'),/actual-queue-record/);
  assert.equal(await cdp.evaluate('view.getState().executions[0].status'),'queued');
});

test(`${mode}: tabs retain independent graphs across close and reopen`, async () => {
  await button('New graph'); await addText();
  const createdId=await cdp.evaluate('view.getState().tabs.activeId');
  assert.equal(await cdp.evaluate('view.getState().pages.find(p=>p.id===view.getState().tabs.activeId).graph.nodes.length'),1);
  await button('Notes graph','.wb-tabs');
  assert.equal(await cdp.evaluate('view.getState().pages.find(p=>p.id===view.getState().tabs.activeId).graph.nodes.length'),2);
  await click('.wb-tabs [aria-label="Close Notes graph"]');
  assert.equal(await cdp.evaluate('view.getState().pages.find(p=>p.id==="notes").graph.nodes.length'),2);
  await button('Reopen closed tab','.wb-tabs');
  assert.equal(await cdp.evaluate('view.getState().tabs.activeId'),'notes');
  assert.equal(await cdp.evaluate('view.getState().pages.find(p=>p.id===view.getState().tabs.activeId).graph.nodes.length'),2);
  assert.equal(await cdp.evaluate(`view.getState().pages.find(p=>p.id===${JSON.stringify(createdId)}).graph.nodes.length`),1);
  assert.equal(await cdp.evaluate('calls.run.length'),0);
});

test(`${mode}: saves acknowledge only the captured revision; stale loads cannot overwrite later edits`, async () => {
  await button('Save');
  await replace('.wb-inspector [name=label]','Changed while saving'); await button('Apply changes','.wb-inspector');
  await settle('save',{status:'saved'});
  assert.match(await status(),/newer local changes remain unsaved/);
  assert.equal(await cdp.evaluate('calls.save[0].pages[0].graph.nodes[0].label'),'Release notes');
  await button('Load');
  await replace('.wb-inspector [name=label]','Changed while loading'); await button('Apply changes','.wb-inspector');
  await cdp.evaluate(`receipts.load.resolve(api.createExampleState())`);
  assert.match(await status(),/Load not applied/);
  assert.equal(await cdp.evaluate('view.getState().pages[0].graph.nodes[0].label'),'Changed while loading');
  await button('Load'); await cdp.evaluate(`receipts.load.resolve({...api.createExampleState(),version:2})`);
  assert.match(await status(),/Load failed/);
  assert.equal(await cdp.evaluate('view.getState().pages[0].graph.nodes[0].label'),'Changed while loading');
  await button('Save'); await cdp.evaluate(`receipts.save.reject(Error('private adapter diagnostic'))`);
  assert.match(await status(),/Save failed/); assert.doesNotMatch(await status(),/private/);
  await button('Load'); await cdp.evaluate(`receipts.load.resolve(api.createExampleState())`);
  assert.equal(await cdp.evaluate('view.getState().pages[0].graph.nodes[0].label'),'Release notes');
  assert.equal(await cdp.evaluate('calls.run.length'),0);
});

for (const operation of ['Load', 'setState']) test(`${mode}: rejected ${operation} retains accepted data, visible fields and subsequent Save`, async () => {
  await replace('.wb-inspector [name=label]','Unsaved release notes');
  await button('Apply changes','.wb-inspector');
  const before = await cdp.evaluate('view.getState()');
  for (const invalidField of ['title', 'port label']) {
    await cdp.evaluate(`window.replacement=api.createExampleState();
      replacement.pages[0].graph.nodes[0].label='Replacement from failed load';
      ${invalidField === 'title' ? "replacement.definitions[0].title=''" : "replacement.definitions[0].ports[0].label=''"};`);
    if (operation === 'setState') await assert.rejects(cdp.evaluate('view.setState(replacement)'), /Definition|port/i);
    else {
      await button('Load'); await cdp.evaluate('receipts.load.resolve(replacement)');
      assert.match(await status(),/Load failed.*retained/);
    }
    assert.deepEqual(await cdp.evaluate('view.getState()'),before);
    assert.equal(await cdp.evaluate('document.querySelector(".wb-inspector [name=label]").value'),'Unsaved release notes');
    assert.match(await cdp.evaluate('document.querySelector(".wb-canvas").textContent'),/Unsaved release notes/);
  }
  await button('Save');
  assert.deepEqual(await cdp.evaluate('calls.save[0]'),before);
  await settle('save',{status:'saved'});
  assert.equal(await cdp.evaluate('calls.run.length'),0);
});

if (canvasFixture) test('contract fixture: component application failure rolls back Load and setState views and preserves tab history', async () => {
  await button('New graph');
  await click('.wb-tabs [aria-label="Close Untitled graph"]');
  const before=await cdp.evaluate('view.getState()');
  await cdp.evaluate(`(async()=>{window.boundary=(await import('/canvas.js')).canvasBoundary;
    window.replacement=api.createExampleState(); replacement.pages[0].graph.nodes[0].label='Rejected replacement';
    replacement.tabs.tabs[0].title='Rejected tab'; replacement.definitions[0].title='Rejected definition';
    replacement.executions=[{id:'rejected-execution',status:'queued'}]; boundary.failNext=true;})()`);
  await assert.rejects(cdp.evaluate('view.setState(replacement)'),/Injected canvas/);
  assert.deepEqual(await cdp.evaluate('view.getState()'),before);
  await button('Load');
  await cdp.evaluate('boundary.failNext=true; receipts.load.resolve(replacement)');
  assert.match(await status(),/Load failed.*retained/);
  assert.deepEqual(await cdp.evaluate('view.getState()'),before);
  assert.match(await cdp.evaluate('document.querySelector(".wb-canvas").textContent'),/Release notes/);
  assert.equal(await cdp.evaluate('document.querySelector(".wb-inspector [name=label]").value'),'Release notes');
  assert.doesNotMatch(await cdp.evaluate('document.querySelector(".wb-workspace").textContent'),/Rejected tab|Rejected definition|rejected-execution/);
  await button('Save'); assert.deepEqual(await cdp.evaluate('calls.save[0]'),before);
  await settle('save',{status:'saved'});
  await button('Reopen closed tab','.wb-tabs');
  assert.equal(await cdp.evaluate('view.getState().tabs.tabs.at(-1).title'),'Untitled graph');
  await cdp.evaluate('view.setState(api.createExampleState())');
  await button('Reopen closed tab','.wb-tabs');
  assert.deepEqual(await cdp.evaluate('view.getState().tabs'),{tabs:[{id:'notes',title:'Notes graph'}],activeId:'notes'});
});

if (canvasFixture) test('contract fixture: stale canvas proposals change geometry without replacing shell-owned values', async () => {
  await cdp.evaluate(`window.stale=view.getState().pages[0].graph; stale.nodes[0].definitionId='stale-definition';
    stale.nodes[0].unexpected='unowned'; stale.nodes[0].x=100;`);
  await replace('.wb-inspector [name=inputs]','{"text":"Approved current text"}');
  await button('Apply changes','.wb-inspector');
  await cdp.evaluate(`import('/canvas.js').then(module=>module.canvasBoundary.propose(stale))`);
  assert.deepEqual(await cdp.evaluate(`(()=>{const node=view.getState().pages[0].graph.nodes[0];
    return [node.x,node.inputs,node.definitionId,Object.hasOwn(node,'unexpected')];})()`),
    [100,{text:'Approved current text'},'text',false]);
  await button('Run graph');
  assert.equal(await cdp.evaluate('calls.run[0].graph.nodes[0].inputs.text'),'Approved current text');
  await settle('run',{status:'rejected'});
});

if (canvasFixture) for (const operation of ['Load', 'setState']) test(`contract fixture: failed ${operation} view restoration is visible and fences Run until a valid replacement`, async () => {
  const before=await cdp.evaluate('view.getState()');
  await cdp.evaluate(`import('/canvas.js').then(module=>{module.canvasBoundary.failuresRemaining=2})`);
  if (operation === 'setState') await assert.rejects(cdp.evaluate('view.setState(api.createExampleState())'),/view recovery failed/);
  else {
    await button('Load'); await settle('load',await cdp.evaluate('api.createExampleState()'));
  }
  assert.match(await status(),/views could not be restored.*Remount/);
  assert.deepEqual(await cdp.evaluate('view.getState()'),before);
  await button('Run graph');
  await button('Run selection','.wb-canvas');
  assert.equal(await cdp.evaluate('calls.run.length'),0);
  await cdp.evaluate('view.setState(api.createExampleState())');
  await button('Run graph');
  assert.equal(await cdp.evaluate('calls.run.length'),1);
  await settle('run',{status:'rejected'});
});

if (canvasFixture) for (const operation of ['save', 'load']) test(`contract fixture: settled ${operation} failures remain visible after failed view restoration`, async () => {
  await replace('.wb-inspector [name=label]','Irreplaceable release notes');
  await button('Apply changes','.wb-inspector');
  const before=await cdp.evaluate('view.getState()');
  await cdp.evaluate(`import('/canvas.js').then(module=>{module.canvasBoundary.failuresRemaining=2})`);
  await assert.rejects(cdp.evaluate('view.setState(api.createExampleState())'),/view recovery failed/);
  assert.match(await status(),/views could not be restored.*Remount/);

  const title=operation === 'save' ? 'Save' : 'Load';
  for (const failure of ['rejected promise', 'invalid acknowledgement']) {
    await button(title);
    assert.match(await status(),/pending/);
    if (failure === 'rejected promise') await cdp.evaluate(`receipts.${operation}.reject(Error('private adapter diagnostic'))`);
    else await settle(operation,{});
    const message=await status();
    assert.match(message,new RegExp(`${title} failed.*retained`));
    assert.match(message,/views could not be restored.*Remount/i);
    assert.doesNotMatch(message,/pending|private/);
    assert.deepEqual(await cdp.evaluate(`['Load','Save','Run graph'].map(title=>[...document.querySelectorAll('.wb-toolbar button')].find(button=>button.textContent===title).disabled)`),[false,false,true]);
    await button('Run graph'); await button('Run selection','.wb-canvas');
    assert.deepEqual(await cdp.evaluate('view.getState()'),before);
    assert.equal(await cdp.evaluate('calls.run.length'),0);
  }
  if (operation === 'save') assert.deepEqual(await cdp.evaluate('calls.save'),[before,before]);
  await cdp.evaluate('view.setState(api.createExampleState())');
  await button('Run graph');
  assert.equal(await cdp.evaluate('calls.run.length'),1);
  await settle('run',{status:'rejected'});
});

test(`${mode}: Run identities distinguish identical mounts, remounts and loaded browser snapshots`, async () => {
  await workspaceStyles(); await observeRunIdentities();
  const authored=metadataWorkspace();
  await cdp.evaluate(`view.destroy(); window.authored=${JSON.stringify(authored)};
    window.local=api.createLocalAdapter(localStorage,'correlation-workspace');
    window.receiver={byId:new Map(),admissions:[],replays:0,conflicts:0,
      receive(request) {
        const captured=structuredClone(request), previous=this.byId.get(captured.id);
        if(previous) {
          if(JSON.stringify(previous)===JSON.stringify(captured)) {this.replays++; return {status:'accepted'};}
          this.conflicts++; return {status:'rejected',message:'Conflicting request identity'};
        }
        this.byId.set(captured.id,captured); this.admissions.push(structuredClone(captured));
        return {status:'accepted'};
      }};
    window.sharedAdapter={
      load() {calls.load.push(true); return local.load();},
      save(state) {calls.save.push(structuredClone(state)); return local.save(state);},
      run(request) {calls.run.push(structuredClone(request)); return receiver.receive(request);},
      reconcile(request) {calls.reconcile.push(structuredClone(request)); return {status:'unknown'};}
    };
    window.view=api.mountWorkspace({container:document.querySelector('#host'),state:authored,adapter:sharedAdapter});
    window.otherHost=document.createElement('div'); otherHost.id='other-host'; document.body.append(otherHost);
    window.other=api.mountWorkspace({container:otherHost,state:authored,adapter:sharedAdapter});`);

  for(const [scope,handle] of [['#host','view'],['#other-host','other']]) {
    await button('New graph',scope);
    for(const name of ['Source','Review']) {await replace(scope+' .wb-palette input',name); await key('Enter');}
    await button('Connect',scope);
    assert.deepEqual(await cdp.evaluate(`${handle}.getState().pages.at(-1)`),{
      id:'graph-1',selectedId:'node-3',graph:{nodes:[
        {id:'node-2',definitionId:'authored-source',label:'Source',x:80,y:80,inputs:{},ports:[{id:'out',label:'Value',direction:'out'}]},
        {id:'node-3',definitionId:'authored-sink',label:'Review',x:180,y:80,inputs:{},ports:[{id:'in',label:'Input',direction:'in'},{id:'alternate',label:'Alternate',direction:'in'}]},
      ],edges:[{id:'edge-4',source:{node:'node-2',port:'out'},target:{node:'node-3',port:'in'}}]},
    },'New graph, add and connect retain presentation ID allocation');
    await cdp.evaluate(`${handle}.setState(authored)`);
  }
  assert.deepEqual(await cdp.evaluate('[calls,receiver.admissions,runIdentities,localStorage.length]'),[noCalls,[],[],0],
    'Presentation edits allocate no Run identities and reach no receiver');

  const submitPair = async count => {
    await button('Run graph','#host');
    await keyboardRun('#other-host');
    const requests=await cdp.evaluate('calls.run');
    assert.equal(requests.length,count);
    for(const request of requests) assert.deepEqual(request,{
      id:request.id,pageId:'review',ids:['source','sink','branch'],graph:authored.pages[0].graph,
    },'Every request captures the independently authored page, node order and full graph');
    assert.equal(new Set(requests.map(request=>request.id)).size,count,'Every deliberate Run has a distinct identity');
    assert.deepEqual(await cdp.evaluate('runIdentities'),requests.map(request=>request.id),'Run IDs are unchanged native cryptographic output');
    for(const request of requests) assert.match(request.id,/^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/);
    assert.deepEqual(await cdp.evaluate('[receiver.byId.size,receiver.admissions,receiver.replays,receiver.conflicts,calls.reconcile]'),
      [count,requests,0,0,[]],'The shared receiver admits each submission once without replay or conflict');
    assert.deepEqual(await cdp.evaluate('[authored,view.getState(),other.getState()]'),[authored,authored,authored],
      'Both mounts and the caller snapshot retain all authored values');
    assert.deepEqual(JSON.parse(await cdp.evaluate("localStorage.getItem('correlation-workspace')")),authored,
      'The saved browser snapshot contains authored state without Run identity or admission records');
  };
  await submitPair(2);
  await button('New graph','#other-host');
  assert.equal(await cdp.evaluate('other.getState().tabs.activeId'),'graph-5','Run does not consume the presentation counter');
  await cdp.evaluate(`other.setState(authored); view.destroy();
    window.view=api.mountWorkspace({container:document.querySelector('#host'),state:authored,adapter:sharedAdapter});`);
  assert.deepEqual(await cdp.evaluate('[calls.run.length,receiver.admissions.length,runIdentities.length]'),[2,2,2],'Remounting submits nothing');
  await submitPair(4);

  for(const scope of ['#host','#other-host']) {
    await replace(scope+' .wb-inspector [name=label]','Unsaved branch edit'); await button('Apply changes',scope+' .wb-inspector');
    await button('Load',scope);
  }
  assert.deepEqual(await cdp.evaluate('[calls.load.length,calls.run.length,runIdentities.length]'),[2,4,4],'Explicit Load submits nothing');
  await submitPair(6);
  // Probe the receiver oracle independently of browser Run and adapter call counts.
  assert.deepEqual(await cdp.evaluate(`(()=>{
    const replay=receiver.receive(structuredClone(calls.run[0]));
    const conflict=structuredClone(calls.run[0]); conflict.graph.nodes[0].inputs.text='Different payload';
    const refused=receiver.receive(conflict);
    return [replay.status,refused.status,receiver.replays,receiver.conflicts,receiver.byId.size,calls.run.length,runIdentities.length];
  })()`),['accepted','rejected',1,1,6,6,6],'The receiver distinguishes equal-ID replay from conflicting reuse');
  assert.deepEqual(await cdp.evaluate('[fetchCalls,view.getState().executions,other.getState().executions]'),[[],[],[]]);
  await cdp.evaluate('other.destroy()');
});

test(`${mode}: secure Run identity refusal is local, sanitized and recoverable on the same mount`, async () => {
  await workspaceStyles(); await observeRunIdentities();
  const before=await cdp.evaluate('view.getState()');
  for(const fault of ['unavailable','throws']) {
    await cdp.evaluate(fault==='unavailable' ? 'crypto.randomUUID=undefined' :
      `crypto.randomUUID=()=>{throw new DOMException('Private identity failure '+JSON.stringify(original),'OperationError')}`);
    await button('Run graph');
    assert.match(await status(),/Run not submitted.*secure.*HTTPS or localhost.*Run again/i);
    assert.doesNotMatch(await status(),/unknown|Private|OperationError|notes-text|Describe the next release/);
    assert.deepEqual(await cdp.evaluate('[calls,runIdentities,localStorage.length,view.getState()]'),[noCalls,[],0,before],
      'A native identity boundary failure reaches no adapter and writes no workspace or execution row');
    assert.deepEqual(await cdp.evaluate(`['Load','Save','Run graph','Check run outcome'].map(text=>{
      const node=[...document.querySelectorAll('.wb-toolbar button')].find(node=>node.textContent===text);
      return [node.disabled,node.hidden];})`),[[false,false],[false,false],[false,false],[false,true]],
      'Local refusal creates no pending or unknown-outcome fence');
  }
  await replace('.wb-inspector [name=label]','Still editable after refusal'); await button('Apply changes','.wb-inspector');
  const edited=structuredClone(before); edited.pages[0].graph.nodes[0].label='Still editable after refusal';
  assert.deepEqual(await cdp.evaluate('view.getState()'),edited);
  await cdp.evaluate('crypto.randomUUID=observedRunUUID');
  assert.deepEqual(await cdp.evaluate('[calls.run,runIdentities]'),[[],[]],'Removing the fault does not automatically resend');
  await button('Run graph');
  const identities=await cdp.evaluate('runIdentities'); assert.equal(identities.length,1);
  assert.deepEqual(await cdp.evaluate('calls.run'),[{id:identities[0],pageId:'notes',ids:['notes-text','notes-display'],graph:edited.pages[0].graph}]);
  await settle('run',{status:'accepted'});
  assert.match(await status(),/Run accepted/);
  assert.deepEqual(await cdp.evaluate('[calls.reconcile,view.getState().executions,localStorage.length,original]'),[[],[],0,before]);
});

test(`${mode}: unknown run outcomes preserve the captured identity across repeated explicit reconciliation`, async () => {
  await workspaceStyles(); await observeRunIdentities();
  const authored=metadataWorkspace();
  await cdp.evaluate(`window.authored=${JSON.stringify(authored)}; view.setState(authored)`);
  await button('Load'); await cdp.evaluate("receipts.load.reject(Error('Private load diagnostic'))");
  assert.match(await status(),/Load failed/);
  assert.deepEqual(await cdp.evaluate('view.getState()'),authored);
  await button('Run graph');
  const captured=await cdp.evaluate('calls.run[0]');
  assert.deepEqual(captured,{id:captured.id,pageId:'review',ids:['source','sink','branch'],graph:authored.pages[0].graph});
  assert.deepEqual(await cdp.evaluate('runIdentities'),[captured.id]);
  await button('Run graph'); await button(canvasFixture?'Run selection':'Run','.wb-canvas'); await button('Load'); await button('Save');
  assert.deepEqual(await cdp.evaluate('[calls.run.length,calls.load.length,calls.save.length]'),[1,1,0],'Pending acknowledgement fences further submissions and persistence');
  await replace('.wb-inspector [name=label]','Edited during pending acknowledgement'); await button('Apply changes','.wb-inspector');
  await cdp.evaluate(`calls.run[0].id='Mutated run ID'; calls.run[0].pageId='Mutated page'; calls.run[0].ids.length=0;
    calls.run[0].graph.nodes[0].inputs.text='Adapter mutation'; calls.run[0].graph.edges.length=0;
    receipts.run.reject(Error('transport lost'));`);
  assert.match(await status(),/outcome unknown/);
  const replacement=metadataWorkspace();
  replacement.pages[0].id='later-page'; replacement.tabs={tabs:[{id:'later-page',title:'Later graph'}],activeId:'later-page'};
  replacement.pages[0].graph.nodes[0].inputs.text='Authoritative later input';
  await cdp.evaluate(`view.setState(${JSON.stringify(replacement)})`);
  await replace('.wb-inspector [name=label]','Edited while unknown'); await button('Apply changes','.wb-inspector');
  replacement.pages[0].graph.nodes[2].label='Edited while unknown';
  assert.deepEqual(await cdp.evaluate('view.getState()'),replacement,'Authoritative replacement and local editing remain available');
  await button('Run graph'); await button(canvasFixture?'Run selection':'Run','.wb-canvas'); await button('Load');
  assert.deepEqual(await cdp.evaluate('[calls.run.length,calls.load.length,runIdentities.length]'),[1,1,1],'The unknown fence survives replacement and editing');
  await button('Save'); await cdp.evaluate("receipts.save.reject(Error('Private save diagnostic'))");
  assert.match(await status(),/Save failed/); assert.doesNotMatch(await status(),/Private/);
  assert.deepEqual(await cdp.evaluate('calls.save'),[replacement]);

  for(const [index,outcome] of ['unknown','throws','accepted'].entries()) {
    await button('Check run outcome');
    assert.deepEqual(await cdp.evaluate(`calls.reconcile[${index}]`),captured,'Every check receives the exact original captured request');
    assert.equal(await cdp.evaluate(`calls.reconcile.slice(0,${index}).every(previous=>{
      const next=calls.reconcile[${index}];
      return previous!==next && previous.ids!==next.ids && previous.graph!==next.graph
        && previous.graph.nodes!==next.graph.nodes && previous.graph.edges!==next.graph.edges;
    })`),true,'Each reconciliation receives a fresh detached copy');
    await button('Run graph'); await button(canvasFixture?'Run selection':'Run','.wb-canvas'); await button('Load'); await button('Save');
    assert.deepEqual(await cdp.evaluate('[calls.run.length,calls.load.length,calls.save.length,runIdentities]'),[1,1,1,[captured.id]],
      'Reconciliation and fenced actions allocate no identity and invoke no further Run');
    await cdp.evaluate(`Object.assign(calls.reconcile[${index}],{id:'Mutated check ID',pageId:'Mutated page',ids:['Mutated node']});
      calls.reconcile[${index}].graph.nodes[0].inputs.text='Mutated check graph'; calls.reconcile[${index}].graph.edges.length=0;`);
    if(outcome==='throws') await cdp.evaluate("receipts.reconcile.reject(Error('Private reconciliation diagnostic'))");
    else await settle('reconcile',{status:outcome});
    if(outcome!=='accepted') {
      assert.match(await status(),/unknown/);
      assert.equal(await cdp.evaluate("document.querySelector('.wb-toolbar button:nth-child(3)').disabled"),true);
    }
  }
  assert.deepEqual(await cdp.evaluate('[authored,view.getState()]'),[authored,replacement],'Receipts never rewrite authored data or caller snapshots');
  assert.equal(await cdp.evaluate('view.getState().executions.length'),0);
  await button('Run graph'); await settle('run',{ok:true});
  const later=await cdp.evaluate('calls.run[1]');
  assert.notEqual(later.id,captured.id);
  assert.deepEqual(later,{id:later.id,pageId:'later-page',ids:['source','sink','branch'],graph:replacement.pages[0].graph},'A later deliberate Run captures current values with its own identity');
  assert.deepEqual(await cdp.evaluate('runIdentities'),[captured.id,later.id]);
  assert.match(await status(),/outcome unknown/);
  await button('Check run outcome');
  assert.deepEqual(await cdp.evaluate('calls.reconcile[3]'),later);
  await settle('reconcile',{status:'rejected'});
  await button('Run graph'); await settle('run',{status:'rejected',message:'Unsupported definition'});
  assert.match(await status(),/Run rejected.*Unsupported definition/);
  assert.deepEqual(await cdp.evaluate('[calls.run.length,new Set(runIdentities).size,calls.reconcile.length]'),[3,3,4]);
});

test(`${mode}: static index explicitly saves and loads browser storage and never invents run success`, async () => {
  await navigate('/');
  await until(()=>cdp.evaluate('Boolean(document.querySelector(".wb-workspace"))'),'Static index did not mount');
  await button('Load');
  await until(async()=>/Load failed/.test(await status()),'Missing saved workspace was not reported');
  assert.equal(await cdp.evaluate('document.querySelector(".wb-inspector [name=label]").value'),'Release notes');
  await replace('.wb-inspector [name=label]','Persisted release'); await button('Apply changes','.wb-inspector');
  await replace(titleField,'  Saved graph 日本語  '); await button('Rename graph');
  assert.equal(await cdp.evaluate('localStorage.length'),0);
  await button('Save'); await until(async()=>/Saved workspace/.test(await status()),'Save not acknowledged');
  const raw=await cdp.evaluate(`localStorage.getItem('plaina.workspace.v1')`);
  assert.equal(JSON.parse(raw).pages[0].graph.nodes[0].label,'Persisted release');
  assert.equal(JSON.parse(raw).tabs.tabs[0].title,'  Saved graph 日本語  ');
  await navigate('/'); await until(()=>cdp.evaluate('Boolean(document.querySelector(".wb-workspace"))'),'Reload did not mount');
  assert.equal(await cdp.evaluate('document.querySelector(".wb-inspector [name=label]").value'),'Release notes','Mount never loads or executes automatically');
  await button('Load'); await until(async()=>/Loaded workspace/.test(await status()),'Load not applied');
  assert.equal(await cdp.evaluate('document.querySelector(".wb-inspector [name=label]").value'),'Persisted release');
  assert.equal(await cdp.evaluate(`document.querySelector(${JSON.stringify(titleField)}).value`),'  Saved graph 日本語  ');
  assert.equal(await cdp.evaluate('document.querySelector(".wb-tabs button[aria-label]").getAttribute("aria-label")'),'Close   Saved graph 日本語  ');
  await button('Run graph'); await until(async()=>/Run rejected/.test(await status()),'Explicit unavailable execution not shown');
  assert.match(await status(),/No execution adapter configured/);
  assert.equal(JSON.parse(await cdp.evaluate(`localStorage.getItem('plaina.workspace.v1')`)).executions.length,0);
});

test(`${mode}: multiple mounts and disposal isolate state, listeners and late acknowledgements`, async () => {
  await cdp.evaluate(`window.otherHost=document.createElement('div'); document.body.append(otherHost); window.other=api.mountWorkspace({container:otherHost,adapter:api.createLocalAdapter(localStorage)});`);
  await button('Run graph','#host');
  await cdp.evaluate(`window.retainedButton=document.querySelector('#host .wb-toolbar button'); view.destroy(); view.destroy(); receipts.run.resolve({status:'accepted',executions:[{id:'late',status:'succeeded'}]}); retainedButton.click();`);
  assert.deepEqual(await cdp.evaluate('[document.querySelectorAll(".wb-workspace").length,document.querySelector("#existing").textContent,calls.load.length,other.getState().executions.length]'),[1,'Existing host content',0,0]);
  await addText();
  assert.equal(await cdp.evaluate('other.getState().pages[0].graph.nodes.length'),3);
  assert.equal(await cdp.evaluate('view.getState().pages[0].graph.nodes.length'),2);
  await cdp.evaluate('other.destroy()');
  assert.equal(await cdp.evaluate('document.querySelectorAll(".wb-workspace").length'),0);
});

if (canvasFixture) test('contract fixture: canvas callbacks preserve shell-owned inputs and run only on explicit action', async () => {
  await button('Shift first node','.wb-canvas');
  assert.deepEqual(await cdp.evaluate('view.getState().pages[0].graph.nodes[0]'),{
    id:'notes-text',definitionId:'text',label:'Release notes',x:100,y:70,
    inputs:{text:'Describe the next release.'},ports:[{id:'text',label:'Text',direction:'out'}],
  });
  assert.equal(await cdp.evaluate('calls.run.length'),0);
  await button('Run selection','.wb-canvas');
  assert.deepEqual(await cdp.evaluate('calls.run[0].ids'),['notes-text','notes-display']);
  await settle('run',{status:'rejected'});
});
