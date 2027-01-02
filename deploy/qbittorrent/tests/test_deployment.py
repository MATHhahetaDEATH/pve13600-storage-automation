import copy
import io
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from types import SimpleNamespace
import unittest
from unittest.mock import patch

DEPLOY = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(DEPLOY))
import guard
import preflight


SOURCE = "//fixture.invalid/array data"
UUID = "00000000-0000-0000-0000-000000000001"
ROOT = "1 9 8:1 / / rw - ext4 /dev/fixture-root rw\n"
HOST_ARRAY = "2 1 0:53 / /mnt/array rw - cifs //fixture.invalid/array\\040data rw\n"
HOST_VOLUME = "3 1 8:2 / /mnt/local rw - ext4 /dev/fixture-volume rw\n"
NSFS = "4 1 0:4 net:[123456789] /run/netns/fixture rw - nsfs nsfs rw\n"
CONTAINER_ARRAY = HOST_ARRAY.replace("2 1", "22 1").replace("/ /mnt/array", "/torrents /downloads/array")
CONTAINER_VOLUME = HOST_VOLUME.replace("3 1", "33 1").replace("/ /mnt/local", "/qbt /config")
CONFIG = {
    "version": 1, "image": "qbittorrentofficial/qbittorrent-nox:5.3.2-1@sha256:" + "a" * 64,
    "uid": 1234, "gid": 1235, "webui_port": 18080, "legal_notice": "confirm",
    "array": {"mountpoint": "/mnt/array", "source": SOURCE},
    "config_volume": {"mountpoint": "/mnt/local", "directory": "/mnt/local/qbt",
                      "source": "/dev/fixture-volume", "uuid": UUID},
}
EXPECT = {
    "version": 1, "uid": 1234, "gid": 1235,
    "download": {"device": "0:53", "source": SOURCE, "root": "/torrents", "inode": 200},
    "config": {"device": "8:2", "source": "/dev/fixture-volume", "root": "/qbt", "inode": 300},
}
SETTINGS = rb"""[BitTorrent]
Session\DefaultSavePath=/downloads/array
Session\TempPathEnabled=false
[Meta]
MigrationVersion=12
[WebUI]
Port=8080
"""
WEBUI_SETTINGS = {
    b"LocalHostAuth": b"true",
    b"AuthSubnetWhitelistEnabled": b"false",
    b"CSRFProtection": b"true",
    b"HostHeaderValidation": b"true",
    b"ClickjackingProtection": b"true",
    b"UseUPnP": b"false",
}


