import assert from 'node:assert/strict';
import { after, before, beforeEach, test } from 'node:test';
import { createServer } from 'node:http';
import { spawn } from 'node:child_process';
import { access, mkdir, mkdtemp, readFile, rm } from 'node:fs/promises';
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
  const scratch = process.platform === 'win32' ? 'C:/tmp' : tmpdir();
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
  try {
    if(cdp) await cdp.call('Browser.close').catch(error=>{if(!/connection closed/i.test(error.message))throw error;});
    else if(browser && browser.exitCode===null)browser.kill();
    if(browser) {await until(()=>browser.exitCode!==null,'Browser did not exit'); await browserExited;}
  } finally {
    if(server)await new Promise(resolve=>server.close(resolve));
    if(profile)await rm(profile,{recursive:true,force:true,maxRetries:10,retryDelay:100});
  }
  assert.deepEqual(browserErrors,[],'No uncaught browser exceptions');
});

async function navigate(path) {
  await cdp.call('Page.navigate',{url:origin+path});
  await until(()=>cdp.evaluate(`location.href === ${JSON.stringify(origin+path)} && document.readyState === 'complete'`),'Page failed to load');
}
beforeEach(async () => {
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
  const codes={Enter:13,Tab:9,ArrowDown:40,Home:36,End:35,a:65};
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
async function addText() { await replace('.wb-palette input', 'Text'); await key('Enter'); }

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

test(`${mode}: unknown run outcomes fence duplicates until an explicit reconciliation`, async () => {
  await button('Run graph');
  await cdp.evaluate(`calls.run[0].graph.nodes[0].inputs.text='Adapter mutation'; receipts.run.reject(Error('transport lost'));`);
  assert.match(await status(),/outcome unknown/);
  assert.equal(await cdp.evaluate('view.getState().pages[0].graph.nodes[0].inputs.text'),'Describe the next release.');
  await button('Run graph');
  assert.equal(await cdp.evaluate('calls.run.length'),1);
  await button('Check run outcome');
  assert.equal(await cdp.evaluate('calls.reconcile[0].id===calls.run[0].id'),true);
  assert.equal(await cdp.evaluate('calls.reconcile[0].graph.nodes[0].inputs.text'),'Describe the next release.');
  await settle('reconcile',{status:'accepted'});
  assert.equal(await cdp.evaluate('view.getState().executions.length'),0);
  await button('Run graph'); await settle('run',{ok:true});
  assert.match(await status(),/outcome unknown/);
  await button('Check run outcome'); await settle('reconcile',{status:'rejected'});
  await button('Run graph'); await settle('run',{status:'rejected',message:'Unsupported definition'});
  assert.match(await status(),/Run rejected.*Unsupported definition/);
  assert.equal(await cdp.evaluate('calls.run.length'),3);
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
