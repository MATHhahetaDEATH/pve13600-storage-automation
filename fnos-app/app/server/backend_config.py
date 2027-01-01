"""Load the opt-in storage backend from the package's private configuration."""

import ipaddress
import json
import os
import re
import stat
from contextlib import ExitStack
from dataclasses import dataclass
from datetime import timedelta

from storage import StorageBackend, StorageTarget, simulation_storage
from worker_client import MOUNT_IDENTITY, STORAGE_ID, WorkerClient
from worker_storage import WorkerStorageBackend

PRIVATE_DIR = "storage-private"
CONFIG_LIMIT = 16 * 1024
CREDENTIAL_LIMIT = 64 * 1024
DNS_LABEL = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?")


class BackendConfigError(Exception):
    """The deployment profile cannot be loaded."""


@dataclass(frozen=True)
class BackendProfile:
    mode: str
    backend: StorageBackend
    targets: tuple[StorageTarget, ...]


def _unique_keys(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise BackendConfigError("invalid_config")
        result[key] = value
    return result


def _host_ok(host):
    if not isinstance(host, str) or not 1 <= len(host) <= 253 or "%" in host:
        return False
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        return all(DNS_LABEL.fullmatch(label) for label in host.split("."))


def _read_config(directory, stack):
    fd = _private_file(directory, "backend.json", CONFIG_LIMIT, stack)
    with os.fdopen(os.dup(fd), "rb") as source:
        raw = source.read(CONFIG_LIMIT + 1)
    if len(raw) > CONFIG_LIMIT:
        raise BackendConfigError("invalid_config")
    try:
        data = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_keys)
    except (ValueError, RecursionError) as exc:
        raise BackendConfigError("invalid_config") from exc
    if not isinstance(data, dict) or type(data.get("schema_version")) is not int or data["schema_version"] != 1:
        raise BackendConfigError("invalid_config")
    mode = data.get("mode")
    if mode == "simulation" and data.keys() == {"schema_version", "mode"}:
        return data
    if mode != "observation" or data.keys() != {"schema_version", "mode", "worker", "targets"}:
        raise BackendConfigError("invalid_config")

    worker = data["worker"]
    targets = data["targets"]
    if (not isinstance(worker, dict) or worker.keys() != {
            "host", "port", "timeout_seconds", "max_observation_age_seconds"}
            or not _host_ok(worker["host"]) or not isinstance(targets, dict) or not 1 <= len(targets) <= 32):
        raise BackendConfigError("invalid_config")
    for key, upper in (("port", 65535), ("timeout_seconds", 30), ("max_observation_age_seconds", 3600)):
        if type(worker[key]) is not int or not 1 <= worker[key] <= upper:
            raise BackendConfigError("invalid_config")
    for target_id, identity in targets.items():
        if (not STORAGE_ID.fullmatch(target_id) or not isinstance(identity, str)
                or not MOUNT_IDENTITY.fullmatch(identity)):
            raise BackendConfigError("invalid_config")
    if len(set(targets.values())) != len(targets):
        raise BackendConfigError("invalid_config")
    return data


def _private_file(directory, name, maximum, stack):
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    stack.callback(os.close, fd)
    info = os.fstat(fd)
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
            or stat.S_IMODE(info.st_mode) not in (0o400, 0o600) or info.st_nlink != 1):
        raise BackendConfigError("unsafe_permissions")
    if not 0 < info.st_size <= maximum:
        raise BackendConfigError("invalid_config")
    return fd


def _simulation():
    # Reuse the web simulation's dataset without referencing its planner internals.
    targets, backend = simulation_storage()
    return BackendProfile("simulation", backend, targets)


def load_backend(config_root, *, expected_mode="simulation"):
    """Load a profile. Only an absent private directory is an unconfigured install."""
    if expected_mode not in ("simulation", "observation"):
        raise BackendConfigError("mode_mismatch")
    if not config_root or not os.path.isabs(config_root):
        raise BackendConfigError("missing_config_root")

    try:
        with ExitStack() as stack:
            flags = os.O_RDONLY | os.O_DIRECTORY
            # fnOS supplies this trusted root, which can itself be its etc symlink.
            root = os.open(config_root, flags)
            stack.callback(os.close, root)
            try:
                directory = os.open(PRIVATE_DIR, flags | os.O_NOFOLLOW, dir_fd=root)
            except FileNotFoundError:
                if expected_mode == "observation":
                    raise BackendConfigError("missing_config") from None
                return _simulation()
            stack.callback(os.close, directory)
            info = os.fstat(directory)
            if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o700:
                raise BackendConfigError("unsafe_permissions")
            data = _read_config(directory, stack)
            mode = data["mode"]
            if expected_mode != mode:
                raise BackendConfigError("mode_mismatch")
            if mode == "simulation":
                return _simulation()
            worker = data["worker"]
            targets = tuple(StorageTarget(storage_id, storage_id, identity)
                            for storage_id, identity in data["targets"].items())
            credentials = {}
            for argument, name in (("server_ca", "server-ca.pem"), ("client_cert", "client.pem"),
                                   ("client_key", "client.key")):
                fd = _private_file(directory, name, CREDENTIAL_LIMIT, stack)
                # OpenSSL opens the verified file descriptor, even if its name changes.
                credentials[argument] = f"/proc/self/fd/{fd}"
            client = WorkerClient(
                worker["host"], port=worker["port"], timeout=worker["timeout_seconds"],
                expected_mode="observation", expected_storage_ids=data["targets"],
                max_observation_age=timedelta(seconds=worker["max_observation_age_seconds"]),
                **credentials,
            )
            return BackendProfile(mode, WorkerStorageBackend(client, targets), targets)
    except FileNotFoundError as exc:
        raise BackendConfigError("missing_config") from exc
    except PermissionError as exc:
        raise BackendConfigError("unsafe_permissions") from exc
    except (OSError, ValueError) as exc:
        raise BackendConfigError("configuration_unavailable") from exc