class MountTests(unittest.TestCase):
    def test_nsfs_net_root_is_retained(self):
        mount = guard.parse_mountinfo(ROOT + NSFS)[4]
        self.assertEqual(mount, guard.Mount(4, 1, "0:4", "net:[123456789]", "/run/netns/fixture",
                                          frozenset({"rw"}), (), "nsfs", "nsfs", frozenset({"rw"})))
        self.assertFalse(guard.canonical(mount.root))
        self.assertEqual(guard.exact_mount(guard.parse_mountinfo(ROOT + NSFS), mount.point), mount)

    def test_multiple_nsfs_records_coexist_with_other_mounts(self):
        second = NSFS.replace("4 1 ", "5 1 ").replace("123456789", "12345678901234567890").replace("fixture rw", "second rw")
        other = "6 1 0:6 / /run/fixture-tmp rw - tmpfs tmpfs rw\n"
        mounts = guard.parse_mountinfo(ROOT + HOST_ARRAY + HOST_VOLUME + NSFS + second + other)
        self.assertEqual(set(mounts), {1, 2, 3, 4, 5, 6})
        self.assertEqual(mounts[5].root, "net:[12345678901234567890]")
        self.assertEqual([mounts[mid].fstype for mid in (2, 3, 4, 5, 6)],
                         ["cifs", "ext4", "nsfs", "nsfs", "tmpfs"])

    def test_non_path_root_is_exclusive_to_nsfs_net(self):
        for fstype in ("cifs", "ext4", "unknown", "NSFS"):
            with self.subTest(fstype=fstype), self.assertRaisesRegex(guard.Rejected, "invalid_mountinfo"):
                guard.parse_mountinfo(ROOT + NSFS.replace(" - nsfs ", f" - {fstype} "))

    def test_nsfs_invalid_roots_are_rejected(self):
        for root in ("net:[]", "net:[0]", "net:[-1]", "net:[abc]", "net:[01]", "net:123", "net:[123",
                     "net:123]", "net:[123]suffix", "net:[123456789012345678901]", "mnt:[123]", "/a/../b"):
            with self.subTest(root=root), self.assertRaisesRegex(guard.Rejected, "invalid_mountinfo"):
                guard.parse_mountinfo(ROOT + NSFS.replace("net:[123456789]", root))

    def test_nsfs_requires_canonical_target(self):
        for target in ("relative", "/run/../fixture", "/run//fixture", "/run/fixture/", "net:[123]"):
            with self.subTest(target=target), self.assertRaisesRegex(guard.Rejected, "invalid_mountinfo"):
                guard.parse_mountinfo(ROOT + NSFS.replace("/run/netns/fixture", target))

    def test_escapes(self):
        line = r"4 1 0:30 /x\040y /a\011b\012c\134d rw - cifs //fixture.invalid/x\040y rw"
        mount = guard.parse_mountinfo(ROOT + line + "\n")[4]
        self.assertEqual((mount.root, mount.point, mount.source),
                         ("/x y", "/a\tb\nc\\d", "//fixture.invalid/x y"))
        self.assertEqual(guard.unescape(r"\134040"), r"\040")

    def test_malformed_input(self):
        for data in ("", ROOT.rstrip(), ROOT + ROOT, ROOT.replace(" - ", " "),
                     ROOT.replace("8:1", "8:no"), ROOT.replace("/dev/", r"/dev/\999"),
                     ROOT.replace(" / / ", " / /x/../y "), ROOT.replace(" rw - ", " rw,,ro - ")):
            with self.subTest(data=data), self.assertRaisesRegex(guard.Rejected, "invalid_mountinfo"):
                guard.parse_mountinfo(data)

    def test_fd_id_and_device_must_both_match(self):
        mount = guard.parse_mountinfo(ROOT + HOST_ARRAY)[2]
        for fdinfo, device, code in (
            (b"mnt_id:\t2\n", (0, 53), None), (b"mnt_id:\t4\n", (0, 53), "mount_fd_mismatch"),
            (b"mnt_id:\t2\n", (0, 54), "mount_fd_mismatch"), (b"pos:\t0\n", (0, 53), "invalid_fdinfo"),
            (b"mnt_id:\t2\nmnt_id:\t2\n", (0, 53), "invalid_fdinfo"),
        ):
            with self.subTest(fdinfo=fdinfo, device=device), patch("guard.open", return_value=io.BytesIO(fdinfo)), \
                    patch("guard.os.fstat", return_value=SimpleNamespace(st_dev=os.makedev(*device))):
                if code:
                    with self.assertRaisesRegex(guard.Rejected, code):
                        guard.verify_fd(4, mount)
                else:
                    self.assertIsNotNone(guard.verify_fd(4, mount))

    def test_local_block_device_must_match(self):
        mount = guard.parse_mountinfo(ROOT + HOST_VOLUME)[3]
        expected = SimpleNamespace(st_mode=stat.S_IFBLK, st_rdev=os.makedev(8, 2))
        for mode, dev, code in ((stat.S_IFBLK, (8, 2), None),
                                (stat.S_IFBLK, (8, 7), "config_block_device_mismatch"),
                                (stat.S_IFREG, (8, 2), "invalid_config_block_device")):
            uuid_device = SimpleNamespace(st_mode=mode, st_rdev=os.makedev(*dev))
            with self.subTest(dev=dev, mode=mode), patch("preflight.os.stat", side_effect=[expected, uuid_device]) as check:
                if code:
                    with self.assertRaisesRegex(guard.Rejected, code):
                        preflight.verify_local_device(mount, UUID)
                else:
                    preflight.verify_local_device(mount, UUID)
                self.assertEqual([call.args[0] for call in check.call_args_list],
                                 ["/dev/fixture-volume", f"/dev/disk/by-uuid/{UUID}"])


