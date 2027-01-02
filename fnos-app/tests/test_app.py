#!/usr/bin/env python3
"""Local tests for the PVE Storage Lab fnOS native service.

Runs entirely on the development host (macOS arm64) without fnOS, fnpack or
sudo. Starts the real server against a temporary Unix socket and verifies the
HTTP response, health JSON, static serving, path-traversal rejection, graceful
process shutdown, and the cmd/main lifecycle (start/status/repeat/stop).
"""

import http.client
import json
import os
import queue
import select
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from types import SimpleNamespace
from unittest import mock
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
SERVER = REPO / "app" / "server" / "main.py"
WWW_ROOT = REPO / "app" / "www"
CMD_MAIN = REPO / "cmd" / "main"
APP_NAME = "pvestorage-lab"
sys.path.insert(0, str(SERVER.parent))
import lifecycle
import main as service
from main import HEALTH_MAX_BYTES, Handler, UnixHTTPServer, health_check
from socket_state import clean_recorded_socket, socket_identity, stage_identity, write_record


def manifest_version():
    fields = [line.partition("=") for line in (REPO / "manifest").read_text(encoding="utf-8").splitlines()]
    versions = [value.strip() for key, sep, value in fields if sep and key.strip() == "version"]
    if len(versions) != 1 or not versions[0]:
        raise ValueError("Expected exactly one nonempty manifest version")
    return versions[0]


def http_request(socket_path, target, method="GET", *, headers=None, body=b""):
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.settimeout(5.0)
        sock.connect(str(socket_path))
        request = (
            "%s %s HTTP/1.1\r\n" % (method, target)
            + "Host: localhost\r\n"
            + "Connection: close\r\n"
            + "".join("%s: %s\r\n" % pair for pair in (headers or {}).items())
            + "\r\n"
        ).encode("ascii")
        sock.sendall(request + body)
        data = b""
        while True:
            chunk = sock.recv(65536)
            if not chunk:
                break
            data += chunk
    head, _, body = data.partition(b"\r\n\r\n")
    lines = head.split(b"\r\n")
    code = int(lines[0].decode("ascii").split()[1])
    headers = {}
    for line in lines[1:]:
        if b":" in line:
            key, value = line.split(b":", 1)
            headers[key.strip().decode("ascii").lower()] = value.strip().decode("ascii")
    return code, headers, body


class ServerTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmpdir = tempfile.TemporaryDirectory(prefix="pvestorage-lab-test-")
        cls.socket_path = os.path.join(cls.tmpdir.name, "app.sock")
        cls.proc = subprocess.Popen(
            [sys.executable, str(SERVER), "serve",
             "--socket", cls.socket_path, "--root", str(WWW_ROOT)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=dict(os.environ, TRIM_APPVER=manifest_version()),
        )
        cls._wait_ready()

    @classmethod
    def _wait_ready(cls):
        deadline = time.time() + 10
        while time.time() < deadline:
            if cls.proc.poll() is not None:
                stderr = cls.proc.stderr.read().decode("utf-8", "replace")
                raise RuntimeError("server exited early: %s" % stderr)
            try:
                code, _, _ = http_request(cls.socket_path, "/healthz")
                if code == 200:
                    return
            except OSError:
                pass
            time.sleep(0.1)
        raise RuntimeError("server did not become ready")

    @classmethod
    def tearDownClass(cls):
        if cls.proc.poll() is None:
            cls.proc.terminate()
            try:
                cls.proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                cls.proc.kill()
                cls.proc.wait()
        cls.proc.stdout.close()
        cls.proc.stderr.close()
        cls.tmpdir.cleanup()

    def test_index_returns_hello(self):
        code, headers, body = http_request(self.socket_path, "/")
        self.assertEqual(code, 200)
        self.assertIn("text/html", headers.get("content-type", ""))
        self.assertIn(b"Hello from PVE13600", body)

    def test_health_returns_json(self):
        code, headers, body = http_request(self.socket_path, "/healthz")
        self.assertEqual(code, 200)
        self.assertIn("application/json", headers.get("content-type", ""))
        payload = json.loads(body.decode("utf-8"))
        self.assertEqual(payload["status"], "ok")
        self.assertEqual(payload["app"], APP_NAME)
        self.assertEqual(payload["version"], manifest_version())

    def test_health_does_not_leak_host_info(self):
        _, _, body = http_request(self.socket_path, "/healthz")
        text = body.decode("utf-8", "replace").lower()
        for forbidden in (socket.gethostname().lower(), "/users/", "/vol", "trim_api_token"):
            self.assertNotIn(forbidden, text, "health endpoint leaked: %s" % forbidden)

    def test_gateway_prefix_redirect(self):
        code, headers, _ = http_request(self.socket_path, "/app/%s" % APP_NAME)
        self.assertEqual(code, 301)
        self.assertEqual(headers.get("location"), "/app/%s/" % APP_NAME)

    def test_gateway_prefix_paths(self):
        code, _, body = http_request(self.socket_path, "/app/%s/" % APP_NAME)
        self.assertEqual(code, 200)
        self.assertIn(b"Hello from PVE13600", body)

        code, _, body = http_request(self.socket_path, "/app/%s/healthz" % APP_NAME)
        self.assertEqual(code, 200)
        payload = json.loads(body.decode("utf-8"))
        self.assertEqual(payload["status"], "ok")

    def test_static_assets(self):
        code, headers, body = http_request(self.socket_path, "/app/%s/style.css" % APP_NAME)
        self.assertEqual(code, 200)
        self.assertIn("text/css", headers.get("content-type", ""))
        self.assertTrue(body)

    def test_unknown_path_404(self):
        code, _, _ = http_request(self.socket_path, "/does-not-exist")
        self.assertEqual(code, 404)

    def test_path_traversal_rejected(self):
        for target in ("/../manifest", "/%2e%2e/manifest", "/app/%s/../manifest" % APP_NAME):
            code, _, _ = http_request(self.socket_path, target)
            self.assertEqual(code, 404, "traversal not rejected: %s" % target)

    def test_malformed_targets_return_bad_request(self):
        for target in ("/%00", "/%0a", "/%ff", "/%xy", "/%", "http://[bad", "/bad#fragment"):
            with self.subTest(target=target):
                self.assertEqual(http_request(self.socket_path, target)[0], 400)

    def test_redirect_preserves_encoded_query(self):
        _, headers, _ = http_request(self.socket_path, f"/app/{APP_NAME}?a=%2f&b=")
        self.assertEqual(headers["location"], f"/app/{APP_NAME}/?a=%2f&b=")

    def test_head_request(self):
        code, _, body = http_request(self.socket_path, "/healthz", method="HEAD")
        self.assertEqual(code, 200)
        self.assertEqual(body, b"")

    def test_storage_page_and_status_use_existing_gateway(self):
        prefix = "/app/" + APP_NAME
        code, _, page = http_request(self.socket_path, prefix + "/storage.html")
        self.assertEqual(code, 200)
        self.assertIn(b"SIMULATION", page)
        self.assertIn(b"storage.js", page)
        self.assertEqual(http_request(self.socket_path, prefix + "/storage.js")[0], 200)
        code, headers, body = http_request(self.socket_path, prefix + "/api/storage/status")
        self.assertEqual(code, 200)
        self.assertEqual(headers["cache-control"], "no-store")
        status = json.loads(body)
        self.assertEqual(status["mode"], "SIMULATION")
        self.assertEqual([target["storage_id"] for target in status["targets"]],
                         ["array", "cache", "active"])
        self.assertTrue(status["targets"][1]["read_only"])

    def _storage_preview(self, data, **headers):
        return http_request(
            self.socket_path, "/app/" + APP_NAME + "/api/storage/preview", "POST",
            headers={"Content-Type": "application/json", "Content-Length": str(len(data)), **headers},
            body=data,
        )

    def test_storage_preview_http_success_blocked_and_repeated(self):
        request = {
            "source": {"storage_id": "array", "relative_path": "resources/sample.mkv"},
            "destination": {"storage_id": "active", "relative_path": "resources/sample.mkv"},
            "required_bytes": 1024,
            "purpose": "active_seeding",
        }
        code, _, body = self._storage_preview(json.dumps(request).encode())
        self.assertEqual(code, 200)
        self.assertEqual(body, self._storage_preview(json.dumps(request).encode())[2])
        plan = json.loads(body)
        self.assertEqual(plan["mode"], "SIMULATION")
        self.assertTrue(plan["dry_run"])
        self.assertTrue(plan["allowed"])
        self.assertEqual(plan["source"], request["source"])
        self.assertEqual(plan["destination"], request["destination"])

        request["required_bytes"] = 1 << 50
        code, _, body = self._storage_preview(json.dumps(request).encode())
        self.assertEqual(code, 200)
        self.assertFalse(json.loads(body)["allowed"])
        self.assertEqual(json.loads(body)["blockers"][0]["code"], "insufficient_space")

        request["source"]["relative_path"] = "resources/../sample.mkv"
        self.assertEqual(self._storage_preview(json.dumps(request).encode())[0], 400)

    def test_storage_preview_rejects_invalid_http_requests(self):
        for body in (b"{", b'{"source":1,"source":2}', b'{"execute":true}'):
            self.assertEqual(self._storage_preview(body)[0], 400)
        self.assertEqual(self._storage_preview(b"", **{"Content-Length": "4097"})[0], 413)
        self.assertEqual(self._storage_preview(b"{}", **{"Content-Type": "text/plain"})[0], 415)
        self.assertEqual(self._storage_preview(b"{}", **{"Transfer-Encoding": "chunked"})[0], 400)
        code, headers, _ = http_request(self.socket_path, "/api/storage/preview")
        self.assertEqual(code, 405)
        self.assertEqual(headers["allow"], "POST")
        self.assertEqual(http_request(self.socket_path, "/api/storage/execute", "POST")[0], 404)


class HTTPResourceLimitTest(unittest.TestCase):
    def setUp(self):
        started = self.started = queue.Queue()

        class LimitedHandler(Handler):
            timeout = 0.5
            header_timeout = 0.85

            def setup(self):
                super().setup()
                started.put(None)

        class LimitedServer(UnixHTTPServer):
            max_connections = 2

        tmp = self.enterContext(tempfile.TemporaryDirectory(dir="/tmp"))
        self.endpoint = str(Path(tmp) / "test.sock")
        server = self.enterContext(LimitedServer(self.endpoint, LimitedHandler))
        worker = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02},
                                  daemon=True)
        worker.start()
        self.addCleanup(worker.join, 2)
        self.addCleanup(server.shutdown)

    def _connect(self):
        conn = self.enterContext(socket.socket(socket.AF_UNIX))
        conn.settimeout(3)
        conn.connect(self.endpoint)
        return conn

    def _assert_closed(self, conn):
        try:
            self.assertEqual(conn.recv(1), b"")
        except ConnectionResetError:
            pass

    def test_saturation_recovers_after_abandoned_request(self):
        first, second = self._connect(), self._connect()
        self.started.get(timeout=1)
        self.started.get(timeout=1)
        first.sendall(b"GET /healthz HTTP/1.1\r\nHost:")
        rejected = self._connect()
        self._assert_closed(rejected)
        self.assertTrue(self.started.empty())
        first.close()
        second.close()

        deadline = time.monotonic() + 1
        while not health_check(self.endpoint, timeout=0.2):
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.02)

    def test_idle_keep_alive_expires_after_normal_health_response(self):
        conn = self._connect()
        conn.sendall(b"GET /healthz HTTP/1.1\r\nHost: localhost\r\n\r\n")
        with http.client.HTTPResponse(conn) as response:
            response.begin()
            self.assertEqual(response.status, 200)
            self.assertEqual(json.loads(response.read())["status"], "ok")
        self._assert_closed(conn)
        self.assertTrue(health_check(self.endpoint))

    def test_total_header_deadline_expires_during_regular_progress(self):
        conn = self._connect()
        conn.sendall(b"GET /healthz HTTP/1.1\r\nHost: ")
        started = time.monotonic()
        while not select.select([conn], [], [], 0.1)[0]:
            self.assertLess(time.monotonic() - started, 1.5)
            conn.sendall(b"x")
        self._assert_closed(conn)
        self.assertLess(time.monotonic() - started, 1.5)
        self.assertTrue(health_check(self.endpoint))

    def test_post_body_has_its_own_total_deadline(self):
        conn = self._connect()
        conn.sendall(b"POST /api/storage/preview HTTP/1.1\r\nHost: localhost\r\n"
                     b"Content-Type: application/json\r\nContent-Length: 100\r\n\r\n")
        started = time.monotonic()
        while not select.select([conn], [], [], 0.12)[0]:
            self.assertLess(time.monotonic() - started, 2.8)
            conn.sendall(b"x")
        with http.client.HTTPResponse(conn) as response:
            response.begin()
            self.assertEqual(response.status, 408)
            response.read()
        self.assertGreaterEqual(time.monotonic() - started, 1.8)
        self.assertTrue(health_check(self.endpoint))


