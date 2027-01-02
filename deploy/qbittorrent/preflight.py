"""Read-only host check and explicit launch for one local Compose service."""

from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys

from guard import (
    MAX_JSON, Rejected, below, decode_json, directory, exact_mount, integer, keys,
    limited_read, no_submount, observation, path_value, read_mounts, regular_file,
    require_mount, report, text, validate_expect, verify_fd, verify_profile,
)


DEPLOY = Path(__file__).resolve().parent
REPO = DEPLOY.parents[1]
IMAGE = re.compile(r"qbittorrentofficial/qbittorrent-nox:5\.3\.2-1@sha256:[0-9a-f]{64}")
UUID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")
DOCKER = ["docker", "--host", "unix:///var/run/docker.sock"]
COMPOSE = DOCKER + ["compose", "--env-file", "/dev/null", "--project-name", "task003-qbittorrent",
                    "--file", str(DEPLOY / "compose.yaml")]
SERVICE = "qbittorrent"
CONTAINER = "task003-qbittorrent"
LOCK_DIR = "/run/task003-qbittorrent"
LOCK_FILE = "start.lock"


def validate_config(config):
    keys(config, "version image uid gid webui_port legal_notice array config_volume")
    integer(config["version"], 1, 1)
    integer(config["uid"])
    integer(config["gid"])
    integer(config["webui_port"], 1, 65535)
    text(config["image"])
    if not IMAGE.fullmatch(config["image"]):
        raise Rejected("invalid_image")
    if config["legal_notice"] != "confirm":
        raise Rejected("legal_notice_not_confirmed")
    array, volume = config["array"], config["config_volume"]
    keys(array, "mountpoint source")
    keys(volume, "mountpoint source directory uuid")
    for path in (array["mountpoint"], volume["mountpoint"], volume["source"], volume["directory"]):
        path_value(path)
    text(array["source"])
    match = re.fullmatch(r"//([^/\\]+)/([^/\\]+)", array["source"])
    if not match or any(part in (".", "..") for part in match.groups()):
        raise Rejected("invalid_cifs_source")
    text(volume["uuid"])
    if not UUID.fullmatch(volume["uuid"]):
        raise Rejected("invalid_config_uuid")
    array_path, volume_path, config_path = array["mountpoint"], volume["mountpoint"], volume["directory"]
    if (array_path == "/" or volume_path == "/" or not below(volume["source"], "/dev")
            or not below(config_path, volume_path)
            or array_path == config_path or below(config_path, array_path) or below(array_path, config_path)):
        raise Rejected("unsafe_storage_paths")
    for path in (array_path, config_path):
        if path == LOCK_DIR or below(LOCK_DIR, path) or below(path, LOCK_DIR):
            raise Rejected("unsafe_storage_paths")
    return config


def load_config(path):
    path_value(path)
    if path == "/" or below(path, str(REPO)) or path == str(REPO):
        raise Rejected("config_must_be_outside_repository")
    parent, name = os.path.split(path)
    try:
        with directory(parent) as fd, regular_file(name, fd) as (stream, info):
            if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) not in (0o400, 0o600):
                raise Rejected("unsafe_private_config")
            data = limited_read(stream, MAX_JSON, "invalid_json")
    except FileNotFoundError:
        raise Rejected("private_config_missing") from None
    return validate_config(decode_json(data))


def verify_local_device(mount, uuid):
    # The kernel source and independently configured udev UUID alias must
    # resolve to the same block device observed on the ext4 mount.
    for path in (mount.source, f"/dev/disk/by-uuid/{uuid}"):
        device = os.stat(path)
        if not stat.S_ISBLK(device.st_mode):
            raise Rejected("invalid_config_block_device")
        if f"{os.major(device.st_rdev)}:{os.minor(device.st_rdev)}" != mount.device:
            raise Rejected("config_block_device_mismatch")