class HostTests(unittest.TestCase):
    def setUp(self):
        self.temp = self.enterContext(tempfile.TemporaryDirectory(dir=DEPLOY))
        base = Path(self.temp).resolve()
        self.array = base / "array"
        self.volume = base / "volume"
        self.profile = self.volume / "qbt"
        self.settings = self.profile / "qBittorrent/config/qBittorrent.conf"
        (self.array / "torrents").mkdir(parents=True)
        self.settings.parent.mkdir(parents=True)
        for path in (self.profile, self.settings.parent, self.settings.parent.parent):
            path.chmod(0o700)
        self.settings.write_bytes(SETTINGS)
        self.settings.chmod(0o600)
        self.config = copy.deepcopy(CONFIG)
        actual_ids = (os.getuid(), os.getgid())
        fixture_ids = tuple(number or fallback for number, fallback in zip(actual_ids, (1234, 1235)))
        self.config.update(uid=fixture_ids[0], gid=fixture_ids[1])
        if fixture_ids != actual_ids:
            # Exercise the same permission check when tests run as root, with
            # synthetic non-root service ownership and real temporary modes.
            require_private = guard.require_private

            def check_fixture_permissions(info, uid, gid, *modes):
                mapped_ids = tuple(actual if expected == fixture else expected
                                   for actual, expected, fixture in zip(actual_ids, (uid, gid), fixture_ids))
                require_private(info, *mapped_ids, *modes)

            self.enterContext(patch("guard.require_private", check_fixture_permissions))
        self.config["array"]["mountpoint"] = str(self.array)
        self.config["config_volume"].update(mountpoint=str(self.volume), directory=str(self.profile))
        self.array_line = HOST_ARRAY.replace("/mnt/array", str(self.array))
        self.volume_line = HOST_VOLUME.replace("/mnt/local", str(self.volume))
        self.read_mounts = self.enterContext(patch("preflight.read_mounts"))
        self.read_mounts.return_value = guard.parse_mountinfo(ROOT + self.array_line + self.volume_line)
        self.enterContext(patch("preflight.verify_local_device"))
        self.enterContext(patch("preflight.verify_fd", side_effect=lambda fd, mount: os.fstat(fd)))
        self.enterContext(patch("guard.verify_fd", side_effect=lambda fd, mount: os.fstat(fd)))

    def test_host_binds_actual_directories(self):
        expect = preflight.host_check(self.config)
        self.assertEqual(expect["download"], {**EXPECT["download"], "inode": (self.array / "torrents").stat().st_ino})
        self.assertEqual(expect["config"], {**EXPECT["config"], "inode": self.profile.stat().st_ino})

    def test_unrelated_nsfs_does_not_block_host_check(self):
        expected = preflight.host_check(self.config)
        self.read_mounts.return_value = guard.parse_mountinfo(ROOT + self.array_line + self.volume_line + NSFS)
        self.assertEqual(preflight.host_check(self.config), expected)

    def test_nsfs_under_host_config_is_rejected(self):
        nested = NSFS.replace("4 1 ", "4 3 ").replace("/run/netns/fixture", str(self.profile / "namespace"))
        self.read_mounts.return_value = guard.parse_mountinfo(ROOT + self.array_line + self.volume_line + nested)
        with self.assertRaisesRegex(guard.Rejected, "nested_mount"):
            preflight.host_check(self.config)

    def test_missing_mount_with_local_directory(self):
        self.read_mounts.return_value = guard.parse_mountinfo(ROOT + self.volume_line)
        with self.assertRaisesRegex(guard.Rejected, "missing_mount"):
            preflight.host_check(self.config)

    def test_missing_and_symlinked_download_directory(self):
        torrents = self.array / "torrents"
        torrents.rmdir()
        with self.assertRaises(FileNotFoundError):
            preflight.host_check(self.config)
        self.assertFalse(torrents.exists())
        torrents.symlink_to(self.profile, target_is_directory=True)
        with self.assertRaises(OSError):
            preflight.host_check(self.config)

    def test_symlink_component_and_settings_file_rejected(self):
        alias = self.volume / "alias"
        alias.symlink_to(self.profile, target_is_directory=True)
        self.config["config_volume"]["directory"] = str(alias)
        with self.assertRaises(OSError):
            preflight.host_check(self.config)
        self.config["config_volume"]["directory"] = str(self.profile)
        original = self.settings.rename(self.settings.with_suffix(".fixture"))
        self.settings.symlink_to(original)
        with self.assertRaisesRegex(guard.Rejected, "unsafe_file"):
            preflight.host_check(self.config)

    def test_profile_privacy_and_recovery(self):
        with self.assertRaisesRegex(guard.Rejected, "unsafe_config_permissions"):
            preflight.host_check({**self.config, "uid": self.config["uid"] + 1})
        for path, unsafe, safe in ((self.profile, 0o750, 0o700), (self.settings, 0o604, 0o600)):
            with self.subTest(path=path):
                path.chmod(unsafe)
                with self.assertRaisesRegex(guard.Rejected, "unsafe_config_permissions"):
                    preflight.host_check(self.config)
                path.chmod(safe)
        self.settings.with_name("qBittorrent_new.conf").touch()
        with self.assertRaisesRegex(guard.Rejected, "qbt_recovery_config_present"):
            preflight.host_check(self.config)

    def test_settings_file_mode_and_single_link(self):
        for mode in (0o600, 0o700):
            self.settings.chmod(mode)
            preflight.host_check(self.config)
        for mode in (0o640, 0o601, 0o4600, 0o2600, 0o1600):
            with self.subTest(mode=oct(mode)), self.assertRaisesRegex(guard.Rejected, "unsafe_config_permissions"):
                self.settings.chmod(mode)
                preflight.host_check(self.config)
        self.settings.chmod(0o600)
        os.link(self.settings, self.settings.with_suffix(".hardlink"))
        with self.assertRaisesRegex(guard.Rejected, "unsafe_file"):
            preflight.host_check(self.config)

    def test_mount_replacement_rejected(self):
        self.read_mounts.side_effect = [self.read_mounts.return_value,
            guard.parse_mountinfo(ROOT + self.array_line.replace("2 1 ", "44 1 ") + self.volume_line)]
        with self.assertRaisesRegex(guard.Rejected, "mount_changed"):
            preflight.host_check(self.config)

    def test_private_config_file_and_schema(self):
        with self.assertRaisesRegex(guard.Rejected, "config_must_be_outside_repository"):
            preflight.load_config(str(Path(self.temp) / "operator.json"))
        # Treat the temporary fixture as external without leaving the workspace.
        with patch("preflight.REPO", Path(self.temp) / "mock-repo"):
            path = Path(self.temp) / "operator.json"
            with self.assertRaisesRegex(guard.Rejected, "private_config_missing"):
                preflight.load_config(str(path))
            path.write_text(json.dumps(CONFIG), encoding="utf-8")
            path.chmod(0o644)
            with self.assertRaisesRegex(guard.Rejected, "unsafe_private_config"):
                preflight.load_config(str(path))
            path.chmod(0o600)
            self.assertEqual(preflight.load_config(str(path)), CONFIG)
            for data in ('{"version":1,"version":1}', '{"version":NaN}', '{', json.dumps({**CONFIG, "version": True})):
                path.write_text(data, encoding="utf-8")
                with self.subTest(data=data[:32]), self.assertRaises(guard.Rejected):
                    preflight.load_config(str(path))

    def test_invalid_config_values(self):
        for changes in ({"uid": 0}, {"gid": True}, {"webui_port": 65536}, {"legal_notice": ""},
                        {"image": "qbittorrentofficial/qbittorrent-nox:5.3.2-1"}, {"extra": None},
                        {"array": {**CONFIG["array"], "mountpoint": "/mnt/../array"}},
                        {"config_volume": {**CONFIG["config_volume"], "directory": "/mnt/local-sibling/qbt"}}):
            with self.subTest(changes=changes), self.assertRaises(guard.Rejected):
                preflight.validate_config({**CONFIG, **changes})

    def test_rejects_whole_config_volume_and_host_root(self):
        for changes in ({"mountpoint": "/"}, {"directory": "/mnt/local"},
                        {"mountpoint": "/run", "directory": preflight.LOCK_DIR}):
            volume = {**CONFIG["config_volume"], **changes}
            with self.subTest(changes=changes), self.assertRaisesRegex(guard.Rejected, "unsafe_storage_paths"):
                preflight.validate_config({**CONFIG, "config_volume": volume})