class StopTest(unittest.TestCase):
    def test_sigterm_stops_and_cleans_socket(self):
        tmpdir = tempfile.TemporaryDirectory(prefix="pvestorage-lab-stop-")
        proc = None
        try:
            socket_path = os.path.join(tmpdir.name, "app.sock")
            proc = subprocess.Popen(
                [sys.executable, str(SERVER), "serve",
                 "--socket", socket_path, "--root", str(WWW_ROOT)],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            )
            deadline = time.time() + 10
            while time.time() < deadline:
                if os.path.exists(socket_path):
                    break
                if proc.poll() is not None:
                    self.fail("server exited early: %s" % proc.stderr.read().decode("utf-8", "replace"))
                time.sleep(0.1)
            self.assertTrue(os.path.exists(socket_path), "socket was not created")
            proc.terminate()
            proc.wait(timeout=10)
            self.assertEqual(proc.returncode, 0, "server should exit 0 on SIGTERM")
            self.assertFalse(os.path.exists(socket_path), "socket file should be cleaned up")
        finally:
            if proc is not None:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait()
                proc.stdout.close()
                proc.stderr.close()
            tmpdir.cleanup()


class LifecycleScriptTest(unittest.TestCase):
    """Exercises cmd/main start/status/repeat-start/stop against a temp dir."""

    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory(prefix="pve-cmd-", dir="/tmp")
        base = Path(self.tmpdir.name)
        self.appdest = base / "target"
        self.pkgvar = base / "var"
        (self.appdest / "server").mkdir(parents=True)
        (self.appdest / "www").mkdir()
        for script in SERVER.parent.glob("*.py"):
            shutil.copy2(script, self.appdest / "server" / script.name)
        shutil.copytree(WWW_ROOT, self.appdest / "www", dirs_exist_ok=True)
        os.chmod(self.appdest / "server" / "main.py", 0o755)

        self.env = dict(os.environ)
        self.env["TRIM_APPDEST"] = str(self.appdest)
        self.env["TRIM_PKGVAR"] = str(self.pkgvar)
        self.env["TRIM_TEMP_LOGFILE"] = str(base / "last_error.log")
        self.env["TRIM_APPNAME"] = APP_NAME
        self.env["TRIM_APPVER"] = manifest_version()

        self.addCleanup(self.tmpdir.cleanup)
        self.children = {}
        if sys.platform != "linux":
            self._mock_linux_process_api()
        self.addCleanup(self._run, "stop")

    def _mock_linux_process_api(self):
        # Keep real subprocesses, file locks and sockets. Limit the simulated
        # descriptors and signals to children created by this test.
        real_popen = subprocess.Popen
        descriptors = {}
        stack = self.enterContext(ExitStack())
        stack.enter_context(mock.patch.dict(os.environ, {"TRIM_APPVER": self.env["TRIM_APPVER"]}))
        stack.enter_context(mock.patch.object(service, "APP_VERSION", self.env["TRIM_APPVER"]))

        def spawn(*args, **kwargs):
            child = real_popen(*args, **kwargs)
            self.children[child.pid] = child
            return child

        def open_pidfd(pid):
            if pid != os.getpid() and pid not in self.children:
                raise ProcessLookupError
            fd = os.open(os.devnull, os.O_RDONLY)
            descriptors[fd] = self.children.get(pid)
            return fd

        def exited(fd, timeout=0):
            try:
                descriptors[fd].wait(timeout=timeout)
                return True
            except subprocess.TimeoutExpired:
                return False

        stack.enter_context(mock.patch.object(lifecycle, "subprocess", SimpleNamespace(Popen=spawn, PIPE=subprocess.PIPE)))
        stack.enter_context(mock.patch.object(lifecycle, "boot_id", return_value="test-boot"))
        stack.enter_context(mock.patch.object(lifecycle, "open_pidfd", side_effect=open_pidfd))
        stack.enter_context(mock.patch.object(lifecycle, "exited", side_effect=exited))
        stack.enter_context(mock.patch.object(lifecycle, "process_stat", side_effect=lambda pid: ("S", pid)))
        stack.enter_context(mock.patch.object(
            lifecycle, "process_arguments",
            side_effect=lambda pid: list(map(os.fsencode, self.children[pid].args)),
        ))
        stack.enter_context(mock.patch.object(
            signal, "pidfd_send_signal",
            side_effect=lambda fd, sig: descriptors[fd].send_signal(sig), create=True,
        ))

    def _terminate_test_service(self):
        pid = json.loads((self.pkgvar / "app.pid").read_text())["pid"]
        if sys.platform != "linux":
            child = self.children[pid]
            child.kill()
            child.wait(timeout=5)
        else:
            endpoint = self.appdest / "app.sock"
            arguments = [str(self.appdest / "server/main.py"), "serve", "--socket", str(endpoint),
                         "--root", str(self.appdest / "www"), "--socket-record",
                         str(self.pkgvar / "app.socket.json")]
            record = lifecycle.read_process(self.pkgvar / "app.pid")
            with lifecycle.verified_process(record, arguments) as fd:
                self.assertIsNotNone(fd)
                signal.pidfd_send_signal(fd, signal.SIGKILL)
                self.assertTrue(lifecycle.exited(fd, 5))


    def _run(self, *args):
        if sys.platform != "linux":
            code = lifecycle.control(args[0], self.appdest, self.pkgvar)
            return SimpleNamespace(returncode=code, stderr=b"")
        return subprocess.run(
            ["/bin/bash", str(CMD_MAIN), *args],
            env=self.env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=60,
        )

    def test_start_status_repeat_stop(self):
        r = self._run("start")
        self.assertEqual(r.returncode, 0, "start failed: %s" % r.stderr.decode())

        r = self._run("status")
        self.assertEqual(r.returncode, 0, "expected running after start")

        r = self._run("start")
        self.assertEqual(r.returncode, 0, "repeat start failed: %s" % r.stderr.decode())

        r = self._run("status")
        self.assertEqual(r.returncode, 0)

        pid_file = self.pkgvar / "app.pid"
        self.assertTrue(pid_file.is_file())
        pid = json.loads(pid_file.read_text())["pid"]
        self.assertGreater(pid, 1)

        r = self._run("stop")
        self.assertEqual(r.returncode, 0, "stop failed: %s" % r.stderr.decode())

        r = self._run("status")
        self.assertEqual(r.returncode, 3, "expected not-running after stop")


        self.assertEqual(self._run("stop").returncode, 0)

    def test_concurrent_start_and_stale_legacy_lock(self):
        legacy_lock = self.pkgvar / "app.lock"
        legacy_lock.mkdir(parents=True)
        (legacy_lock / "pid").write_text(str(os.getpid()))
        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(self._run, ["start"] * 4))
        self.assertEqual([result.returncode for result in results], [0] * 4)
        pid_file = self.pkgvar / "app.pid"
        pid = pid_file.read_bytes()
        self.assertEqual(self._run("start").returncode, 0)
        self.assertEqual(pid, pid_file.read_bytes())
        if sys.platform != "linux":
            self.assertEqual(len(self.children), 1)
        self.assertTrue(legacy_lock.is_dir())

    def test_abnormal_service_exit_is_recoverable(self):
        self.assertEqual(self._run("start").returncode, 0)
        endpoint = self.appdest / "app.sock"
        self._terminate_test_service()
        self.assertTrue(endpoint.exists())
        self.assertEqual(self._run("status").returncode, 3)
        self.assertEqual(self._run("start").returncode, 0)
        self.assertEqual(http_request(endpoint, "/healthz")[0], 200)
        self.assertEqual(self._run("stop").returncode, 0)
        self.assertFalse(endpoint.exists())


