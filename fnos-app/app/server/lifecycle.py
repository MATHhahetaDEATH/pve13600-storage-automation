"""Serialize fnOS lifecycle commands and control the recorded Linux process."""

import fcntl
import json
import math
import os
import select
import signal
import stat
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path

from main import health_check
from socket_state import clean_recorded_socket, recorded_socket_matches, write_record


def boot_id():
    return Path("/proc/sys/kernel/random/boot_id").read_text().strip()


def process_stat(pid):
    # comm can contain spaces and closing parentheses. starttime is field 22.
    fields = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
    return fields[0], int(fields[19])


def process_arguments(pid):
    return Path(f"/proc/{pid}/cmdline").read_bytes().rstrip(b"\0").split(b"\0")


def exited(fd, timeout=0):
    events = select.poll()
    events.register(fd, select.POLLIN)
    return bool(events.poll(math.ceil(timeout * 1000)))


def open_pidfd(pid):
    if not hasattr(os, "pidfd_open") or not hasattr(signal, "pidfd_send_signal"):
        raise RuntimeError("Linux pidfd support is required to manage the service.")
    return os.pidfd_open(pid)


@contextmanager
def verified_process(record, arguments):
    if record is None or record["boot"] != boot_id():
        yield None
        return

    pid = record["pid"]
    try:
        fd = open_pidfd(pid)
    except ProcessLookupError:
        yield None
        return
    try:
        matches = False
        if not exited(fd):
            try:
                state, started = process_stat(pid)
                if state not in ("Z", "X") and started == record["started"]:
                    matches = process_arguments(pid)[1:] == list(map(os.fsencode, arguments))
                    if not matches and not exited(fd):
                        raise RuntimeError("Recorded process does not match the service command.")
            except (FileNotFoundError, ProcessLookupError):
                if not exited(fd):
                    raise
        # Reading /proc by number can race with reuse. A ready pidfd proves
        # the process originally associated with that descriptor already exited.
        yield fd if matches and not exited(fd) else None
    finally:
        os.close(fd)


def stop_process(fd, timeout):
    for sig, wait in ((signal.SIGTERM, timeout), (signal.SIGKILL, 2)):
        if exited(fd):
            return
        try:
            signal.pidfd_send_signal(fd, sig)
        except ProcessLookupError:
            pass
        if exited(fd, wait):
            return
    raise RuntimeError("Service did not exit after SIGTERM and SIGKILL.")


@contextmanager
def lifecycle_lock(path):
    fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid():
            raise RuntimeError(f"Invalid lifecycle lock file: {path}")
        deadline = time.monotonic() + 50
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise RuntimeError("Another lifecycle command still holds the lock.")
                time.sleep(0.05)
        yield
    finally:
        os.close(fd)


def read_process(path):
    try:
        record = json.loads(path.read_text())
    except FileNotFoundError:
        return None
    if (not isinstance(record, dict) or type(record.get("pid")) is not int or record["pid"] <= 1
            or type(record.get("started")) is not int or record["started"] < 0
            or not isinstance(record.get("boot"), str) or not record["boot"]):
        raise RuntimeError(f"Unverifiable process record: {path}. Stop any legacy service before upgrading.")
    return record


def timeout_from_env(name):
    value = float(os.environ.get(name, "20"))
    if not math.isfinite(value) or not 0 <= value <= 3600:
        raise ValueError(f"Invalid {name}: expected seconds between 0 and 3600.")
    return value


def wait_ready(fd, socket_path, socket_record, timeout):
    deadline = time.monotonic() + timeout
    while not exited(fd):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        if (recorded_socket_matches(socket_path, socket_record)
                and health_check(socket_path, min(remaining, 0.5)) and not exited(fd)):
            return True
        exited(fd, min(max(0, deadline - time.monotonic()), 0.05))
    return False


def start_service(arguments, socket_path, pid_path, socket_record):
    start_timeout = timeout_from_env("START_TIMEOUT")
    stop_timeout = timeout_from_env("STOP_TIMEOUT")
    # Detect kernel support before creating a service we might be unable to stop.
    os.close(open_pidfd(os.getpid()))
    boot = boot_id()

    with (pid_path.parent / "app.log").open("ab") as log:
        child = subprocess.Popen(
            [sys.executable, *arguments], stdin=subprocess.PIPE, stdout=log,
            stderr=log, close_fds=True, start_new_session=True, bufsize=0,
        )
        try:
            fd = open_pidfd(child.pid)
        except OSError:
            child.stdin.close()
            child.wait(timeout=2)
            raise

        try:
            _, started = process_stat(child.pid)
            write_record(pid_path, {"pid": child.pid, "started": started, "boot": boot})
            child.stdin.write(b"1")
            child.stdin.close()
            if wait_ready(fd, socket_path, socket_record, start_timeout):
                return 0
            raise RuntimeError("Service did not become ready. See app.log.")
        except (OSError, RuntimeError, ValueError):
            child.stdin.close()
            stop_process(fd, stop_timeout)
            child.wait(timeout=2)
            clean_recorded_socket(socket_path, socket_record)
            pid_path.unlink(missing_ok=True)
            raise
        finally:
            os.close(fd)


def control(action, appdir, var):
    var.mkdir(parents=True, exist_ok=True)
    socket_path = appdir / "app.sock"
    socket_record = var / "app.socket.json"
    pid_path = var / "app.pid"
    arguments = [str(appdir / "server/main.py"), "serve", "--socket", str(socket_path),
                 "--root", str(appdir / "www"), "--socket-record", str(socket_record)]
    # Use a new filename to avoid the previous mkdir-based lock during upgrades.
    with lifecycle_lock(var / "app.lifecycle.lock"):
        with verified_process(read_process(pid_path), arguments) as fd:
            if action == "status":
                ready = (fd is not None and recorded_socket_matches(socket_path, socket_record)
                         and health_check(socket_path) and not exited(fd))
                return 0 if ready else 3
            if fd is not None:
                if action == "start":
                    if wait_ready(fd, socket_path, socket_record, timeout_from_env("START_TIMEOUT")):
                        return 0
                    if not exited(fd):
                        raise RuntimeError("Service is alive but unhealthy. See app.log.")
                else:
                    stop_process(fd, timeout_from_env("STOP_TIMEOUT"))

        clean_recorded_socket(socket_path, socket_record)
        pid_path.unlink(missing_ok=True)
        if action == "start":
            return start_service(arguments, socket_path, pid_path, socket_record)
        return 0


def main():
    try:
        return control(sys.argv[1], Path(os.environ["TRIM_APPDEST"]).absolute(),
                       Path(os.environ["TRIM_PKGVAR"]).absolute())
    except (OSError, RuntimeError, ValueError, KeyError, IndexError, TypeError) as exc:
        message = f"Lifecycle failed: {exc}"
        print(message, file=sys.stderr)
        if logfile := os.environ.get("TRIM_TEMP_LOGFILE"):
            try:
                Path(logfile).write_text(message + "\n")
            except OSError as log_error:
                print(f"Could not write lifecycle error log: {log_error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
