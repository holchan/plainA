"""Reopen real replies with the installed example and drive Chrome through CDP."""

from contextlib import closing, contextmanager
from hashlib import sha256
import json
import os
from pathlib import Path
import queue
import shutil
import sqlite3
import subprocess
import threading
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import pytest

from test_package import installed_package, run


FLAGS = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
EARLY = "Room B\nEast probe: 20.0 C\n" + "09:00 20.0 C\n" * 100
LATE = "Room B\nWest probe: 20.3 C\n" + "10:00 20.3 C\n" * 100


def save_fragment(installed_package, tmp_path, earlier="Earlier"):
    python, _, extracted, _ = installed_package
    command = [str(python), "-I", "-B", str(extracted / "examples/reopen_observation.py"), "work"]
    replies = []
    for caption, text in ((earlier, EARLY), ("Later", LATE)):
        (tmp_path / "a.txt").write_bytes(f"Room A\n{caption} control".encode())
        (tmp_path / "b.txt").write_bytes(text.encode())
        replies.append(run(*command, "save", caption, "a.txt", "b.txt", cwd=tmp_path).strip())
    (tmp_path / "b.txt").write_bytes(b"Room B\nCurrent probe: 99 C")
    (tmp_path / "a.txt").unlink()
    return command + ["open", *replies]


@contextmanager
def serving(command, folder):
    launcher = """
import _thread, runpy, sys, threading
def stop_on_eof():
    sys.stdin.read()
    _thread.interrupt_main()
threading.Thread(target=stop_on_eof, daemon=True).start()
sys.argv.pop(0)
runpy.run_path(sys.argv[0], run_name='__main__')
"""
    with subprocess.Popen(command[:3] + ["-c", launcher] + command[3:], cwd=folder,
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, creationflags=FLAGS) as host:
        try:
            lines = queue.Queue()
            threading.Thread(target=lambda: lines.put(host.stdout.readline()), daemon=True).start()
            url = lines.get(timeout=15).strip()
            assert url.startswith("http://127.0.0.1:") and url.endswith("/")
            yield url
        finally:
            host.stdin.close()
            try:
                assert host.wait(timeout=10) == 0
            except subprocess.TimeoutExpired:
                host.kill()
                raise


def choose(url, reply_id, slot=0):
    payload = json.dumps({"reply_id": reply_id, "label": "B"}).encode()
    request = Request(url + f"choose/{slot}", payload, {"Origin": url[:-1], "Content-Type": "application/json"})
    with urlopen(request, timeout=5) as response:
        return json.load(response)


def test_exact_enclosing_reply_after_restart(installed_package, tmp_path):
    fragment = save_fragment(installed_package, tmp_path)
    with serving(fragment, tmp_path) as url:
        with urlopen(url + "replies", timeout=5) as response:
            older, newer = json.load(response)
        assert older["choices"][1]["text"] == newer["choices"][1]["text"] == "Room B"
        with pytest.raises(HTTPError) as wrong:
            choose(url, newer["reply_id"])
        with closing(wrong.value):
            assert (wrong.value.code, wrong.value.reason) == (400, "invalid_selection")
        observation = choose(url, older["reply_id"])
        assert observation["value"]["value"] == EARLY
        source, = observation["sources"]
        assert source["ref"] == older["choices"][1]["capture"]
        assert source["sha256"] == sha256(EARLY.encode()).hexdigest()
    (tmp_path / "b.txt").unlink()
    with serving(fragment, tmp_path) as url:
        assert choose(url, older["reply_id"]) == observation


UNAVAILABLE = {
    "missing-reply": (0, "capture_missing"),
    "reply-offset": (0, "invalid_selection"),
    "damaged-selection": (1, "integrity_error"),
    "undecodable-reply": (0, "integrity_error"),
    "empty-caption": (0, "missing_caption"),
}