class ContainerTests(unittest.TestCase):
    def setUp(self):
        self.uid = self.enterContext(patch("guard.os.getresuid", return_value=(1234,) * 3, create=True))
        self.gid = self.enterContext(patch("guard.os.getresgid", return_value=(1235,) * 3, create=True))
        self.mounts = self.enterContext(patch("guard.read_mounts"))
        self.set_mounts()

        @contextmanager
        def open_directory(path):
            yield {guard.CONFIG: 300, guard.DOWNLOAD: 200}[path]

        self.enterContext(patch("guard.directory", open_directory))
        self.fd = self.enterContext(patch("guard.verify_fd", side_effect=lambda fd, mount: SimpleNamespace(st_ino=fd)))
        self.profile = self.enterContext(patch("guard.verify_profile"))
        self.access = self.enterContext(patch("guard.os.access", return_value=True))

    def set_mounts(self, array=CONTAINER_ARRAY, volume=CONTAINER_VOLUME, extra=""):
        self.mounts.return_value = guard.parse_mountinfo(ROOT + array + volume + extra)

    def test_correct_mounts_with_container_local_mount_ids(self):
        guard.container_check(EXPECT)
        self.assertEqual([call.args[1].mid for call in self.fd.call_args_list], [22, 33])
        self.profile.assert_called_once()

    def test_nsfs_cannot_replace_stack_or_nest_protected_mounts(self):
        for point, parent, field in ((guard.DOWNLOAD, 22, "array"), (guard.CONFIG, 33, "volume")):
            replacement = NSFS.replace("/run/netns/fixture", point)
            cases = (
                ({field: replacement}, "mount_identity_mismatch"),
                ({"extra": replacement.replace("4 1 ", f"4 {parent} ")}, "stacked_mount"),
                ({"extra": replacement.replace("4 1 ", f"4 {parent} ").replace(point, point + "/namespace")}, "nested_mount"),
            )
            for changes, code in cases:
                self.set_mounts(**changes)
                with self.subTest(point=point, code=code), self.assertRaisesRegex(guard.Rejected, code):
                    guard.container_check(EXPECT)

    def test_wrong_download_mount_identity(self):
        for before, after in ((" cifs ", " ext4 "), (" cifs ", " overlay "), (" cifs ", " tmpfs "),
                              ("fixture.invalid", "wrong.invalid"), ("/torrents ", "/elsewhere "),
                              (" 0:53 ", " 0:54 "), (" rw - ", " ro - "), (" rw\n", " ro\n"),
                              (" rw - ", " rw shared:3 - ")):
            self.set_mounts(array=CONTAINER_ARRAY.replace(before, after))
            with self.subTest(after=after), self.assertRaises(guard.Rejected):
                guard.container_check(EXPECT)

    def test_missing_config_wrong_config_and_replaced_directory(self):
        for volume in ("", CONTAINER_VOLUME.replace("/qbt ", "/wrong "),
                       CONTAINER_VOLUME.replace("/dev/fixture-volume", "/dev/wrong")):
            self.set_mounts(volume=volume)
            with self.subTest(volume=volume), self.assertRaises(guard.Rejected):
                guard.container_check(EXPECT)
        self.set_mounts()
        self.fd.side_effect = None
        self.fd.return_value = SimpleNamespace(st_ino=500)
        with self.assertRaisesRegex(guard.Rejected, "bind_identity_mismatch"):
            guard.container_check(EXPECT)

    def test_stacked_hidden_and_nested_mounts(self):
        for extra, code in (
            (CONTAINER_ARRAY.replace("22 1 ", "77 22 "), "stacked_mount"),
            ("77 1 0:50 / /downloads rw - tmpfs tmpfs rw\n", "ambiguous_mount"),
            ("77 22 0:50 / /downloads/array/nested rw - tmpfs tmpfs rw\n", "nested_mount"),
            ("77 33 0:50 / /config/nested rw - tmpfs tmpfs rw\n", "nested_mount"),
        ):
            self.set_mounts(extra=extra)
            with self.subTest(extra=extra), self.assertRaisesRegex(guard.Rejected, code):
                guard.container_check(EXPECT)
        self.set_mounts(array=CONTAINER_ARRAY.replace("22 1 ", "22 77 "),
                        extra="77 1 0:50 / /downloads rw - tmpfs tmpfs rw\n")
        with self.assertRaisesRegex(guard.Rejected, "overlapping_mount"):
            guard.container_check(EXPECT)

    def test_uid_gid_and_access(self):
        for mocked_id in (self.uid, self.gid):
            mocked_id.side_effect = [(0,) * 3, mocked_id.return_value]
            with self.assertRaisesRegex(guard.Rejected, "unexpected_container_user"):
                guard.container_check(EXPECT)
            mocked_id.side_effect = None
        self.access.return_value = False
        with self.assertRaisesRegex(guard.Rejected, "download_access_denied"):
            guard.container_check(EXPECT)

    def test_exec_is_reached_only_after_verification(self):
        with patch("guard.os.execv") as execv, patch("guard.sys.argv", ["/qbt-guard.py"]), \
                patch.dict(os.environ, {"QBT_LEGAL_NOTICE": "confirm", "QBT_GUARD_EXPECT": json.dumps(EXPECT)}), \
                redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()) as stderr:
            guard.main()
            execv.assert_called_once_with("/entrypoint.sh", ["/entrypoint.sh"])
            execv.reset_mock()
            os.environ["QBT_GUARD_EXPECT"] = json.dumps(EXPECT)
            self.set_mounts(array="")
            self.assertEqual(guard.main(), 1)
            execv.assert_not_called()
            self.assertEqual(json.loads(stderr.getvalue())["code"], "missing_mount")