class ProcessIdentityTest(unittest.TestCase):
    def test_pid_reuse_and_zombie_are_not_returned_for_signaling(self):
        record = {"pid": 12345, "started": 100, "boot": "boot"}
        for state in (("S", 101), ("Z", 100)):
            with self.subTest(state=state), ExitStack() as stack:
                stack.enter_context(mock.patch.object(lifecycle, "boot_id", return_value="boot"))
                stack.enter_context(mock.patch.object(lifecycle, "open_pidfd", return_value=os.open(os.devnull, os.O_RDONLY)))
                stack.enter_context(mock.patch.object(lifecycle, "exited", return_value=False))
                stack.enter_context(mock.patch.object(lifecycle, "process_stat", return_value=state))
                arguments = stack.enter_context(mock.patch.object(lifecycle, "process_arguments"))
                with lifecycle.verified_process(record, []) as fd:
                    self.assertIsNone(fd)
                arguments.assert_not_called()

    def test_shell_status_reports_stopped_with_no_record(self):
        with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
            server = Path(tmp) / "server"
            server.mkdir()
            for script in SERVER.parent.glob("*.py"):
                shutil.copy2(script, server / script.name)
            env = dict(os.environ, TRIM_APPDEST=tmp, TRIM_PKGVAR=tmp)
            result = subprocess.run([str(CMD_MAIN), "status"], env=env, timeout=5)
            self.assertEqual(result.returncode, 3)

    def test_refuses_to_stop_a_pid_only_record(self):
        with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
            root = Path(tmp)
            record = root / "app.pid"
            record.write_text(str(os.getpid()))
            with mock.patch.object(lifecycle, "stop_process") as stop:
                with self.assertRaisesRegex(RuntimeError, "Unverifiable"):
                    lifecycle.control("stop", root, root)
                stop.assert_not_called()
            self.assertTrue(record.exists())

    def test_wrong_process_and_exit_during_proc_read(self):
        record = {"pid": os.getpid(), "started": 100, "boot": "boot"}
        with ExitStack() as stack:
            stack.enter_context(mock.patch.object(lifecycle, "boot_id", return_value="boot"))
            stack.enter_context(mock.patch.object(lifecycle, "process_stat", return_value=("S", 100)))
            arguments = stack.enter_context(mock.patch.object(lifecycle, "process_arguments", return_value=[b"python", b"other.py"]))
            for late_exit in (False, True):
                arguments.return_value = [b"python", b"main.py" if late_exit else b"other.py"]
                with mock.patch.object(lifecycle, "open_pidfd", return_value=os.open(os.devnull, os.O_RDONLY)):
                    with mock.patch.object(lifecycle, "exited", side_effect=[False, late_exit]):
                        if late_exit:
                            with lifecycle.verified_process(record, ["main.py"]) as fd:
                                self.assertIsNone(fd)
                        else:
                            with self.assertRaisesRegex(RuntimeError, "does not match"):
                                with lifecycle.verified_process(record, ["main.py"]):
                                    self.fail("Unrelated process was accepted.")

    def test_lock_released_after_owner_dies(self):
        with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
            path = Path(tmp) / "lock"
            code = "import fcntl,sys,time; f=open(sys.argv[1],'w'); fcntl.flock(f,fcntl.LOCK_EX); print('locked',flush=True); time.sleep(30)"
            child = subprocess.Popen([sys.executable, "-c", code, str(path)], stdout=subprocess.PIPE)
            try:
                self.assertEqual(child.stdout.readline(), b"locked\n")
            finally:
                child.kill()
                child.wait(timeout=5)
                child.stdout.close()
            inode = path.stat().st_ino
            with lifecycle.lifecycle_lock(path):
                self.assertEqual(path.stat().st_ino, inode)


