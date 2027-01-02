"""Load the package account's private qBittorrent connection profile."""

import errno
import json
import os
import stat
from contextlib import ExitStack
from dataclasses import dataclass, field

CONFIG_LIMIT = 16 * 1024
_FIELDS = {"schema_version", "username", "password", "timeout_seconds"}


class QBittorrentConfigError(Exception):
    """A private profile could not be loaded. The message is a fixed code."""


@dataclass(frozen=True, slots=True)
class QBittorrentConfig:
    username: str = field(repr=False)
    password: str = field(repr=False)
    timeout_seconds: int


def _unique_keys(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise QBittorrentConfigError("invalid_config")
        result[key] = value
    return result


def _reject_number(_value):
    # Schema v1 has no floating-point fields, including exponent notation.
    raise QBittorrentConfigError("invalid_config")


def _parse_config(raw):
    try:
        data = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_keys,
                          parse_float=_reject_number, parse_constant=_reject_number)
        if (type(data) is not dict or data.keys() != _FIELDS
                or type(data["schema_version"]) is not int or data["schema_version"] != 1):
            raise QBittorrentConfigError("invalid_config")
        username, password, timeout = data["username"], data["password"], data["timeout_seconds"]
        if type(timeout) is not int or not 1 <= timeout <= 30:
            raise QBittorrentConfigError("invalid_config")
        for credential in (username, password):
            if type(credential) is not str or not credential or "\0" in credential:
                raise QBittorrentConfigError("invalid_config")
            credential.encode("utf-8")
    except (ValueError, RecursionError):
        raise QBittorrentConfigError("invalid_config") from None
    return QBittorrentConfig(username, password, timeout)


def _verify_file(fd, uid):
    info = os.fstat(fd)
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != uid or info.st_nlink != 1
            or stat.S_IMODE(info.st_mode) not in (0o400, 0o600)):
        raise QBittorrentConfigError("unsafe_permissions")
    if not 0 < info.st_size <= CONFIG_LIMIT:
        raise QBittorrentConfigError("invalid_config")


def load_qbittorrent_config(config_root: str | None) -> QBittorrentConfig:
    """Open and validate the private profile beneath the trusted fnOS root."""
    if type(config_root) is not str or not os.path.isabs(config_root) or "\0" in config_root:
        raise QBittorrentConfigError("invalid_config_root")
    uid = os.geteuid()
    directory_flags = os.O_RDONLY | os.O_DIRECTORY
    try:
        with ExitStack() as stack:
            # fnOS can expose the trusted configuration root as its etc symlink.
            try:
                root = os.open(config_root, directory_flags)
            except (OSError, ValueError):
                raise QBittorrentConfigError("invalid_config_root") from None
            stack.callback(os.close, root)

            directory = os.open("qbittorrent-private", directory_flags | os.O_NOFOLLOW, dir_fd=root)
            stack.callback(os.close, directory)
            info = os.fstat(directory)
            if not stat.S_ISDIR(info.st_mode) or info.st_uid != uid or stat.S_IMODE(info.st_mode) != 0o700:
                raise QBittorrentConfigError("unsafe_permissions")

            file_flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
            fd = os.open("connection.json", file_flags, dir_fd=directory)
            stack.callback(os.close, fd)
            _verify_file(fd, uid)
            with os.fdopen(fd, "rb", closefd=False) as source:
                raw = source.read(CONFIG_LIMIT + 1)
            if not 0 < len(raw) <= CONFIG_LIMIT:
                raise QBittorrentConfigError("invalid_config")
            _verify_file(fd, uid)
    except FileNotFoundError:
        raise QBittorrentConfigError("missing_config") from None
    except OSError as error:
        if error.errno in (errno.ELOOP, errno.ENOTDIR, errno.EACCES, errno.EPERM):
            raise QBittorrentConfigError("unsafe_permissions") from None
        raise QBittorrentConfigError("configuration_unavailable") from None
    return _parse_config(raw)
