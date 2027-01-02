"""Linux mount verification shared by preflight and the container entrypoint."""

import json
import os
import re
import stat
import sys
from contextlib import contextmanager
from dataclasses import dataclass


DOWNLOAD = "/downloads/array"
CONFIG = "/config"
MAX_SETTINGS = 256 * 1024
MAX_JSON = 16 * 1024
DEVICE = re.compile(r"(?:0|[1-9][0-9]{0,9}):(?:0|[1-9][0-9]{0,9})")
ESCAPES = {"040": " ", "011": "\t", "012": "\n", "134": "\\"}
MIGRATION_VERSION = "12"
# Defaults in qBittorrent release-5.3.2 src/base/preferences.cpp.
WEBUI_DEFAULTS = {
    "LocalHostAuth": "true",
    "AuthSubnetWhitelistEnabled": "false",
    "CSRFProtection": "true",
    "HostHeaderValidation": "true",
    "ClickjackingProtection": "true",
    "UseUPnP": "false",
}


class Rejected(Exception):
    """The message must be a fixed diagnostic code, never input data."""


def report(phase, status, code=None):
    result = {"phase": phase, "status": status}
    if code is not None:
        result["code"] = code
    print(json.dumps(result), file=sys.stderr if code else sys.stdout, flush=True)


def keys(obj, expected):
    if type(obj) is not dict or set(obj) != set(expected.split()):
        raise Rejected("invalid_schema")


def integer(value, low=1, high=2**32 - 2):
    if type(value) is not int or not low <= value <= high:
        raise Rejected("invalid_integer")


def text(value):
    if not isinstance(value, str) or not value or len(value) > 1024 or not value.isprintable():
        raise Rejected("invalid_text")


def decode_json(data):
    def unique(pairs):
        result = dict(pairs)
        if len(result) != len(pairs):
            raise Rejected("duplicate_json_key")
        return result

    def bad_constant(_):
        raise Rejected("invalid_json")

    if len(data) > MAX_JSON:
        raise Rejected("invalid_json")
    try:
        if isinstance(data, bytes):
            data = data.decode("utf-8")
        return json.loads(data, object_pairs_hook=unique, parse_constant=bad_constant)
    except (ValueError, RecursionError):
        raise Rejected("invalid_json") from None


def canonical(path):
    return path == "/" or (
        path.startswith("/") and all(part not in ("", ".", "..") for part in path[1:].split("/"))
    )


def path_value(value):
    text(value)
    if not canonical(value):
        raise Rejected("invalid_path")


def below(path, parent):
    return path != parent and path.startswith(parent.rstrip("/") + "/")


def unescape(token):
    def replace(match):
        escaped = match[0][1:]
        if escaped not in ESCAPES:
            raise Rejected("invalid_mountinfo")
        return ESCAPES[escaped]

    return re.sub(r"\\[0-7]{3}|\\", replace, token)


@dataclass(frozen=True)
class Mount:
    mid: int
    parent: int
    device: str
    root: str
    point: str
    options: frozenset
    optional: tuple
    fstype: str
    source: str
    super_options: frozenset


def parse_mountinfo(data):
    def options(field):
        parts = field.split(",")
        if "" in parts or len(set(parts)) != len(parts):
            raise Rejected("invalid_mountinfo")
        return frozenset(parts)

    mounts = {}
    if not data or not data.endswith("\n"):
        raise Rejected("invalid_mountinfo")
    for line in data[:-1].split("\n"):
        fields = line.split(" ")
        if len(fields) < 10 or any(not item or re.search(r"[\x00-\x20\x7f]", item) for item in fields):
            raise Rejected("invalid_mountinfo")
        try:
            sep = fields.index("-", 6)
        except ValueError:
            raise Rejected("invalid_mountinfo") from None
        if (len(fields) != sep + 4 or not DEVICE.fullmatch(fields[2])
                or not all(re.fullmatch(r"[1-9][0-9]{0,19}", value) for value in fields[:2])):
            raise Rejected("invalid_mountinfo")
        mid, parent = map(int, fields[:2])
        root, point = map(unescape, fields[3:5])
        fstype = fields[sep + 1]
        valid_root = canonical(root) or (fstype == "nsfs" and re.fullmatch(r"net:\[[1-9][0-9]{0,19}\]", root))
        if mid in mounts or not valid_root or not canonical(point):
            raise Rejected("invalid_mountinfo")
        mounts[mid] = Mount(mid, parent, fields[2], root, point, options(fields[5]),
                            tuple(fields[6:sep]), fstype, unescape(fields[sep + 2]),
                            options(fields[sep + 3]))
    return mounts


def limited_read(stream, limit, code):
    data = stream.read(limit + 1)
    if len(data) > limit:
        raise Rejected(code)
    return data