class SocketProtectionTest(unittest.TestCase):
    def test_does_not_remove_regular_file_symlink_or_unrecorded_socket(self):
        with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
            endpoint = Path(tmp) / "app.sock"
            record = Path(tmp) / "record"
            endpoint.write_text("keep")
            with self.assertRaisesRegex(RuntimeError, "non-socket"):
                clean_recorded_socket(endpoint, record)
            self.assertEqual(endpoint.read_text(), "keep")
            endpoint.unlink()
            endpoint.symlink_to(Path(tmp) / "missing")
            with self.assertRaisesRegex(RuntimeError, "non-socket"):
                clean_recorded_socket(endpoint, record)
            self.assertTrue(endpoint.is_symlink())
            endpoint.unlink()
            with socket.socket(socket.AF_UNIX) as listener:
                listener.bind(str(endpoint))
            with self.assertRaisesRegex(RuntimeError, "ownership"):
                clean_recorded_socket(endpoint, record)
            self.assertIsNotNone(socket_identity(endpoint))

    def test_does_not_remove_live_or_replaced_socket(self):
        with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
            endpoint = Path(tmp) / "app.sock"
            stage = Path(tmp) / ".sock-12345678"
            stage.mkdir(mode=0o700)
            node = stage / "socket"
            record = Path(tmp) / "record"
            with socket.socket(socket.AF_UNIX) as listener:
                listener.bind(str(node))
                listener.listen()
                os.link(node, endpoint)
                write_record(record, {"stage": stage.name, "directory": stage_identity(stage),
                                      "identity": socket_identity(node)})
                with self.assertRaisesRegex(RuntimeError, "listening"):
                    clean_recorded_socket(endpoint, record)
                endpoint.unlink()
                with socket.socket(socket.AF_UNIX) as successor:
                    successor.bind(str(endpoint))
                with self.assertRaisesRegex(RuntimeError, "ownership"):
                    clean_recorded_socket(endpoint, record)
                self.assertIsNotNone(socket_identity(endpoint))


    def test_recovers_if_killed_between_bind_and_inode_record(self):
        with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
            endpoint = Path(tmp) / "app.sock"
            stage = Path(tmp) / ".sock-12345678"
            stage.mkdir(mode=0o700)
            record = Path(tmp) / "record"
            write_record(record, {"stage": stage.name, "directory": stage_identity(stage),
                                  "identity": None})
            with socket.socket(socket.AF_UNIX) as listener:
                listener.bind(str(stage / "socket"))
            clean_recorded_socket(endpoint, record)
            self.assertFalse(stage.exists())
            self.assertFalse(record.exists())


