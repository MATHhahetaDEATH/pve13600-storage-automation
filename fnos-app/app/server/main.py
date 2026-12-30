#!/usr/bin/env python3
"""Minimal fnOS native service for PVE Storage Lab.

Serves the storage simulation and JSON health endpoint over a Unix domain
socket, using the fnOS unified gateway model. Standard library only.

Target runtime: Python 3.11.
"""

import argparse
import io
import json
import math
import os
import re
import signal
import socket
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote

from socket_state import remove_inactive_socket, remove_stage, socket_identity, stage_identity, write_record
from storage import simulation_planner
from storage_api import MAX_REQUEST_BYTES, MODE, PREVIEW_PATH, STATUS_PATH, preview_from_json

APP_NAME = os.environ.get("TRIM_APPNAME", "pvestorage-lab")
APP_VERSION = os.environ.get("TRIM_APPVER", "1.1.0")
GATEWAY_PREFIX = "/app/" + APP_NAME

CONTENT_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".htm": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".mjs": "application/javascript; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".svg": "image/svg+xml",
    ".ico": "image/x-icon",
    ".txt": "text/plain; charset=utf-8",
}


class UnixHTTPServer(ThreadingHTTPServer):
    address_family = socket.AF_UNIX
    daemon_threads = True
    max_connections = 16
    request_queue_size = max_connections

    def __init__(self, *args, **kwargs):
        self._slots = threading.BoundedSemaphore(self.max_connections)
        super().__init__(*args, **kwargs)

    def server_bind(self):
        self.socket.bind(self.server_address)
        self.server_name = "localhost"
        self.server_port = 0

    def process_request(self, request, client_address):
        # Refuse excess sockets without waiting or adding work in the accept loop.
        if not self._slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self._slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._slots.release()