class SettingsTests(unittest.TestCase):
    def test_first_start_and_normal_restart_migration_version(self):
        first_start = SETTINGS + b"".join(key + b"=" + value + b"\n" for key, value in WEBUI_SETTINGS.items())
        normal_restart = first_start + b"Username=fixture\n"
        for config in (first_start, normal_restart):
            guard.verify_settings(config)
        for version in (b"9999", b"11", b"13"):
            with self.subTest(version=version), self.assertRaisesRegex(guard.Rejected, "unsafe_qbt_settings"):
                guard.verify_settings(first_start.replace(b"MigrationVersion=12", b"MigrationVersion=" + version))

    def test_webui_safe_defaults_and_explicit_unsafe_values(self):
        guard.verify_settings(SETTINGS)
        for key, safe in WEBUI_SETTINGS.items():
            opposite = b"false" if safe == b"true" else b"true"
            for unsafe in (opposite, b"", b"invalid", b"0", b"1", b'"' + safe + b'"'):
                with self.subTest(key=key, value=unsafe), self.assertRaisesRegex(guard.Rejected, "unsafe_webui_settings"):
                    guard.verify_settings(SETTINGS + key + b"=" + unsafe + b"\n")

    def test_webui_alias_and_duplicate_settings_are_rejected(self):
        for tail, code in (
            (b"[General]\nWebUI\\LocalHostAuth=false\n", "unsafe_webui_settings"),
            (b"LocalHostAuth=true\n[General]\nWebUI\\LocalHostAuth=false\n", "invalid_qbt_config"),
            (b"LocalHostAuth=true\nLocalHostAuth=false\n", "invalid_qbt_config"),
            (b"Local%48ostAuth=false\n", "invalid_qbt_config"),
        ):
            with self.subTest(tail=tail), self.assertRaisesRegex(guard.Rejected, code):
                guard.verify_settings(SETTINGS + tail)

    def test_valid_settings_and_opaque_values(self):
        guard.verify_settings(SETTINGS)
        guard.verify_settings((SETTINGS + rb'Example="safe; opaque"' + b"\n").replace(b"\n", b"\r\n"))

    def test_invalid_default_temp_and_qt_aliases(self):
        for data in (SETTINGS.replace(b"/downloads/array", b"/downloads"), SETTINGS.replace(b"false", b"true"),
                     SETTINGS.replace(b"false", b'"false"'),
                     SETTINGS + rb"[General]" + b"\n" + rb"BitTorrent\Session\DefaultSavePath=/downloads" + b"\n",
                     SETTINGS.replace(b"Port=8080", b"Port=8080\\"),
                     SETTINGS + b"foo%=bad\n", b""):
            with self.subTest(data=data), self.assertRaises(guard.Rejected):
                guard.verify_settings(data)


