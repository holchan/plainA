"""Save two text observations per reply, then compare two replies on loopback."""

import argparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.resources import files
import json
from pathlib import Path
import sqlite3
import sys
from uuid import uuid4

from plaina.api import ApiError, decode
from plaina.runtime import open_workspace
from plaina.saved_reply import read_reply, resolve_choice, retain_reply
from plaina.sources import SourceError


def save_reply(store, caption, paths):
    identity = uuid4().hex
    owner = {"workspace": store.workspace, "object": identity}
    choices = []
    for label, path in zip(("A", "B"), paths, strict=True):
        file = store.handle("file.reference", {"owner": owner, "path": str(path.resolve())},
                            operation_id=f"{identity}-{label}")["file"]
        capture = store.read({"kind": "file_current", "file": file})["value"]["value"]
        text = store.read({"kind": "capture", "capture": capture})["value"]["value"]
        choices.append({"label": label, "text": text[:80].partition("\n")[0].rstrip(),
                        "capture": capture})
    return retain_reply(store, {"reply_id": identity, "caption": caption, "choices": choices})


PAGE = b'''<!doctype html>
<html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width">
<title>Saved readings</title><link rel="icon" href="data:,"><link rel="stylesheet" href="/saved-reply.css">
<style>
body { margin: auto; max-width: 54rem; padding: 1rem; font: 1rem/1.45 system-ui;
       background: #f4f7fa; color: #17212e }
h1 { font-size: 1.35rem; margin: 0 }
section { position: sticky; top: 0; z-index: 1; padding: .75rem; background: #143b59;
          box-sizing: border-box; max-height: 30vh; overflow: auto;
          color: white; border-radius: .5rem; overflow-wrap: anywhere }
section strong span { display: inline-block; max-width: 50%; vertical-align: bottom;
                      white-space: nowrap; overflow: hidden; text-overflow: ellipsis }
pre { font: inherit; white-space: pre-wrap; margin: 0 }
section pre { max-height: 15vh; overflow: auto }
main { display: grid; grid-template-columns: repeat(auto-fit, minmax(min(22rem,100%),1fr));
       gap: 1rem; margin-top: 1rem; align-items: start }
main .plaina-saved-reply + .plaina-saved-reply { margin: 0 }
article[aria-current] { outline: 3px solid #126897 }
article[aria-current] button[aria-pressed=true] { background: #126897; color: white }
main .plaina-saved-reply li { display: grid; grid-template-columns: auto 1fr auto; align-items: center;
                              gap: .6rem; padding: .35rem .6rem }
main .plaina-saved-reply pre { margin: 0 }
button, summary { scroll-margin-top: 32vh; scroll-margin-bottom: 1rem }
</style>
<h1>Saved readings</h1>
<p>Pressed buttons remember each reply's last choice. The outline marks the reading in focus.</p>
<section id="reading" role="status" aria-atomic="true"><strong>Choose a reading to reopen it.</strong><pre></pre></section>
<main></main><script type="module" src="/compare.js"></script></html>'''

COMPARE = b'''
import { createSavedReplyView } from './saved-reply.js';

const title = document.querySelector('section strong');
const body = document.querySelector('section pre');
const main = document.querySelector('main');
let current;
function keepCurrentVisible() {
  requestAnimationFrame(() => {
    document.querySelector('article[aria-current=true] button[aria-pressed=true]')?.scrollIntoView({block: 'nearest'});
  });
}
new ResizeObserver(keepCurrentVisible).observe(main);
const replies = await fetch('/replies').then(response => response.json()).catch(error => {
  title.textContent = 'Cannot load saved replies. Check the host and reload.';
  throw error;
});
for (const [index, reply] of replies.entries()) {
  if (reply === null) {
    const card = document.createElement('article');
    const message = `Reply ${index + 1} unavailable`;
    card.className = 'plaina-saved-reply';
    card.setAttribute('aria-label', message);
    card.textContent = message + '. Check the workspace and reopen with a readable, captioned reply.';
    main.append(card);
    continue;
  }
  const view = createSavedReplyView({reply, async onSelect(selection) {
    current = selection;
    document.querySelector('article[aria-current]')?.removeAttribute('aria-current');
    const caption = document.createElement('span');
    caption.textContent = caption.title = reply.caption;
    const choice = ' / ' + selection.label;
    title.replaceChildren('Opening ', caption, choice);
    body.textContent = '';
    try {
      const response = await fetch('/choose/' + index, {
        method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(selection),
      });
      if (!response.ok) throw Error('Observation unavailable');
      const observation = await response.json();
      if (current !== selection) return;
      body.textContent = observation.value.value;
      body.scrollTop = 0;
      title.replaceChildren('In focus: ', caption, choice);
      view.element.setAttribute('aria-current', 'true');
      keepCurrentVisible();
    } catch (error) {
      if (current === selection) title.replaceChildren(caption, choice + ' unavailable. Check the workspace and reload.');
      throw error;
    }
  }});
  view.element.querySelector('details').open = true;
  for (const button of view.element.querySelectorAll('button')) button.setAttribute('aria-controls', 'reading');
  view.element.querySelector('[role=status]').setAttribute('aria-label', 'Choice in this reply');
  main.append(view.element);
}
'''


