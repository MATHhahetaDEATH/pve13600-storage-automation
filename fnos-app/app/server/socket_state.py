"""Record and clean up only Unix socket nodes created by this service."""

import errno
import json
import os
import socket
import stat
import tempfile
from pathlib import Path


def write_record(path, record):
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as file:
        temporary = Path(file.name)
        try:
            json.dump(record, file)
            file.flush()
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)


def socket_identity(path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.geteuid():
        raise RuntimeError(f"Refusing to modify an unowned or non-socket path: {path}")
    return [info.st_dev, info.st_ino]


def remove_inactive_socket(path, identity):
    current = socket_identity(path)
    if current is None:
        return
    if current != identity:
        raise RuntimeError(f"Socket ownership could not be verified: {path}")
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as probe:
        probe.settimeout(0.25)
        try:
            probe.connect(str(path))
        except OSError as exc:
            if exc.errno == errno.ENOENT and socket_identity(path) is None:
                return
            if exc.errno != errno.ECONNREFUSED:
                raise RuntimeError(f"Could not verify socket inactivity: {path}") from exc
        else:
            raise RuntimeError(f"Refusing to remove a listening socket: {path}")
    if socket_identity(path) != identity:
        raise RuntimeError(f"Socket changed during cleanup: {path}")
    path.unlink()


def stage_identity(path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid()
            or stat.S_IMODE(info.st_mode) != 0o700):
        raise RuntimeError(f"Invalid private socket staging directory: {path}")
    return [info.st_dev, info.st_ino]


def valid_identity(value):
    return (isinstance(value, list) and len(value) == 2
            and all(type(part) is int for part in value))


def read_socket_record(record_path):
    try:
        record = json.loads(record_path.read_text())
    except FileNotFoundError:
        return None
    stage = record["stage"]
    directory = record["directory"]
    identity = record["identity"]
    suffix = stage.removeprefix(".sock-") if isinstance(stage, str) else ""
    if (not isinstance(stage, str) or not stage.startswith(".sock-")
            or len(suffix) != 8 or any(c not in "abcdefghijklmnopqrstuvwxyz0123456789_" for c in suffix)
            or not valid_identity(directory)
            or (identity is not None and not valid_identity(identity))):
        raise RuntimeError(f"Invalid socket record: {record_path}")
    return stage, directory, identity


def recorded_socket_matches(path, record_path):
    record = read_socket_record(record_path)
    if record is None:
        return False
    stage, directory, identity = record
    stage_path = path.with_name(stage)
    return (identity is not None and stage_identity(stage_path) == directory
            and socket_identity(stage_path / "socket") == socket_identity(path) == identity)


def remove_stage(path, directory, identity):
    current = stage_identity(path)
    if current is None:
        return
    if current != directory:
        raise RuntimeError(f"Socket staging directory changed: {path}")
    node = path / "socket"
    # A journal written before bind may have no node inode yet. Only this
    # verified private directory could contain a node from that bind.
    remove_inactive_socket(node, identity if identity is not None else socket_identity(node))
    path.rmdir()


def clean_recorded_socket(path, record_path):
    record = read_socket_record(record_path)
    if record is None:
        remove_inactive_socket(path, None)
        return
    stage, directory, identity = record
    stage_path = path.with_name(stage)
    if socket_identity(path) is not None and not recorded_socket_matches(path, record_path):
        raise RuntimeError(f"Socket ownership could not be verified: {path}")
    remove_inactive_socket(path, identity)
    remove_stage(stage_path, directory, identity)
    record_path.unlink()