class LaunchTests(unittest.TestCase):
    def test_check_is_read_only_and_start_requires_check_success(self):
        with patch("preflight.sys.platform", "linux"), patch("preflight.load_config", return_value=CONFIG), \
                patch("preflight.startup_lock") as lock, \
                patch("preflight.host_check", return_value=EXPECT) as check, \
                patch("preflight.compose_start") as start, redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            self.assertEqual(preflight.main(["check", "/fixture.json"]), 0)
            start.assert_not_called()
            lock.assert_not_called()
            check.side_effect = guard.Rejected("missing_mount")
            self.assertEqual(preflight.main(["start", "/fixture.json"]), 1)
            start.assert_not_called()
            check.side_effect = None
            self.assertEqual(preflight.main(["start", "/fixture.json"]), 0)
            start.assert_called_once_with(CONFIG, EXPECT)

    def test_start_refuses_existing_and_failed_docker_queries(self):
        for results in ([SimpleNamespace(stdout=b"fixture\n")],
                        [SimpleNamespace(stdout=b""), SimpleNamespace(stdout=b"fixture\n")]):
            with patch("preflight.subprocess.run", side_effect=results) as run:
                with self.assertRaisesRegex(guard.Rejected, "container_already_exists"):
                    preflight.compose_start(CONFIG, EXPECT)
                self.assertEqual(run.call_count, len(results))
        with patch("preflight.subprocess.run", side_effect=subprocess.CalledProcessError(1, ["docker"])) as run:
            with self.assertRaises(subprocess.CalledProcessError):
                preflight.compose_start(CONFIG, EXPECT)
            run.assert_called_once()

    def test_launch_is_fixed_and_passes_fresh_observation(self):
        with patch("preflight.subprocess.run", return_value=SimpleNamespace(stdout=b"")) as run:
            with patch.dict(os.environ, {"DOCKER_HOST": "mock", "COMPOSE_FILE": "mock", "QBT_IMAGE": "mock"}):
                preflight.compose_start(CONFIG, EXPECT)
        self.assertEqual(run.call_count, 3)
        args, kw = run.call_args
        self.assertEqual(args[0], preflight.COMPOSE + ["up", "--detach", "--no-deps", "--no-recreate",
                                                        "--no-build", "--pull", "never", "qbittorrent"])
        self.assertFalse(kw.get("shell", False))
        self.assertNotIn("DOCKER_HOST", kw["env"])
        self.assertNotIn("COMPOSE_FILE", kw["env"])
        self.assertEqual(kw["env"]["QBT_IMAGE"], CONFIG["image"])
        self.assertEqual(json.loads(kw["env"]["QBT_GUARD_EXPECT"]), EXPECT)

    def test_compose_static_safety_contract(self):
        template = (DEPLOY / "compose.yaml").read_text(encoding="utf-8")
        for snippet in ('restart: "no"', "pull_policy: never", "read_only: true", "cap_drop: [ALL]",
                        "no-new-privileges:true", "host_ip: 127.0.0.1", "stop_grace_period: 30m",
                        "size=64m", "entrypoint: [/sbin/tini, -g, --,", "QBT_LEGAL_NOTICE: \"${QBT_LEGAL_NOTICE:?"):
            self.assertIn(snippet, template)
        self.assertEqual(template.count("create_host_path: false"), 3)
        self.assertEqual(template.count("propagation: rprivate"), 3)
        self.assertNotIn("privileged:", template)
        self.assertNotIn("network_mode:", template)
        self.assertNotIn("docker.sock", template)


