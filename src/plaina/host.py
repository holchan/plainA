"""Loopback HTTP transport for packaged assets and explicit Runtime operations."""

import argparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.resources import files
import re
import select
import signal
import socket
import threading
import time
from urllib.parse import parse_qs, urlsplit

from .api import ApiError, MAX_BYTES, decode, encode, validate_record
from .runtime import open_workspace
from .run_history import MAX_PAGE_SIZE, RunHistory
from .telemetry import Telemetry


ASSETS = {"/index.html": "text/html; charset=utf-8"}
for _name in ("components", "workbench", "canvas", "tabs", "inspector", "palette", "dashboard"):
    ASSETS[f"/{_name}.js"] = "text/javascript; charset=utf-8"
    ASSETS[f"/{_name}.css"] = "text/css; charset=utf-8"

REQUEST_TIMEOUT = 5
BODY_TIMEOUT = 10
ERROR_CLEANUP_TIMEOUT = 1
MAX_CONNECTIONS = 16
REJECTION_TIMEOUT = 1
MAX_TELEMETRY_QUERY = 4096


class _HTTPError(Exception):
    def __init__(self, status, code, message):
        self.status = status
        self.error = {"code": code, "message": message, "refs": [], "evidence": []}


def _status(error):
    code = error["code"]
    if code in ("conflict", "command_conflict", "child_conflict", "path_collision"):
        return 409
    if code in ("missing_reference", "capture_missing"):
        return 404
    return 413 if code == "size_limit" else 400


class WorkspaceServer(ThreadingHTTPServer):
    """Own the runtime, listening socket and bounded request threads.

    Call shutdown() from another thread before server_close() if serving there.
    server_close() drains handlers before releasing the workspace lock.
    """

    daemon_threads = False
    block_on_close = True
    allow_reuse_address = False

    def __init__(self, workspace, *, host="127.0.0.1", port=8000):
        if host != "127.0.0.1":
            raise ValueError("Only the numeric loopback address 127.0.0.1 is supported")
        if type(port) is not int or not 0 <= port <= 65535:
            raise ValueError("Port must be an integer in 0..65535")
        self._slots = threading.BoundedSemaphore(MAX_CONNECTIONS)
        self._rejection_slots = threading.BoundedSemaphore(MAX_CONNECTIONS)
        self._rejection_lock = threading.Lock()
        self._rejections = set()
        self._closing = threading.Event()
        self.runtime = None
        super().__init__((host, port), _Handler, bind_and_activate=False)
        try:
            self.server_bind()
            self.server_activate()
            self.runtime = open_workspace(workspace)
        except BaseException:
            self.server_close()
            raise

    @property
    def url(self):
        return f"http://127.0.0.1:{self.server_port}"

    def process_request(self, request, client_address):
        if not self._slots.acquire(blocking=False):
            # Rejected peers must never hold the listener or admitted slots.
            # Once cleanup capacity is full, close without promising a 503.
            with self._rejection_lock:
                if self._closing.is_set() or not self._rejection_slots.acquire(blocking=False):
                    self.shutdown_request(request)
                    return
                worker = threading.Thread(target=self._reject_request, args=(request,))
                self._rejections.add(worker)
                try:
                    worker.start()
                except BaseException:
                    self._rejections.remove(worker)
                    self._rejection_slots.release()
                    self.shutdown_request(request)
                    raise
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self._slots.release()
            raise

    def _reject_request(self, request):
        deadline = time.monotonic() + REJECTION_TIMEOUT
        try:
            request.settimeout(min(REQUEST_TIMEOUT, REJECTION_TIMEOUT))
            request.sendall(b"HTTP/1.0 503 Service Unavailable\r\n"
                            b"Content-Length: 0\r\nConnection: close\r\n\r\n")
            # Closing unread request bytes can discard the response on Windows.
            # Publish EOF and drain off the listener, with one overall deadline.
            request.shutdown(socket.SHUT_WR)
            remaining = MAX_BYTES
            while remaining and not self._closing.is_set():
                budget = deadline - time.monotonic()
                if budget <= 0:
                    break
                request.settimeout(min(0.05, budget))
                try:
                    chunk = request.recv(min(65536, remaining))
                except TimeoutError:
                    continue
                if not chunk:
                    break
                remaining -= len(chunk)
        except OSError:
            # A rejected request never reached the runtime; disconnect is final.
            pass
        finally:
            try:
                self.shutdown_request(request)
            finally:
                with self._rejection_lock:
                    self._rejections.discard(threading.current_thread())
                    self._rejection_slots.release()

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._slots.release()

    def shutdown(self):
        self._closing.set()
        super().shutdown()

    def server_close(self):
        self._closing.set()
        try:
            super().server_close()
        finally:
            with self._rejection_lock:
                workers = tuple(self._rejections)
            for worker in workers:
                worker.join()
            if self.runtime is not None:
                self.runtime.close()
                self.runtime = None