class HeaderReader(io.BufferedReader):
    """Keep the stdlib HTTP parser with a total deadline on its line reads."""

    def __init__(self, stream, connection, idle_timeout):
        super().__init__(stream)
        self.connection = connection
        self.idle_timeout = idle_timeout
        self.deadline = None

    def readline(self, size=-1):
        if self.deadline is None:
            return super().readline(size)

        line = bytearray()
        while size < 0 or len(line) < size:
            remaining = self.deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("HTTP request headers timed out")
            self.connection.settimeout(min(self.idle_timeout, remaining))
            pending = self.peek()
            if not pending:
                break
            end = len(pending) if size < 0 else min(len(pending), size - len(line))
            newline = pending.find(b"\n", 0, end)
            line.extend(self.read(end if newline < 0 else newline + 1))
            if newline >= 0:
                break
        return bytes(line)


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "PVEStorageLab/1.1"
    rbufsize = 0
    timeout = 3.0
    header_timeout = 5.0

    def setup(self):
        super().setup()
        self.rfile = HeaderReader(self.rfile, self.connection, self.timeout)

    def handle_one_request(self):
        self.rfile.deadline = time.monotonic() + self.header_timeout
        try:
            super().handle_one_request()
        except ConnectionError:
            self.close_connection = True
        finally:
            self.rfile.deadline = None
            self.connection.settimeout(self.timeout)

    def parse_request(self):
        try:
            return super().parse_request()
        finally:
            self.rfile.deadline = None
            self.connection.settimeout(self.timeout)

    def version_string(self):
        # Do not expose the underlying Python version in the Server header.
        return self.server_version

    def log_message(self, fmt, *args):
        # Unix sockets have no meaningful client address; log without it.
        sys.stderr.write("%s - unix - %s\n" % (self.__class__.__name__, fmt % args))

    # -- routing ---------------------------------------------------------
    def do_GET(self):
        self._route()

    def do_HEAD(self):
        self._route()

    def do_POST(self):
        self.close_connection = True
        self._route()

    def _route(self):
        path, delimiter, query = self.path.partition("?")
        if (not path.startswith("/") or "#" in self.path
                or any(not 33 <= ord(char) <= 126 for char in self.path)
                or re.search(r"%(?![0-9a-fA-F]{2})", self.path)):
            self._send_error(400)
            return
        try:
            target = unquote(path, errors="strict")
        except UnicodeDecodeError:
            self._send_error(400)
            return
        if any(ord(char) < 32 or ord(char) == 127 for char in target):
            self._send_error(400)
            return

        normalized = self._strip_gateway_prefix(target)
        if normalized in (STATUS_PATH, PREVIEW_PATH):
            self._storage_route(normalized)
            return
        if self.command == "POST":
            self._send_error(404)
            return

        # Keep relative asset URLs stable regardless of trailing slash by
        # redirecting the bare gateway path to its trailing-slash form.
        if target == GATEWAY_PREFIX:
            self._send_redirect(GATEWAY_PREFIX + "/" + delimiter + query)
            return

        if normalized == "/healthz":
            self._send_json(200, {
                "status": "ok",
                "app": APP_NAME,
                "version": APP_VERSION,
            })
            return

        if normalized in ("/", ""):
            normalized = "/index.html"
        self._serve_static(normalized)

    def _storage_route(self, path):
        if path == STATUS_PATH and self.command in ("GET", "HEAD"):
            self._send_json(200, {"mode": MODE, "targets": self.server.storage.statuses()})
            return
        if path == PREVIEW_PATH and self.command == "POST":
            self._storage_preview()
            return
        allowed = "GET, HEAD" if path == STATUS_PATH else "POST"
        self._send_json(405, {"mode": MODE, "error": "Method not allowed."}, allow=allowed)

    def _storage_preview(self):
        lengths = self.headers.get_all("Content-Length", [])
        if (self.headers.get("Transfer-Encoding") is not None or len(lengths) != 1
                or not re.fullmatch(r"[0-9]{1,10}", lengths[0])):
            self._send_json(400, {"mode": MODE, "error": "A single Content-Length is required."})
            return
        size = int(lengths[0])
        if size > MAX_REQUEST_BYTES:
            self._send_json(413, {"mode": MODE, "error": "Request body is too large."})
            return
        if self.headers.get_content_type() != "application/json":
            self._send_json(415, {"mode": MODE, "error": "Expected application/json."})
            return
        try:
            body = self._read_preview_body(size)
        except TimeoutError:
            self._send_json(408, {"mode": MODE, "error": "Request body timed out."})
            return
        except (OSError, EOFError):
            self._send_json(400, {"mode": MODE, "error": "Incomplete request body."})
            return
        try:
            plan = preview_from_json(self.server.storage, body)
        except ValueError as exc:
            self._send_json(400, {"mode": MODE, "error": str(exc)})
            return
        self._send_json(200, plan)

    def _read_preview_body(self, size):
        deadline = time.monotonic() + 2.0
        body = bytearray()
        previous_timeout = self.connection.gettimeout()
        try:
            while len(body) < size:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError
                self.connection.settimeout(remaining)
                chunk = self.rfile.read1(size - len(body))
                if not chunk:
                    raise EOFError
                body.extend(chunk)
        finally:
            self.connection.settimeout(previous_timeout)
        return body

    def _strip_gateway_prefix(self, path):
        if path.startswith(GATEWAY_PREFIX + "/"):
            return path[len(GATEWAY_PREFIX):]
        return path

    # -- static file serving --------------------------------------------
    def _serve_static(self, path):
        relative = path.lstrip("/")
        root = self.server.www_root.resolve()
        try:
            candidate = (root / relative).resolve()
        except (OSError, RuntimeError, ValueError):
            self._send_error(404)
            return
        if candidate != root and root not in candidate.parents:
            self._send_error(404)
            return
        if not candidate.is_file():
            self._send_error(404)
            return
        ctype = CONTENT_TYPES.get(candidate.suffix.lower(), "application/octet-stream")
        self._send_file(candidate, ctype)

    # -- response helpers ------------------------------------------------
    def _send_json(self, status, payload, *, allow=None):
        body = json.dumps(payload, sort_keys=True).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        if allow is not None:
            self.send_header("Allow", allow)
        if self.command == "POST":
            self.send_header("Connection", "close")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _send_file(self, path, ctype):
        try:
            data = path.read_bytes()
        except OSError:
            self._send_error(404)
            return
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    def _send_redirect(self, location):
        body = b"Moved Permanently\n"
        self.send_response(301)
        self.send_header("Location", location)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _send_error(self, status):
        reason = {400: "Bad Request", 404: "Not Found"}.get(status, "Error")
        body = (reason + "\n").encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)


# Cap the combined headers and body, including responses with no Content-Length.
HEALTH_MAX_BYTES = 8192
HEALTH_REQUEST = b"GET /healthz HTTP/1.0\r\nHost: localhost\r\nConnection: close\r\n\r\n"