class HealthLimitsTest(unittest.TestCase):
    def _probe(self, chunks, delay, timeout):
        with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
            endpoint = Path(tmp) / "health.sock"
            with socket.socket(socket.AF_UNIX) as listener:
                listener.bind(str(endpoint))
                listener.listen()

                def respond():
                    with listener.accept()[0] as client:
                        client.settimeout(1)
                        client.recv(1024)
                        try:
                            for chunk in chunks:
                                client.sendall(chunk)
                                time.sleep(delay)
                        except OSError:
                            pass

                thread = threading.Thread(target=respond, daemon=True)
                thread.start()
                try:
                    start = time.monotonic()
                    result = health_check(endpoint, timeout)
                    return result, time.monotonic() - start
                finally:
                    thread.join(timeout=2)

    def test_health_has_total_timeout_for_trickling_response(self):
        result, elapsed = self._probe([b"x"] * 40, 0.03, 0.18)
        self.assertFalse(result)
        self.assertLess(elapsed, 0.65)

    def test_health_rejects_oversized_body_even_with_valid_json(self):
        body = json.dumps({"app": service.APP_NAME, "version": service.APP_VERSION, "status": "ok",
                           "padding": "x" * HEALTH_MAX_BYTES}).encode()
        result, _ = self._probe([b"HTTP/1.1 200 OK\r\n\r\n" + body], 0, 2)
        self.assertFalse(result)

    def test_health_accepts_matching_version(self):
        body = json.dumps({"app": service.APP_NAME, "version": service.APP_VERSION, "status": "ok"}).encode()
        result, _ = self._probe([b"HTTP/1.1 200 OK\r\n\r\n" + body], 0, 2)
        self.assertTrue(result)

    def test_health_rejects_mismatched_version(self):
        body = json.dumps({"app": service.APP_NAME, "version": service.APP_VERSION + "-stale", "status": "ok"}).encode()
        result, _ = self._probe([b"HTTP/1.1 200 OK\r\n\r\n" + body], 0, 2)
        self.assertFalse(result)

    def test_version_comes_from_process_environment(self):
        probe = "import main; print(main.APP_VERSION)"
        for supplied, expected in ((None, "unknown"), ("", "unknown"), ("test-build", "test-build")):
            with self.subTest(supplied=supplied):
                env = dict(os.environ)
                env.pop("TRIM_APPVER", None)
                if supplied is not None:
                    env["TRIM_APPVER"] = supplied
                version = subprocess.check_output([sys.executable, "-B", "-c", probe],
                                                  cwd=SERVER.parent, env=env, text=True, timeout=5)
                self.assertEqual(version.strip(), expected)


if __name__ == "__main__":
    unittest.main(verbosity=2)