class StartupLockTests(unittest.TestCase):
    def setUp(self):
        parent = Path(self.enterContext(tempfile.TemporaryDirectory(dir=DEPLOY))).resolve()
        self.lock_dir = parent / "fixture-lock"
        self.lock_dir.mkdir(mode=0o700)
        self.lock_file = self.lock_dir / preflight.LOCK_FILE
        self.config = {**CONFIG, "uid": os.geteuid() + 1}
        self.enterContext(patch("preflight.LOCK_DIR", str(self.lock_dir)))

        parent_info = parent.stat()
        fstat = os.fstat

        def fixture_fstat(fd):
            info = fstat(fd)
            if (info.st_dev, info.st_ino) == (parent_info.st_dev, parent_info.st_ino):
                return SimpleNamespace(st_uid=0, st_mode=info.st_mode)
            return info

        self.enterContext(patch("preflight.os.fstat", side_effect=fixture_fstat))

    def test_second_start_is_rejected_before_host_or_docker_checks(self):
        with preflight.startup_lock(self.config), patch("preflight.sys.platform", "linux"), \
                patch("preflight.load_config", return_value=self.config), patch("preflight.host_check") as host, \
                patch("preflight.subprocess.run") as docker, redirect_stderr(io.StringIO()) as stderr:
            self.assertEqual(preflight.main(["start", "/fixture.json"]), 1)
            self.assertEqual(json.loads(stderr.getvalue())["code"], "start_lock_busy")
            host.assert_not_called()
            docker.assert_not_called()
        with preflight.startup_lock(self.config):
            self.assertEqual(stat.S_IMODE(self.lock_file.stat().st_mode), 0o600)

    def test_lock_covers_host_check_queries_and_compose_submission(self):
        def assert_locked(result):
            with self.assertRaisesRegex(guard.Rejected, "start_lock_busy"), preflight.startup_lock(self.config):
                self.fail("startup lock was released before submission")
            return result

        with patch("preflight.sys.platform", "linux"), patch("preflight.load_config", return_value=self.config), \
                patch("preflight.host_check", side_effect=lambda config: assert_locked(EXPECT)) as host, \
                patch("preflight.subprocess.run", side_effect=lambda *a, **kw: assert_locked(SimpleNamespace(stdout=b""))) as docker, \
                redirect_stdout(io.StringIO()):
            self.assertEqual(preflight.main(["start", "/fixture.json"]), 0)
            host.assert_called_once_with(self.config)
            self.assertEqual(docker.call_count, 3)

    def test_unsafe_lock_directory_and_file(self):
        self.lock_dir.chmod(0o770)
        with self.assertRaisesRegex(guard.Rejected, "unsafe_start_lock_directory"), preflight.startup_lock(self.config):
            self.fail("accepted an unsafe lock directory")
        self.lock_dir.chmod(0o700)
        for create in (lambda: self.lock_file.symlink_to("missing"), lambda: os.mkfifo(self.lock_file),
                       lambda: self.lock_file.touch(mode=0o400)):
            create()
            with self.assertRaisesRegex(guard.Rejected, "unsafe_start_lock_file"), preflight.startup_lock(self.config):
                self.fail("accepted an unsafe lock file")
            self.lock_file.unlink()


if __name__ == "__main__":
    unittest.main()