def health_check(socket_path, timeout=2.0):
    if not math.isfinite(timeout) or timeout <= 0:
        return False
    deadline = time.monotonic() + timeout

    def set_remaining(sock):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError
        sock.settimeout(remaining)

    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            set_remaining(sock)
            sock.connect(str(socket_path))
            set_remaining(sock)
            sock.sendall(HEALTH_REQUEST)
            data = bytearray()
            while len(data) <= HEALTH_MAX_BYTES:
                set_remaining(sock)
                chunk = sock.recv(min(4096, HEALTH_MAX_BYTES + 1 - len(data)))
                if not chunk:
                    break
                data.extend(chunk)
            else:
                return False

        headers, separator, body = data.partition(b"\r\n\r\n")
        status = headers.split(b"\r\n", 1)[0].split()
        if (not separator or len(status) < 2 or status[0] not in (b"HTTP/1.0", b"HTTP/1.1")
                or status[1] != b"200"):
            return False
        payload = json.loads(body)
        return (isinstance(payload, dict) and payload.get("status") == "ok"
                and payload.get("app") == APP_NAME and payload.get("version") == APP_VERSION)
    except (OSError, ValueError, RecursionError):
        return False


def serve(socket_path, www_root, socket_record=None):
    www_root = Path(www_root).resolve(strict=True)
    if not www_root.is_dir():
        raise RuntimeError(f"www root is not a directory: {www_root}")

    socket_path = Path(socket_path).absolute()
    if socket_identity(socket_path) is not None:
        raise RuntimeError(f"The socket path is occupied: {socket_path}")

    # Publish only after recording the inode. link() never replaces another node.
    server = UnixHTTPServer("socket", Handler, bind_and_activate=False)
    server.www_root = www_root
    server.storage = simulation_planner()
    server.timeout = 0.25
    stage = None
    directory = None
    identity = None
    published = False
    recorded = False
    stopping = False

    def request_stop(signum, frame):
        nonlocal stopping
        stopping = True

    previous_term = signal.signal(signal.SIGTERM, request_stop)
    previous_int = signal.signal(signal.SIGINT, request_stop)
    try:
        stage = Path(tempfile.mkdtemp(prefix=".sock-", dir=socket_path.parent))
        directory = stage_identity(stage)
        record = {"stage": stage.name, "directory": directory, "identity": None}
        if socket_record is not None:
            write_record(socket_record, record)
            recorded = True

        # Bind with a short relative address before any request threads exist.
        # This avoids spending the Unix address length on the private directory.
        cwd = os.open(".", os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.chdir(stage)
            server.server_bind()
        finally:
            os.fchdir(cwd)
            os.close(cwd)
        node = stage / "socket"
        identity = socket_identity(node)
        if socket_record is not None:
            record["identity"] = identity
            write_record(socket_record, record)
        node.chmod(0o666)
        server.server_activate()
        os.link(node, socket_path, follow_symlinks=False)
        published = True
        # Keep the staging link until cleanup so the recorded inode cannot be reused.
        while not stopping:
            server.handle_request()
    finally:
        server.server_close()
        try:
            if published:
                remove_inactive_socket(socket_path, identity)
            if stage is not None and directory is not None:
                remove_stage(stage, directory, identity)
            if recorded:
                socket_record.unlink()
        finally:
            signal.signal(signal.SIGTERM, previous_term)
            signal.signal(signal.SIGINT, previous_int)
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(prog="main.py")
    sub = parser.add_subparsers(dest="command", required=True)

    serve_cmd = sub.add_parser("serve", help="run the HTTP service")
    serve_cmd.add_argument("--socket", required=True, help="Unix socket path")
    serve_cmd.add_argument("--root", required=True, help="static www root directory")
    serve_cmd.add_argument("--socket-record", type=Path)

    health_cmd = sub.add_parser("health", help="probe the service health endpoint")
    health_cmd.add_argument("--socket", required=True, help="Unix socket path")
    health_cmd.add_argument("--timeout", type=float, default=2.0)

    args = parser.parse_args(argv)
    if args.command == "serve":
        # The lifecycle controller commits the process identity before allowing bind.
        if args.socket_record is not None and sys.stdin.buffer.read(1) != b"1":
            return 1
        try:
            return serve(args.socket, args.root, args.socket_record)
        except (OSError, RuntimeError) as exc:
            print(f"Service failed: {exc}", file=sys.stderr)
            return 1
    return 0 if health_check(args.socket, args.timeout) else 1


if __name__ == "__main__":
    sys.exit(main())
