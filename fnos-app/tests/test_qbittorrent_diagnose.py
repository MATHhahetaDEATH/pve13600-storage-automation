import io
import json
import sys
import unittest
from contextlib import redirect_stdout, redirect_stderr
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app/server"))
import qbittorrent_diagnose as cli
import qbittorrent_client as qbt
from qbittorrent_config import QBittorrentConfig, QBittorrentConfigError
from qbittorrent_models import TorrentFileState, TorrentModelError


class DiagnoseTest(unittest.TestCase):
    def setUp(self):
        self.uid = self.enterContext(patch.object(cli.os, "geteuid", return_value=1234))
        self.user = self.enterContext(patch.object(cli.pwd, "getpwuid", return_value=SimpleNamespace(pw_name="pvestorage_lab")))
        self.enterContext(patch.dict(cli.os.environ, {"TRIM_PKGETC": "/synthetic-private-root"}))
        self.load = self.enterContext(patch.object(cli, "load_qbittorrent_config", return_value=QBittorrentConfig("synthetic-user", "synthetic-password", 7)))
        self.factory = self.enterContext(patch.object(qbt, "QBittorrentClient"))
        self.client = self.factory.return_value
        self.fetch = self.enterContext(patch.object(cli, "fetch_torrent_snapshot"))
        self.fetch.return_value = SimpleNamespace(app_version="v5.3.2", webapi_version="2.16.2", tasks=())

    def run_cli(self, args=None):
        stdout, stderr = io.StringIO(), io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            code = cli.main(["--mode", "observation"] if args is None else args)
        self.assertEqual(stderr.getvalue(), "")
        self.assertEqual(len(stdout.getvalue().splitlines()), 1)
        for secret in ("synthetic-user", "synthetic-password", "synthetic-private-root", "secret-response"):
            self.assertNotIn(secret, stdout.getvalue())
        return code, json.loads(stdout.getvalue())

    def test_arguments_rejected_without_network(self):
        for args in ([], ["--mode", "simulation"], ["--mode", "observation", "--password", "synthetic-password"], ["--mode", "observation", "--config", "/tmp"]):
            self.assertEqual(self.run_cli(args), (2, {"result": "error", "stage": "arguments", "code": "invalid_arguments"}))
        self.user.assert_not_called()
        self.load.assert_not_called()
        self.factory.assert_not_called()

    def test_root_other_user_and_missing_account(self):
        self.uid.return_value = 0
        self.assertEqual(self.run_cli()[0], 2)
        self.user.assert_not_called()
        self.uid.return_value = 1234
        self.user.return_value.pw_name = "other"
        self.assertEqual(self.run_cli()[1]["code"], "package_user_required")
        self.user.side_effect = KeyError("secret-response")
        self.assertEqual(self.run_cli()[0], 2)
        self.load.assert_not_called()
        self.factory.assert_not_called()

    def test_config_errors_prevent_network(self):
        for code in cli._CONFIG_CODES:
            self.load.side_effect = QBittorrentConfigError(code)
            self.assertEqual(self.run_cli(), (2, {"result": "error", "stage": "config", "code": code, "mode": "observation"}))
        self.factory.assert_not_called()

    def test_empty_snapshot_and_lifecycle(self):
        order = []
        self.client.login.side_effect = lambda *args: order.append("login")
        snapshot = self.fetch.return_value
        self.fetch.side_effect = lambda client: (order.append("snapshot"), snapshot)[1]
        self.client.logout.side_effect = lambda: order.append("logout")
        code, data = self.run_cli()
        self.assertEqual(code, 0)
        self.assertEqual(data, {"result": "ok", "mode": "observation", "app_version": "v5.3.2", "webapi_version": "2.16.2", "task_count": 0, "metadata_ready_count": 0, "file_list_available_count": 0, "file_list_empty_count": 0, "file_count": 0, "unsafe_file_path_count": 0})
        self.assertEqual(order, ["login", "snapshot", "logout"])
        self.load.assert_called_once_with("/synthetic-private-root")
        self.factory.assert_called_once_with(port=8080, timeout=7)
        self.client.login.assert_called_once_with("synthetic-user", "synthetic-password")
        self.fetch.assert_called_once_with(self.client)
        self.client.logout.assert_called_once_with()

    def test_summary_distinguishes_metadata_and_files(self):
        self.fetch.return_value.tasks = (
            SimpleNamespace(has_metadata=False, file_state=TorrentFileState.NO_METADATA, files=()),
            SimpleNamespace(has_metadata=True, file_state=TorrentFileState.EMPTY, files=()),
            SimpleNamespace(has_metadata=True, file_state=TorrentFileState.AVAILABLE, files=(SimpleNamespace(path_is_lexically_safe=False, name="secret-response"), SimpleNamespace(path_is_lexically_safe=True))),
        )
        code, data = self.run_cli()
        self.assertEqual(code, 0)
        self.assertEqual([data[key] for key in ("task_count", "metadata_ready_count", "file_list_available_count", "file_list_empty_count", "file_count", "unsafe_file_path_count")], [3, 2, 1, 1, 2, 1])

    def test_login_errors(self):
        for error, code in ((qbt.QBittorrentAuthenticationError(401, "secret-response"), "authentication_failed"), (qbt.QBittorrentPermissionError(403), "permission_denied"), (qbt.QBittorrentTimeoutError(), "timeout"), (qbt.QBittorrentTransportError(), "connection_failed"), (qbt.QBittorrentProtocolError(), "protocol_error"), (qbt.QBittorrentUnsupportedVersionError(), "unsupported_version"), (qbt.QBittorrentResponseTooLargeError(), "response_too_large"), (RuntimeError("secret-response"), "internal_error")):
            self.client.login.side_effect = error
            self.assertEqual(self.run_cli(), (1, {"result": "error", "stage": "login", "code": code, "mode": "observation"}))
        self.fetch.assert_not_called()
        self.client.logout.assert_not_called()

    def test_snapshot_failure_and_cleanup(self):
        for error, code in ((qbt.QBittorrentHTTPError(503), "http_error"), (TorrentModelError("secret-response"), "model_error"), (RuntimeError("secret-response"), "internal_error")):
            self.client.logout.reset_mock()
            self.fetch.side_effect = error
            self.assertEqual(self.run_cli(), (1, {"result": "error", "stage": "snapshot", "code": code, "mode": "observation"}))
            self.client.logout.assert_called_once_with()

    def test_logout_failure_prevents_success(self):
        self.client.logout.side_effect = qbt.QBittorrentHTTPError(500)
        self.assertEqual(self.run_cli(), (1, {"result": "error", "stage": "logout", "code": "http_error", "mode": "observation"}))

    def test_primary_error_survives_unexpected_logout_error(self):
        self.fetch.side_effect = TorrentModelError("secret-response")
        self.client.logout.side_effect = RuntimeError("secret-response")
        self.assertEqual(self.run_cli()[1]["stage"], "snapshot")
        self.assertEqual(self.run_cli()[1]["code"], "model_error")

    def test_interrupt_and_system_exit_propagate(self):
        for error in (KeyboardInterrupt, SystemExit):
            self.fetch.side_effect = error
            with self.assertRaises(error):
                self.run_cli()

    def test_unexpected_config_exception_redacted(self):
        self.load.side_effect = RuntimeError("secret-response")
        self.assertEqual(self.run_cli(), (1, {"result": "error", "stage": "config", "code": "internal_error", "mode": "observation"}))
        self.factory.assert_not_called()