def read_mounts():
    with open("/proc/self/mountinfo", "rb") as stream:
        return parse_mountinfo(os.fsdecode(limited_read(stream, 8 * 1024 * 1024, "invalid_mountinfo")))


def exact_mount(mounts, point, *, no_descendants=True):
    """Require a single visible topology along the path and no nested data mounts."""
    ancestors = {}
    for mount in mounts.values():
        if mount.point == point or below(point, mount.point):
            if mount.point in ancestors:
                raise Rejected("stacked_mount")
            ancestors[mount.point] = mount
        elif no_descendants and below(mount.point, point):
            raise Rejected("nested_mount")
    if point not in ancestors:
        raise Rejected("missing_mount")
    chain = sorted(ancestors.values(), key=lambda mount: len(mount.point))
    if (chain[0].point != "/" or (chain[0].parent in mounts and chain[0].parent != chain[0].mid)
            or any(child.parent != parent.mid for parent, child in zip(chain, chain[1:]))):
        raise Rejected("ambiguous_mount")
    return chain[-1]


def no_submount(mounts, path, anchor):
    if any((m.point == path or below(m.point, path) or below(path, m.point))
           and below(m.point, anchor) for m in mounts.values()):
        raise Rejected("nested_mount")


def require_mount(mount, fstype, source, root, *, private=False):
    if (mount.fstype, mount.source, mount.root) != (fstype, source, root):
        raise Rejected("mount_identity_mismatch")
    if any(flags & {"ro", "rw"} != {"rw"} for flags in (mount.options, mount.super_options)):
        raise Rejected("mount_not_rw")
    if private and mount.optional:
        raise Rejected("mount_not_private")


@contextmanager
def directory(path, parent_fd=None):
    # Open every component without following links. O_PATH avoids opening the
    # directory for data I/O and still supports fstat, fdinfo and relative opens.
    flags = getattr(os, "O_PATH", os.O_RDONLY) | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    if parent_fd is None:
        if not canonical(path):
            raise Rejected("invalid_path")
        fd = os.open("/", flags)
        parts = path[1:].split("/") if path != "/" else []
    else:
        parts = path.split("/")
        if any(part in ("", ".", "..") for part in parts):
            raise Rejected("invalid_path")
        fd = os.dup(parent_fd)
    try:
        for part in parts:
            child = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


@contextmanager
def regular_file(name, parent_fd):
    before = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
    if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1:
        raise Rejected("unsafe_file")
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK
    with os.fdopen(os.open(name, flags, dir_fd=parent_fd), "rb") as stream:
        info = os.fstat(stream.fileno())
        if (info.st_dev != before.st_dev or info.st_ino != before.st_ino
                or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1):
            raise Rejected("unsafe_file")
        yield stream, info


def verify_fd(fd, mount):
    with open(f"/proc/self/fdinfo/{fd}", "rb") as stream:
        data = limited_read(stream, 4096, "invalid_fdinfo")
    ids = [line for line in data.splitlines() if line.startswith(b"mnt_id:")]
    if len(ids) != 1 or not re.fullmatch(rb"mnt_id:[ \t]+[1-9][0-9]{0,19}", ids[0]):
        raise Rejected("invalid_fdinfo")
    info = os.fstat(fd)
    device = f"{os.major(info.st_dev)}:{os.minor(info.st_dev)}"
    if int(ids[0].split()[1]) != mount.mid or device != mount.device:
        raise Rejected("mount_fd_mismatch")
    return info


def require_private(info, uid, gid, *modes):
    if (info.st_uid, info.st_gid) != (uid, gid) or stat.S_IMODE(info.st_mode) not in modes:
        raise Rejected("unsafe_config_permissions")


def ini_value(value):
    # Keep Qt value escapes opaque, but reject syntax that could consume the
    # next physical line. The checked settings must still use literal values.
    quoted = False
    escaped = False
    for pos, char in enumerate(value):
        if escaped:
            escaped = False
        elif char == "\\":
            escaped = True
        elif char == '"':
            quoted = not quoted
        elif char == ";" and not quoted:
            return value[:pos].strip(" \t")
    if quoted or escaped:
        raise Rejected("invalid_qbt_config")
    return value.strip(" \t")