def host_check(config):
    array, volume = config["array"], config["config_volume"]
    array_path, volume_path, config_path = array["mountpoint"], volume["mountpoint"], volume["directory"]
    download = array_path + "/torrents"
    uid, gid = config["uid"], config["gid"]
    mounts = read_mounts()
    array_mount = exact_mount(mounts, array_path)
    require_mount(array_mount, "cifs", array["source"], "/")
    volume_mount = exact_mount(mounts, volume_path, no_descendants=False)
    require_mount(volume_mount, "ext4", volume["source"], "/")
    no_submount(mounts, config_path, volume_path)
    verify_local_device(volume_mount, volume["uuid"])

    with directory(array_path) as array_fd, directory("torrents", array_fd) as download_fd:
        verify_fd(array_fd, array_mount)
        download_info = verify_fd(download_fd, array_mount)
        relative = config_path[len(volume_path) + 1:]
        with directory(volume_path) as volume_fd, directory(relative, volume_fd) as config_fd:
            verify_fd(volume_fd, volume_mount)
            config_info = verify_fd(config_fd, volume_mount)
            verify_profile(config_fd, volume_mount, uid, gid)
            # Docker receives paths, so verify that they still resolve to
            # the objects pinned by the open descriptors.
            for path, mount, prior in ((download, array_mount, download_info),
                                       (config_path, volume_mount, config_info)):
                with directory(path) as current_fd:
                    if verify_fd(current_fd, mount).st_ino != prior.st_ino:
                        raise Rejected("bind_directory_changed")

        current = read_mounts()
        if (exact_mount(current, array_path) != array_mount
                or exact_mount(current, volume_path, no_descendants=False) != volume_mount):
            raise Rejected("mount_changed")
        no_submount(current, config_path, volume_path)
    return validate_expect({"version": 1, "uid": uid, "gid": gid,
                            "download": observation(array_mount, download_info, "/torrents"),
                            "config": observation(volume_mount, config_info, "/" + relative)})


@contextmanager
def startup_lock(config):
    # The fixed path coordinates all launcher invocations for this service,
    # including those given different private JSON files.
    parent, name = os.path.split(LOCK_DIR)
    uid = os.geteuid()
    if uid == config["uid"]:
        raise Rejected("lock_owner_must_differ_from_service_user")
    with directory(parent) as parent_fd, directory(name, parent_fd) as lock_dir:
        parent_info, info = os.fstat(parent_fd), os.fstat(lock_dir)
        if (parent_info.st_uid != 0 or stat.S_IMODE(parent_info.st_mode) & 0o022
                or info.st_uid != uid or stat.S_IMODE(info.st_mode) != 0o700):
            raise Rejected("unsafe_start_lock_directory")

        def verify_lock_file(info):
            if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                    or info.st_uid != uid or stat.S_IMODE(info.st_mode) != 0o600):
                raise Rejected("unsafe_start_lock_file")

        flags = os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK
        try:
            existing = os.stat(LOCK_FILE, dir_fd=lock_dir, follow_symlinks=False)
        except FileNotFoundError:
            pass
        else:
            verify_lock_file(existing)
        fd = os.open(LOCK_FILE, flags, 0o600, dir_fd=lock_dir)
        try:
            verify_lock_file(os.fstat(fd))
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise Rejected("start_lock_busy") from None
            yield
        finally:
            os.close(fd)


def docker_env(config, expect):
    env = {key: os.environ[key] for key in ("PATH", "HOME") if key in os.environ}
    env.update({
        "QBT_IMAGE": config["image"],
        "QBT_UID": str(config["uid"]),
        "QBT_GID": str(config["gid"]),
        "QBT_LOOPBACK_PORT": str(config["webui_port"]),
        "QBT_LEGAL_NOTICE": config["legal_notice"],
        "QBT_CONFIG_DIR": config["config_volume"]["directory"],
        "QBT_DOWNLOAD_DIR": config["array"]["mountpoint"] + "/torrents",
        "QBT_GUARD_EXPECT": json.dumps(expect, ensure_ascii=True, separators=(",", ":")),
    })
    return env


def compose_start(config, expect):
    env = docker_env(config, expect)
    for command in (
        DOCKER + ["container", "ls", "--all", "--quiet", "--filter", f"name=^/{CONTAINER}$"],
        COMPOSE + ["ps", "--all", "--quiet", SERVICE],
    ):
        result = subprocess.run(command, env=env, cwd=DEPLOY, stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=30, check=True)
        if result.stdout.strip():
            raise Rejected("container_already_exists")
    subprocess.run(COMPOSE + ["up", "--detach", "--no-deps", "--no-recreate", "--no-build", "--pull", "never", SERVICE],
                   env=env, cwd=DEPLOY, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                   stderr=subprocess.DEVNULL, timeout=120, check=True)


def main(argv):
    try:
        if len(argv) != 2 or argv[0] not in ("check", "start"):
            raise Rejected("usage_check_or_start_then_absolute_private_json_path")
        mode, path = argv
        config = load_config(path)
        if sys.platform != "linux":
            raise Rejected("linux_required")
        if mode == "start":
            with startup_lock(config):
                compose_start(config, host_check(config))
        else:
            host_check(config)
        report("preflight", "submitted" if mode == "start" else "verified")
    except Rejected as exc:
        report("preflight", "rejected", str(exc))
        return 1
    except subprocess.SubprocessError:
        report("preflight", "rejected", "docker_command_failed")
        return 1
    except (OSError, NotImplementedError, AttributeError):
        report("preflight", "rejected", "system_check_failed")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