class _Handler(BaseHTTPRequestHandler):
    server_version = "plainA"
    sys_version = ""

    def setup(self):
        self.request.settimeout(REQUEST_TIMEOUT)
        super().setup()

    def log_message(self, *args):
        # URLs and runtime requests can contain private workspace values.
        pass

    def send_error(self, code, message=None, explain=None):
        self._send(code, encode({"error": {"code": "http_error",
            "message": self.responses.get(code, ("HTTP error",))[0], "refs": [], "evidence": []}}))

    def _send(self, status, data, content_type="application/json; charset=utf-8"):
        self.close_connection = True
        self.send_response(status)
        if status != 204:
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
        self.send_header("Connection", "close")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", "object-src 'none'; "
                         "base-uri 'none'; frame-ancestors 'none'")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)
        if status >= 400:
            # Closing a Windows socket with unread request bytes can discard the
            # error response via reset. Publish EOF, then drain bounded input.
            self.wfile.flush()
            try:
                self.connection.shutdown(socket.SHUT_WR)
                deadline = time.monotonic() + ERROR_CLEANUP_TIMEOUT
                remaining = MAX_BYTES
                while remaining and not self.server._closing.is_set():
                    budget = deadline - time.monotonic()
                    if budget <= 0:
                        break
                    self.connection.settimeout(min(0.05, budget))
                    try:
                        # Buffered bytes are already off the native socket. Use
                        # recv so a timeout does not poison the buffered reader.
                        chunk = self.connection.recv(min(65536, remaining))
                    except TimeoutError:
                        continue
                    if not chunk:
                        break
                    remaining -= len(chunk)
            except OSError:
                pass

    def _check_local(self):
        authorities = {f"127.0.0.1:{self.server.server_port}",
                       f"localhost:{self.server.server_port}"}
        if self.server.server_port == 80:
            authorities.update(("127.0.0.1", "localhost"))
        if self.headers.get_all("Host", []) not in [[host] for host in authorities]:
            raise _HTTPError(403, "forbidden_host", "Use this host's loopback URL")
        origins = self.headers.get_all("Origin", [])
        if origins and origins not in [[f"http://{host}"] for host in authorities]:
            raise _HTTPError(403, "forbidden_origin", "Cross-origin access is unavailable")
        if self.headers.get("Sec-Fetch-Site") == "cross-site":
            raise _HTTPError(403, "forbidden_origin", "Cross-site access is unavailable")

    def _body(self):
        if self.headers.get_all("Transfer-Encoding"):
            raise _HTTPError(400, "invalid_body", "Transfer-Encoding is unsupported")
        lengths = self.headers.get_all("Content-Length", [])
        if len(lengths) != 1 or not lengths[0].isascii() or not lengths[0].isdecimal():
            raise _HTTPError(400, "invalid_body", "One decimal Content-Length is required")
        if len(lengths[0]) > 10 or int(lengths[0]) > MAX_BYTES:
            raise _HTTPError(413, "size_limit", "Request body exceeds 1 MiB")
        if len(self.headers.get_all("Content-Type", [])) > 1:
            raise _HTTPError(400, "invalid_body", "Content-Type must not be repeated")
        if (len(self.headers.get_all("Content-Type", [])) != 1
                or self.headers.get_content_type() != "application/json"
                or self.headers.get_content_charset("utf-8") != "utf-8"):
            raise _HTTPError(415, "invalid_content_type", "Use application/json with UTF-8")
        data = self._read_body(int(lengths[0]))
        body = decode(data)
        if type(body) is not dict:
            raise _HTTPError(400, "invalid_command", "A JSON object is required")
        return body

    def _read_body(self, length):
        deadline = time.monotonic() + BODY_TIMEOUT
        idle_deadline = time.monotonic() + REQUEST_TIMEOUT
        data = bytearray()
        timeout = self.connection.gettimeout()
        self.connection.setblocking(False)
        readable = False
        try:
            while len(data) < length:
                now = time.monotonic()
                budget = min(deadline, idle_deadline) - now
                if self.server._closing.is_set() or budget <= 0:
                    raise TimeoutError
                # Consume header read-ahead too. read1 performs at most one raw
                # read, so continuous progress cannot hide the total deadline.
                # Nonblocking reads avoid poisoning rfile with a socket timeout.
                chunk = self.rfile.read1(length - len(data))
                if chunk:
                    now = time.monotonic()
                    if now >= deadline:
                        raise TimeoutError
                    data.extend(chunk)
                    idle_deadline = now + REQUEST_TIMEOUT
                    readable = False
                elif readable:
                    # With a single reader, empty input after socket readiness
                    # is peer EOF, rather than a nonblocking would-wait result.
                    raise _HTTPError(400, "invalid_body", "Request body ended before Content-Length")
                else:
                    readable = bool(select.select([self.connection], [], [], min(0.05, budget))[0])
        finally:
            # The acquisition budget ends here; execution and error cleanup
            # retain their own existing lifecycles and socket timeout.
            self.connection.settimeout(timeout)
        return bytes(data)

    def _snapshot(self, query):
        try:
            params = parse_qs(query, keep_blank_values=True, strict_parsing=True, max_num_fields=2)
        except ValueError:
            raise _HTTPError(400, "invalid_query", "Use cursor and limit query parameters") from None
        if set(params) - {"cursor", "limit"} or any(len(v) != 1 for v in params.values()):
            raise _HTTPError(400, "invalid_query", "Use one cursor and one limit at most")
        limit = params.get("limit", ["100"])[0]
        if not limit.isascii() or not limit.isdecimal() or len(limit) > 3 or not 1 <= int(limit) <= 100:
            raise _HTTPError(400, "invalid_query", "Snapshot limit must be 1..100")
        cursor = params.get("cursor", [None])[0]
        if cursor is not None and len(cursor) > 256:
            raise _HTTPError(400, "invalid_query", "Cursor is too long")
        runtime = self.server.runtime
        page = runtime.changes(cursor, int(limit))
        refs = {hint["ref"]["object"]: hint["ref"] for hint in page["changes"]}
        return {"workspace": runtime.workspace.id, **page,
                "more": len(page["changes"]) == int(limit),
                "snapshots": [runtime.inspect(ref) for ref in refs.values()]}

    def _telemetry(self, query):
        if len(query) > MAX_TELEMETRY_QUERY:
            raise _HTTPError(413, "size_limit", "Telemetry query exceeds 4096 encoded characters")
        if not query.isascii() or re.search(r"%(?![0-9a-fA-F]{2})", query):
            raise _HTTPError(400, "invalid_query", "Use UTF-8 URL-encoded query parameters")
        try:
            params = parse_qs(query, keep_blank_values=True, strict_parsing=True,
                              errors="strict", max_num_fields=4)
        except (ValueError, UnicodeError):
            raise _HTTPError(400, "invalid_query", "Use limit, status, target and cursor parameters") from None
        if set(params) - {"limit", "status", "target", "cursor"} or any(len(v) != 1 for v in params.values()):
            raise _HTTPError(400, "invalid_query", "Use each telemetry parameter at most once")
        selection = {key: values[0] for key, values in params.items()}
        limit = selection.get("limit", "100")
        if (not limit.isascii() or not limit.isdecimal() or len(limit) > 4
                or not 1 <= int(limit) <= MAX_PAGE_SIZE):
            raise _HTTPError(400, "invalid_query", "Telemetry limit must be 1..1000")
        selection["limit"] = int(limit)
        for key in ("target", "cursor"):
            if key in selection:
                try:
                    value = decode(selection[key].encode("utf-8"))
                except ApiError:
                    raise _HTTPError(400, "invalid_query", "Target and cursor must be strict JSON objects") from None
                if type(value) is not dict:
                    raise _HTTPError(400, "invalid_query", "Target and cursor must be JSON objects")
                selection[key] = value
        return Telemetry(RunHistory(self.server.runtime.workspace)).snapshot(**selection)

    def _route(self):
        self._check_local()
        try:
            url = urlsplit(self.path)
        except ValueError:
            raise _HTTPError(400, "invalid_path", "Malformed request path") from None
        if url.scheme or url.netloc or url.fragment or not self.path.startswith("/"):
            raise _HTTPError(400, "invalid_path", "Use a local absolute path")
        path = url.path
        runtime = self.server.runtime
        if self.command in ("GET", "HEAD"):
            if path == "/api/snapshot":
                return self._snapshot(url.query)
            if path == "/api/telemetry":
                return self._telemetry(url.query)
            if url.query:
                raise _HTTPError(400, "invalid_query", "This route accepts no query")
            if path == "/api/describe":
                return runtime.describe()
            if path == "/favicon.ico" and self.requestline.split()[1] == path:
                return 204, b"", None
            asset = "/index.html" if path == "/" else path
            if asset in ASSETS:
                try:
                    data = files("plaina").joinpath("web", asset[1:]).read_bytes()
                except (FileNotFoundError, IsADirectoryError):
                    raise _HTTPError(503, "missing_asset", "Required packaged browser asset is missing") from None
                return 200, data, ASSETS[asset]
        elif self.command == "POST" and not url.query:
            if path not in ("/api/command", "/api/inspect", "/api/read", "/api/evaluate"):
                raise _HTTPError(404, "not_found", "Unknown endpoint")
            body = self._body()
            if path == "/api/command":
                return runtime.invoke(body)
            if path == "/api/inspect":
                validate_record("Ref", body)
                return runtime.inspect(body)
            if path == "/api/read":
                return runtime.read(body)
            if set(body) != {"port", "frame"}:
                raise _HTTPError(400, "invalid_command", "Evaluate requires port and frame")
            validate_record("PortRef", body["port"])
            if body["frame"] is not None:
                validate_record("Ref", body["frame"])
            return runtime.evaluate(body["port"], body["frame"])
        raise _HTTPError(404, "not_found", "Unknown endpoint")

    def _handle(self):
        try:
            result = self._route()
            if isinstance(result, tuple):
                status, data, content_type = result
            else:
                status = _status(result["error"]) if result.get("error") else 200
                data, content_type = encode(result), "application/json; charset=utf-8"
        except _HTTPError as error:
            status, data = error.status, encode({"error": error.error})
            content_type = "application/json; charset=utf-8"
        except ApiError as error:
            status, data = _status(error.error), encode({"error": error.error})
            content_type = "application/json; charset=utf-8"
        except TimeoutError:
            status, data = 408, encode({"error": {"code": "request_timeout",
                "message": "Request body timed out", "refs": [], "evidence": []}})
            content_type = "application/json; charset=utf-8"
        except Exception:
            status, data = 500, encode({"error": {"code": "internal_error", "refs": [], "evidence": [],
                "message": "Request failed; outcome may be unknown. Inspect before retrying."}})
            content_type = "application/json; charset=utf-8"
        try:
            self._send(status, data, content_type)
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            # A disconnected caller must reconcile; never retry its command here.
            pass

    do_GET = _handle
    do_HEAD = _handle
    do_POST = _handle


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("workspace", help="Workspace directory to open or create")
    parser.add_argument("--host", choices=("127.0.0.1",), default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000, help="TCP port (0 selects an ephemeral port)")
    args = parser.parse_args(argv)
    if not 0 <= args.port <= 65535:
        parser.error("--port must be in 0..65535")

    def interrupt(signum, frame):
        raise KeyboardInterrupt

    previous = signal.signal(signal.SIGTERM, interrupt)
    try:
        with WorkspaceServer(args.workspace, host=args.host, port=args.port) as server:
            print(server.url + "/", flush=True)
            server.serve_forever()
    except KeyboardInterrupt:
        return 0
    except (ApiError, OSError):
        parser.exit(1, "Cannot open workspace host; check ownership, permissions and port availability.\n")
    finally:
        signal.signal(signal.SIGTERM, previous)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