def verify_settings(data):
    # A deliberately narrow subset of Qt INI with literal, unambiguous keys.
    try:
        content = data.decode("utf-8")
    except UnicodeError:
        raise Rejected("invalid_qbt_config") from None
    content = content.replace("\r\n", "\n")
    if re.search(r"[\x00-\x08\x0b-\x1f\x7f]", content):
        raise Rejected("invalid_qbt_config")
    section = None
    seen_sections = set()
    settings = {}
    for line in content.split("\n"):
        line = line.lstrip(" \t")
        if not line.strip(" \t") or line.startswith(";"):
            continue
        header = re.fullmatch(r"\[([A-Za-z0-9_-]+)\][ \t]*", line)
        if header is not None:
            section = header[1]
            if section.lower() in seen_sections:
                raise Rejected("invalid_qbt_config")
            seen_sections.add(section.lower())
            continue
        entry = re.fullmatch(r"([A-Za-z0-9_.-]+(?:\\[A-Za-z0-9_.-]+)*)[ \t]*=(.*)", line)
        if section is None or entry is None:
            raise Rejected("invalid_qbt_config")
        # Qt treats [General] as the root group, so a flat key there can
        # otherwise alias a section/key pair.
        key = entry[1] if section.lower() == "general" else f"{section}\\{entry[1]}"
        if key in settings:
            raise Rejected("invalid_qbt_config")
        settings[key] = ini_value(entry[2])
    if (settings.get(r"BitTorrent\Session\DefaultSavePath") != DOWNLOAD
            or settings.get(r"BitTorrent\Session\TempPathEnabled") != "false"
            or settings.get(r"Meta\MigrationVersion") != MIGRATION_VERSION):
        raise Rejected("unsafe_qbt_settings")
    for key, safe_default in WEBUI_DEFAULTS.items():
        if settings.get(f"WebUI\\{key}", safe_default) != safe_default:
            raise Rejected("unsafe_webui_settings")


def verify_profile(config_fd, mount, uid, gid):
    require_private(verify_fd(config_fd, mount), uid, gid, 0o700)
    with directory("qBittorrent", config_fd) as profile_fd:
        require_private(verify_fd(profile_fd, mount), uid, gid, 0o700)
        with directory("config", profile_fd) as settings_fd:
            require_private(verify_fd(settings_fd, mount), uid, gid, 0o700)
            try:
                os.stat("qBittorrent_new.conf", dir_fd=settings_fd, follow_symlinks=False)
            except FileNotFoundError:
                pass
            else:
                raise Rejected("qbt_recovery_config_present")
            with regular_file("qBittorrent.conf", settings_fd) as (stream, info):
                require_private(info, uid, gid, 0o600, 0o700)
                verify_fd(stream.fileno(), mount)
                verify_settings(limited_read(stream, MAX_SETTINGS, "invalid_qbt_config"))


def observation(mount, info, root):
    if info.st_ino <= 0:
        raise Rejected("unknown_inode")
    return {"device": mount.device, "source": mount.source, "root": root, "inode": info.st_ino}


def validate_expect(value):
    keys(value, "version uid gid download config")
    integer(value["version"], 1, 1)
    integer(value["uid"])
    integer(value["gid"])
    for role in ("download", "config"):
        item = value[role]
        keys(item, "device source root inode")
        text(item["device"])
        if not DEVICE.fullmatch(item["device"]):
            raise Rejected("invalid_device")
        text(item["source"])
        path_value(item["root"])
        integer(item["inode"], 1, 2**64 - 1)
    if value["download"]["root"] != "/torrents":
        raise Rejected("invalid_download_root")
    if value["config"]["root"] == "/":
        raise Rejected("invalid_config_root")
    return value


def container_check(expect):
    validate_expect(expect)
    uid, gid = expect["uid"], expect["gid"]
    if os.getresuid() != (uid,) * 3 or os.getresgid() != (gid,) * 3:
        raise Rejected("unexpected_container_user")
    mounts = read_mounts()
    for role, point, fstype in (("download", DOWNLOAD, "cifs"), ("config", CONFIG, "ext4")):
        item = expect[role]
        mount = exact_mount(mounts, point)
        if mounts[mount.parent].point != "/":
            raise Rejected("overlapping_mount")
        require_mount(mount, fstype, item["source"], item["root"], private=True)
        with directory(point) as fd:
            if observation(mount, verify_fd(fd, mount), mount.root) != item:
                raise Rejected("bind_identity_mismatch")
            if role == "config":
                verify_profile(fd, mount, uid, gid)
            elif not os.access(".", os.R_OK | os.W_OK | os.X_OK, dir_fd=fd, effective_ids=True):
                raise Rejected("download_access_denied")
    current = read_mounts()
    for point in (DOWNLOAD, CONFIG):
        mount = exact_mount(current, point)
        if mount != exact_mount(mounts, point) or current[mount.parent].point != "/":
            raise Rejected("mount_changed")


def main():
    try:
        if len(sys.argv) != 1 or os.environ.get("QBT_LEGAL_NOTICE") != "confirm":
            raise Rejected("invalid_container_invocation")
        container_check(decode_json(os.environ.pop("QBT_GUARD_EXPECT", "")))
        report("guard", "verified")
        os.execv("/entrypoint.sh", ["/entrypoint.sh"])
    except Rejected as exc:
        report("guard", "rejected", str(exc))
    except (OSError, NotImplementedError, AttributeError):
        report("guard", "rejected", "system_check_failed")
    return 1


if __name__ == "__main__":
    sys.exit(main())
