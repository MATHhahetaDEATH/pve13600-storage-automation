import json
import os
import stat
import sys
import tempfile
import traceback
import unittest
from dataclasses import FrozenInstanceError
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app/server"))
from qbittorrent_config import CONFIG_LIMIT, QBittorrentConfigError, load_qbittorrent_config

USERNAME = " synthetic-user "
PASSWORD = "  synthetic-密碼 +&=%\t  "
PROFILE = {"schema_version": 1, "username": USERNAME, "password": PASSWORD, "timeout_seconds": 5}


class QBittorrentConfigTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.directory = self.root / "qbittorrent-private"
        self.directory.mkdir(mode=0o700)
        self.file = self.directory / "connection.json"
        self.write(json.dumps(PROFILE, ensure_ascii=False).encode())

    def write(self, raw):
        self.file.write_bytes(raw)
        self.file.chmod(0o600)

    def load(self):
        return load_qbittorrent_config(str(self.root))

    def test_valid_modes_credentials_and_immutability(self):
        for mode in (0o400, 0o600):
            with self.subTest(mode=mode):
                self.file.chmod(mode)
                profile = self.load()
                self.assertEqual((profile.username, profile.password, profile.timeout_seconds), (USERNAME, PASSWORD, 5))
                self.assertNotIn(USERNAME, repr(profile))
                self.assertNotIn(PASSWORD, repr(profile))
                self.assertEqual(stat.S_IMODE(self.file.stat().st_mode), mode)
                with self.assertRaises(FrozenInstanceError):
                    profile.timeout_seconds = 30

    def test_invalid_root(self):
        for root in (None, "", "relative", str(self.root / "missing"), str(self.file), "/bad\0root"):
            with self.subTest(root=root), self.assertRaisesRegex(QBittorrentConfigError, "^invalid_config_root$"):
                load_qbittorrent_config(root)

    def test_trusted_root_link(self):
        alias = self.root / "etc"
        alias.symlink_to(self.root, target_is_directory=True)
        self.assertEqual(load_qbittorrent_config(str(alias)), self.load())

    def test_missing_file_and_directory(self):
        self.file.unlink()
        with self.assertRaisesRegex(QBittorrentConfigError, "^missing_config$"):
            self.load()
        self.directory.rmdir()
        with self.assertRaisesRegex(QBittorrentConfigError, "^missing_config$"):
            self.load()
        self.assertFalse(self.directory.exists())

    def test_private_directory_link_is_rejected(self):
        actual = self.directory.rename(self.root / "alternate")
        self.directory.symlink_to(actual, target_is_directory=True)
        with self.assertRaisesRegex(QBittorrentConfigError, "^unsafe_permissions$"):
            self.load()

    def test_file_link_is_rejected(self):
        actual = self.file.rename(self.directory / "alternate.json")
        self.file.symlink_to(actual)
        with self.assertRaisesRegex(QBittorrentConfigError, "^unsafe_permissions$"):
            self.load()

    def test_hard_link_is_rejected(self):
        os.link(self.file, self.directory / "alternate.json")
        with self.assertRaisesRegex(QBittorrentConfigError, "^unsafe_permissions$"):
            self.load()

    def test_fifo_and_directory_rejected_before_read(self):
        self.file.unlink()
        os.mkfifo(self.file, 0o600)
        with patch("qbittorrent_config.os.fdopen") as read:
            with self.assertRaisesRegex(QBittorrentConfigError, "^unsafe_permissions$"):
                self.load()
            self.file.unlink()
            self.file.mkdir(mode=0o700)
            with self.assertRaisesRegex(QBittorrentConfigError, "^unsafe_permissions$"):
                self.load()
            read.assert_not_called()

    def test_permissions_and_owner(self):
        for path, valid_mode, bad_modes in ((self.directory, 0o700, (0o750, 0o755)),
                                            (self.file, 0o600, (0o644, 0o700, 0o4600))):
            for mode in bad_modes:
                path.chmod(mode)
                with self.subTest(mode=mode), self.assertRaisesRegex(QBittorrentConfigError, "^unsafe_permissions$"):
                    self.load()
            path.chmod(valid_mode)
        with patch("qbittorrent_config.os.geteuid", return_value=os.geteuid() + 1):
            with self.assertRaisesRegex(QBittorrentConfigError, "^unsafe_permissions$"):
                self.load()
        real_fstat = os.fstat

        def wrong_file_owner(fd):
            info = real_fstat(fd)
            values = list(info)
            if stat.S_ISREG(info.st_mode):
                values[4] = info.st_uid + 1
            return os.stat_result(values)

        with patch("qbittorrent_config.os.fstat", side_effect=wrong_file_owner):
            with self.assertRaisesRegex(QBittorrentConfigError, "^unsafe_permissions$"):
                self.load()

    def test_read_size_limit_and_growth(self):
        payload = json.dumps(PROFILE).encode()
        self.write(payload.ljust(CONFIG_LIMIT, b" "))
        self.assertEqual(self.load().password, PASSWORD)
        for raw in (b"", b" " * (CONFIG_LIMIT + 1)):
            self.write(raw)
            with self.assertRaisesRegex(QBittorrentConfigError, "^invalid_config$"):
                self.load()
        self.write(payload)
        with patch("qbittorrent_config.os.fdopen") as opener:
            reader = opener.return_value.__enter__.return_value
            reader.read.return_value = payload.ljust(CONFIG_LIMIT + 1, b" ")
            with self.assertRaisesRegex(QBittorrentConfigError, "^invalid_config$"):
                self.load()
            reader.read.assert_called_once_with(CONFIG_LIMIT + 1)

    def test_invalid_json_schema_and_values(self):
        for raw in (b"\xff", b"{", b"null", b"[]", b'{"username":"x","username":"y"}',
                    b'{"timeout_seconds":NaN}', b'{"timeout_seconds":Infinity}', b'{"timeout_seconds":1e999}'):
            with self.subTest(raw=raw):
                self.write(raw)
                with self.assertRaisesRegex(QBittorrentConfigError, "^invalid_config$"):
                    self.load()
        for changes in ({"schema_version": True}, {"schema_version": 2}, {"schema_version": 1.0},
                        {"timeout_seconds": True}, {"timeout_seconds": 0}, {"timeout_seconds": 31},
                        {"timeout_seconds": "5"}, {"host": "example.invalid"}, {"port": 18080}, {"url": ""},
                        {"username": ""}, {"username": 42}, {"password": "a\0b"}, {"password": "\ud800"}):
            with self.subTest(changes=changes):
                self.write(json.dumps(PROFILE | changes).encode())
                with self.assertRaisesRegex(QBittorrentConfigError, "^invalid_config$"):
                    self.load()
        self.write(json.dumps({key: value for key, value in PROFILE.items() if key != "password"}).encode())
        with self.assertRaisesRegex(QBittorrentConfigError, "^invalid_config$"):
            self.load()

    def test_exceptions_do_not_display_paths_or_payloads(self):
        self.write(json.dumps(PROFILE | {"unknown": "synthetic-private-marker"}).encode())
        try:
            self.load()
        except QBittorrentConfigError as error:
            output = repr(error) + traceback.format_exc()
            for secret in (str(self.root), USERNAME, PASSWORD, "synthetic-private-marker"):
                self.assertNotIn(secret, output)
        else:
            self.fail("Expected a configuration error")