METADATA_ERRORS = (ValueError, TypeError, KeyError, RecursionError, sqlite3.OperationalError)


def metadata_diagnostic(error):
    if isinstance(error, sqlite3.OperationalError):
        if not str(error).startswith("Could not decode to UTF-8 column "):
            raise error
        return "retained metadata is not valid UTF-8"
    return f"{type(error).__name__} reading retained metadata"


def comparison(store, references):
    web = files("plaina").joinpath("web")
    replies = []
    routes = {}
    unavailable = {}
    for index, ref in enumerate(references):
        path = f"/choose/{index}"
        detail = ""
        try:
            reply = read_reply(store, ref)
            observation = store.read({"kind": "capture", "capture": ref})
            store.verify_capture_text(ref, observation["value"]["value"])
        except (ApiError, SourceError) as error:
            reason = error.error["code"]
        except METADATA_ERRORS as error:
            reason = "integrity_error"
            detail = f" ({metadata_diagnostic(error)})"
        else:
            if reply["caption"].strip():
                replies.append(reply)
                routes[path] = ref
                continue
            reason = "missing_caption"
        print(f"Reply {index + 1} unavailable: {reason}{detail}", file=sys.stderr)
        replies.append(None)
        unavailable[path] = reason
    assets = {
        "/": ("text/html", PAGE),
        "/compare.js": ("text/javascript", COMPARE),
        "/saved-reply.js": ("text/javascript", web.joinpath("saved-reply.js").read_bytes()),
        "/saved-reply.css": ("text/css", web.joinpath("saved-reply.css").read_bytes()),
        "/replies": ("application/json", json.dumps(replies).encode()),
    }

    class Comparison(BaseHTTPRequestHandler):
        timeout = 5

        def respond(self, mime, data):
            self.send_response(200)
            self.send_header("Content-Type", mime + "; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Security-Policy", "default-src 'self'; style-src 'self' 'unsafe-inline'; "
                             "img-src data:; frame-ancestors 'none'")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            if self.headers.get("Host") != authority or self.path not in assets:
                return self.send_error(404)
            self.respond(*assets[self.path])

        def do_POST(self):
            if self.headers.get("Host") != authority or self.headers.get("Origin") != "http://" + authority:
                return self.send_error(403)
            if self.path in unavailable:
                return self.send_error(404, unavailable[self.path])
            if self.path not in routes:
                return self.send_error(404)
            size = self.headers.get("Content-Length", "")
            if (self.headers.get_content_type() != "application/json" or "Transfer-Encoding" in self.headers
                    or len(self.headers.get_all("Content-Length", [])) != 1
                    or not size.isdecimal() or len(size) > 4 or not 0 < int(size) <= 4096):
                return self.send_error(400)
            data = self.rfile.read(int(size))
            if len(data) != int(size):
                return self.send_error(400)
            try:
                selection = decode(data)
                observation = resolve_choice(store, routes[self.path], selection)
                source, = observation["sources"]
                store.verify_capture_text(source["ref"], observation["value"]["value"])
            except ApiError as error:
                return self.send_error(400, error.error["code"])
            except SourceError as error:
                return self.send_error(404, error.error["code"])
            except METADATA_ERRORS as error:
                self.log_error("%s: %s", self.path, metadata_diagnostic(error))
                return self.send_error(404, "integrity_error")
            self.respond("application/json", json.dumps(observation).encode())

    server = ThreadingHTTPServer(("127.0.0.1", 0), Comparison)
    authority = f"127.0.0.1:{server.server_port}"
    return server


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("workspace", type=Path)
    commands = parser.add_subparsers(dest="command", required=True)
    save = commands.add_parser("save")
    save.add_argument("caption")
    save.add_argument("files", nargs=2, type=Path)
    commands.add_parser("open").add_argument("replies", nargs=2)
    args = parser.parse_args()
    if args.command == "save" and not args.caption.strip():
        parser.error("Give this reply a visible caption")
    with open_workspace(args.workspace) as runtime:
        store = runtime.sources
        if args.command == "save":
            print(save_reply(store, args.caption, args.files)["object"])
            return
        references = [{"workspace": store.workspace, "object": key} for key in args.replies]
        with comparison(store, references) as server:
            print(f"http://127.0.0.1:{server.server_port}/", flush=True)
            server.serve_forever()


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
    except (ApiError, SourceError) as error:
        raise SystemExit(error.error["code"] + ": " + error.error["message"]) from None