BAD_SELECTIONS = {
    "damaged-selection": "{",
    "reply-offset": None,
    "undecodable-reply": b"\xff",
    "undecodable-choice": b"\xff",
    "bad-offset": json.dumps({"start": -11, "end": len(EARLY)}),
}


@pytest.mark.parametrize("scenario", ["ordinary", "short-window", "late-failure", "long-caption", "missing-choice",
                                      "bad-offset", "undecodable-choice", *UNAVAILABLE])
def test_browser_focus_and_unavailable_capture(installed_package, tmp_path, scenario):
    fragment = save_fragment(installed_package, tmp_path, "W" * 1024 if scenario == "long-caption" else "Earlier")
    folder = tmp_path
    if scenario == "empty-caption":
        fragment[-2] = run(fragment[0], "-I", "-B", "-c", """
import sys
from plaina.runtime import open_workspace
from plaina.saved_reply import read_reply, retain_reply
with open_workspace('work') as runtime:
    store = runtime.sources
    reply = read_reply(store, {'workspace': store.workspace, 'object': sys.argv[1]})
    reply.update(caption='', reply_id='uncaptioned')
    print(retain_reply(store, reply)['object'])
""", fragment[-2], cwd=tmp_path).strip()
    if scenario in ("missing-choice", "late-failure", "missing-reply") or scenario in BAD_SELECTIONS:
        folder = tmp_path / "damaged"
        shutil.copytree(tmp_path / "work", folder / "work")
        database = folder / "work/.plaina/workspace.sqlite3"
        with closing(sqlite3.connect(database)) as connection, connection:
            digest = sha256(EARLY.encode()).hexdigest()
            if scenario in BAD_SELECTIONS:
                if scenario in UNAVAILABLE:
                    capture = fragment[-2:][UNAVAILABLE[scenario][0]]
                else:
                    capture, = connection.execute("SELECT id FROM source_captures WHERE digest=?", (digest,)).fetchone()
                selection = BAD_SELECTIONS[scenario]
                if scenario == "reply-offset":
                    length, = connection.execute(
                        "SELECT length(body) FROM source_bodies WHERE digest="
                        "(SELECT digest FROM source_captures WHERE id=?)", (capture,)).fetchone()
                    selection = json.dumps({"start": -length, "end": length})
                connection.execute("DROP TRIGGER source_captures_no_update")
                changed = connection.execute("UPDATE source_captures SET selection=CAST(? AS TEXT) WHERE id=?",
                                             (selection, capture))
            else:
                if scenario == "missing-reply":
                    digest, = connection.execute("SELECT digest FROM source_captures WHERE id=?", (fragment[-2],)).fetchone()
                connection.execute("DROP TRIGGER source_bodies_no_delete")
                changed = connection.execute("DELETE FROM source_bodies WHERE digest=?", (digest,))
            assert changed.rowcount == 1
    chrome = os.environ.get("PLAINA_BROWSER") or next((path for path in (
        "C:/Program Files/Google/Chrome/Application/chrome.exe", "/usr/bin/chromium", "/usr/bin/google-chrome",
        "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    ) if Path(path).is_file()), None)
    assert chrome, "Install Chrome or point PLAINA_BROWSER at the executable"
    with serving(fragment, folder) as url, subprocess.Popen([
        chrome, "--headless=new", "--no-first-run", "--no-default-browser-check", "--disable-background-networking",
        "--remote-debugging-port=0", f"--user-data-dir={tmp_path / 'profile'}", "about:blank",
    ], cwd=tmp_path, creationflags=FLAGS) as browser:
        try:
            print("Chrome evidence:", tmp_path, flush=True)
            slot = -1
            if scenario in UNAVAILABLE:
                slot, reason = UNAVAILABLE[scenario]
                with urlopen(url + "replies", timeout=5) as response:
                    replies = json.load(response)
                assert replies[slot] is None
                with pytest.raises(HTTPError) as wrong:
                    choose(url, replies[1 - slot]["reply_id"], slot)
                with closing(wrong.value):
                    assert (wrong.value.code, wrong.value.reason) == (404, reason)
            subprocess.run(["node", "--input-type=module", "-", url, scenario, str(slot)], input=JOURNEY,
                           text=True, cwd=tmp_path, timeout=60, check=True, creationflags=FLAGS)
            assert browser.wait(timeout=10) == 0
        finally:
            if browser.poll() is None:
                browser.terminate()
                browser.wait(timeout=10)


JOURNEY = r"""
import assert from 'node:assert/strict';
import {once} from 'node:events';
import {existsSync, readFileSync, writeFileSync} from 'node:fs';
import {setTimeout as delay} from 'node:timers/promises';

const [url, scenario, failedSlot] = process.argv.slice(2);
async function until(check) {
  const end = Date.now() + 8000;
  while (Date.now() < end) {
    if (await check()) return;
    await delay(25);
  }
  throw Error('Timed out: ' + check);
}
const portFile = 'profile/DevToolsActivePort';
await until(() => existsSync(portFile) && parseInt(readFileSync(portFile, 'utf8')) > 0);
const port = parseInt(readFileSync(portFile, 'utf8'));
const pages = await (await fetch(`http://127.0.0.1:${port}/json/list`)).json();
const socket = new WebSocket(pages.find(page => page.type === 'page').webSocketDebuggerUrl);
await once(socket, 'open');
let serial = 0, held;
const pending = new Map(), posts = [], responses = [];
socket.onmessage = event => {
  const {id, method, params, result, error} = JSON.parse(event.data);
  if (method === 'Network.requestWillBeSent' && params.request.method === 'POST') posts.push(params.request);
  if (method === 'Network.responseReceived' && params.response.url.startsWith(url + 'choose/')) {
    responses.push(params.response.status);
  }
  if (method === 'Fetch.requestPaused') held = params;
  if (id) {
    const {resolve, reject} = pending.get(id);
    pending.delete(id);
    if (error) reject(Error(error.message)); else resolve(result);
  }
};
function call(method, params = {}) {
  const id = ++serial;
  return new Promise((resolve, reject) => {
    pending.set(id, {resolve, reject});
    socket.send(JSON.stringify({id, method, params}));
  });
}
async function evaluate(expression) {
  const response = await call('Runtime.evaluate', {expression, returnByValue:true});
  assert.equal(response.exceptionDetails, undefined, JSON.stringify(response.exceptionDetails));
  return response.result.value;
}
const replies = await (await fetch(url + 'replies')).json();
const unavailable = Number(failedSlot);
assert.deepEqual(replies.map(reply => reply === null), [0, 1].map(index => index === unavailable));
const geometry = [];
async function click(index, label) {
  const count = posts.length;
  const button = `document.querySelectorAll('article')[${index}].querySelectorAll('button')[${label === 'A' ? 0 : 1}]`;
  const bounds = await evaluate(`(() => {
    const button = ${button};
    if (${!['short-window', 'late-failure'].includes(scenario)}) button.scrollIntoView({block:'center'});
    const {x,y,width,height} = button.getBoundingClientRect();
    return {x:x+width/2,y:y+height/2,width,height,hit:[2,height/2,height-2].every(offset =>
      document.elementFromPoint(x+width/2,y+offset) === button)};
  })()`);
  assert.ok(bounds.hit && bounds.height >= 44 && bounds.width >= 44, JSON.stringify(bounds));
  geometry.push({index,label,...bounds});
  for (const type of ['mousePressed','mouseReleased']) {
    await call('Input.dispatchMouseEvent', {type, x:bounds.x, y:bounds.y, button:'left', clickCount:1});
  }
  await until(() => posts.length === count+1);
  const request = posts.at(-1);
  assert.equal(request.url, url + 'choose/' + index);
  assert.deepEqual(JSON.parse(request.postData), {reply_id:replies[index].reply_id, label});
  assert.ok(Buffer.byteLength(request.postData) < 80);
}
async function check(width, step, index, label, history, text) {
  await until(() => evaluate(`!document.querySelectorAll('article')[${index}].querySelector('button:disabled')`));
  await call('Runtime.evaluate', {expression:'new Promise(resolve => requestAnimationFrame(() => resolve(true)))',
                                  awaitPromise:true});
  const state = await evaluate(`(() => {
    const cards = [...document.querySelectorAll('article')];
    const result = document.querySelector('section[role=status]');
    const rect = result.getBoundingClientRect();
    const current = document.querySelector('article[aria-current=true] button[aria-pressed=true]');
    const target = current.getBoundingClientRect();
    return {titles:cards.map(card => card.getAttribute('aria-label')),
      focused:cards.map(card => card.getAttribute('aria-current')),
      pressed:cards.map(card => [...card.querySelectorAll('button[aria-pressed=true]')].map(b => b.innerText)),
      linked:current.getAttribute('aria-controls') === result.id,
      targetTop:target.top, targetBottom:target.bottom,
      targetVisible:target.top >= rect.bottom && target.bottom <= innerHeight &&
        [2,target.height/2,target.height-2].every(offset =>
          document.elementFromPoint(target.x + target.width/2, target.y + offset) === current),
      result:result.querySelector('strong').innerText, evidence:result.querySelector('pre').innerText,
      paneHeight:rect.height, evidenceTop:result.querySelector('pre').getBoundingClientRect().top - rect.top,
      visible:rect.top >= 0 && rect.bottom <= innerHeight && result.contains(document.elementFromPoint(rect.left+15,rect.top+15)),
      overflow:document.documentElement.scrollWidth > innerWidth, panes:document.querySelectorAll('section').length};
  })()`);
  const titles = [scenario === 'long-caption' ? 'W'.repeat(1024) : 'Earlier', 'Later'];
  if (unavailable !== -1) titles[unavailable] = `Reply ${unavailable + 1} unavailable`;
  assert.deepEqual(state.titles, titles);
  assert.deepEqual(state.focused, [0,1].map(slot => slot === index ? 'true' : null));
  assert.deepEqual(state.pressed, history.map(choice => choice ? ['Choose ' + choice] : []));
  assert.equal(state.result, `In focus: ${state.titles[index]} / ${label}`);
  assert.equal(state.evidence, text);
  assert.ok(state.evidenceTop + 44 <= state.paneHeight, 'Reading hidden below the heading');
  assert.ok(state.visible && !state.overflow && state.panes === 1);
  assert.ok(state.linked && state.targetVisible,
    `${width} / ${step}: focused control obscured or unlinked at ${state.targetTop}..${state.targetBottom}`);
  geometry.at(-1).settled = {top:state.targetTop, bottom:state.targetBottom, hit:state.targetVisible};
  const image = await call('Page.captureScreenshot');
  writeFileSync(`${width}-${step}.png`, Buffer.from(image.data, 'base64'));
}
const early = 'Room B\nEast probe: 20.0 C\n' + '09:00 20.0 C\n'.repeat(100);
const late = 'Room B\nWest probe: 20.3 C\n' + '10:00 20.3 C\n'.repeat(100);
await call('Network.enable');
for (const width of scenario === 'ordinary' ? [1200,430] : [430]) {
  const short = ['short-window', 'late-failure'].includes(scenario);
  await call('Emulation.setDeviceMetricsOverride', {width,height:short ? 720 : 900,deviceScaleFactor:1,mobile:short});
  await call('Page.navigate', {url});
  const buttons = unavailable === -1 ? 4 : 2;
  await until(() => evaluate(`document.querySelectorAll('article button').length === ${buttons} && !document.querySelector('[aria-current]')`));
  if (unavailable !== -1) {
    const card = `document.querySelectorAll('article')[${unavailable}]`;
    assert.ok(await evaluate(`!${card}.querySelector('button')`));
    assert.match(await evaluate(`${card}.innerText`), new RegExp(`Reply ${unavailable + 1} unavailable.*reopen`));
    const survivor = 1 - unavailable;
    await click(survivor, 'B');
    await check(width, 'survivor', survivor, 'B', survivor ? [null,'B'] : ['B',null], survivor ? late : early);
    break;
  }
  if (scenario === 'late-failure') {
    assert.equal(await evaluate('scrollY'), 0);
    await call('Fetch.enable', {patterns:[{urlPattern:url + 'choose/0', requestStage:'Response'}]});
    await click(0, 'B');
    await until(() => held);
    assert.equal(held.responseStatusCode, 404);
    await click(1, 'B');
    await until(() => evaluate(`document.querySelector('section pre').textContent.includes('West probe')`));
    await call('Fetch.continueResponse', {requestId:held.requestId});
    await until(() => evaluate(`document.querySelector('article [role=status]').textContent.includes('not confirmed')`));
    await call('Runtime.evaluate', {expression:`new Promise(resolve => {
      let frames = 0;
      function settle() { if (++frames === 35) resolve(true); else requestAnimationFrame(settle); }
      requestAnimationFrame(settle);
    })`, awaitPromise:true});
    await check(width, 'late-404', 1, 'B', [null,'B'], late);
    assert.deepEqual(responses, [200,404]);
    await call('Fetch.disable');
    break;
  }
  const corrupt = ['bad-offset', 'undecodable-choice'].includes(scenario);
  if (short || corrupt) {
    assert.equal(await evaluate('scrollY'), 0);
    await click(1, 'B');
    await check(width, 'lower-first', 1, 'B', [null,'B'], late);
    if (short) break;
  }
  await click(0, 'B');
  if (scenario === 'missing-choice' || corrupt) {
    await until(() => responses.length === posts.length);
    assert.equal(responses.at(-1), 404);
    await until(() => evaluate(`document.querySelector('section').innerText.includes('Earlier / B unavailable')`));
    assert.ok(await evaluate(`!document.querySelector('[aria-current]') && !document.querySelector('section pre').textContent`));
    assert.deepEqual(await evaluate(`[...document.querySelectorAll('article')].map(card =>
      card.querySelector('[aria-pressed=true]')?.innerText ?? null)`), [null, corrupt ? 'Choose B' : null]);
    writeFileSync('missing.png', Buffer.from((await call('Page.captureScreenshot')).data, 'base64'));
    await click(1, 'B');
    await until(() => evaluate(`document.querySelector('section pre').textContent.includes('West probe')`));
    break;
  }
  await check(width, 1, 0, 'B', ['B',null], early);
  await click(1, 'B');
  await check(width, 2, 1, 'B', ['B','B'], late);
  if (scenario === 'long-caption') break;
  await click(1, 'A');
  await check(width, 3, 1, 'A', ['B','A'], 'Room A\nLater control');
  await click(0, 'B');
  await check(width, 4, 0, 'B', ['B','A'], early);
  held = null;
  await call('Fetch.enable', {patterns:[{urlPattern:url + 'choose/0', requestStage:'Response'}]});
  await click(0, 'A');
  await until(() => held);
  assert.equal(held.responseStatusCode, 200);
  await click(1, 'B');
  await until(() => evaluate(`document.querySelector('section pre').textContent.includes('West probe')`));
  await call('Fetch.continueResponse', {requestId:held.requestId});
  await check(width, 'delayed', 1, 'B', ['A','B'], late);
  await call('Fetch.disable');
}
assert.equal(posts.length, unavailable !== -1 ? 1 : {
  ordinary:12, 'short-window':1, 'late-failure':2, 'missing-choice':2, 'long-caption':2, 'bad-offset':3, 'undecodable-choice':3,
}[scenario]);
writeFileSync('geometry.json', JSON.stringify(geometry));
console.log('Hits:', geometry.length, 'POST bytes:', Buffer.byteLength(posts[0].postData), 'source bytes:', Buffer.byteLength(early));
await call('Browser.close');
socket.close();
"""
