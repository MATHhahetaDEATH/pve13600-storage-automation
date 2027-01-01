"""Exercise the private profile and diagnostic without contacting a Worker."""

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

APP = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(APP / "app/server"))
import storage_diagnose
from backend_config import BackendConfigError, load_backend
from storage import MockStorageBackend, StorageStatus
from worker_client import WorkerTransportError
from worker_storage import WorkerStorageBackend

OBSERVATION = {
    "schema_version": 1, "mode": "observation",
    "worker": {"host": "worker.invalid", "port": 9443, "timeout_seconds": 5,
               "max_observation_age_seconds": 120},
    "targets": {"active": "synthetic-private-identity"},
}


class BackendConfigurationTest(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.root = self.base / "etc"
        self.root.mkdir()
        self.private = self.root / "storage-private"
        self.config = self.private / "backend.json"

    def write(self, path, data):
        path.write_text(data)
        path.chmod(0o600)

    def configure(self, value=OBSERVATION):
        self.private.mkdir(mode=0o700, exist_ok=True)
        self.write(self.config, json.dumps(value))

    def configure_tls(self):
        for leaf in ("server-ca.pem", "client.pem", "client.key"):
            self.write(self.private / leaf, "synthetic credential: test stub only")

    def fake_client(self):
        client = self.enterContext(patch("backend_config.WorkerClient"))
        client.return_value.expected_mode = "observation"
        client.return_value.expected_storage_ids = frozenset(OBSERVATION["targets"])
        return client

    def test_only_new_install_defaults_to_simulation(self):
        self.assertIsInstance(load_backend(str(self.root)).backend, MockStorageBackend)
        with self.assertRaisesRegex(BackendConfigError, "missing_config"):
            load_backend(str(self.root), expected_mode="observation")
        self.private.mkdir(mode=0o700)
        with self.assertRaisesRegex(BackendConfigError, "missing_config"):
            load_backend(str(self.root))
        with self.assertRaisesRegex(BackendConfigError, "missing_config_root"):
            load_backend(None)

    def test_modes_never_substitute_for_each_other(self):
        self.configure({"schema_version": 1, "mode": "simulation"})
        with patch("backend_config.WorkerClient") as client:
            self.assertEqual(load_backend(str(self.root)).mode, "simulation")
            with self.assertRaisesRegex(BackendConfigError, "mode_mismatch"):
                load_backend(str(self.root), expected_mode="observation")
            self.configure()
            with self.assertRaisesRegex(BackendConfigError, "mode_mismatch"):
                load_backend(str(self.root))
            client.assert_not_called()

    def test_invalid_profile_and_duplicate_json_fields_fail_closed(self):
        self.configure()
        for invalid in (
            {"schema_version": True, "mode": "simulation"},
            {"schema_version": 1, "mode": "simulation", "worker": {}},
            {**OBSERVATION, "targets": {"active": "invalid/path"}},
            {**OBSERVATION, "targets": {"active": "same", "cache": "same"}},
            {**OBSERVATION, "worker": {**OBSERVATION["worker"], "host": "https://worker.invalid"}},
            {**OBSERVATION, "worker": {**OBSERVATION["worker"], "port": True}},
            {**OBSERVATION, "worker": {**OBSERVATION["worker"], "timeout_seconds": 0}},
            {**OBSERVATION, "worker": {**OBSERVATION["worker"], "certificate_path": "arbitrary"}},
        ):
            self.configure(invalid)
            with self.subTest(invalid=invalid), self.assertRaisesRegex(BackendConfigError, "invalid_config"):
                load_backend(str(self.root), expected_mode="observation")
        for raw in ('{"schema_version":1,"mode":"simulation","mode":"simulation"}', "{", " " * 16385):
            self.write(self.config, raw)
            with self.assertRaisesRegex(BackendConfigError, "invalid_config"):
                load_backend(str(self.root))

    def test_permissions_ownership_and_links_are_rejected(self):
        self.configure()
        self.private.chmod(0o755)
        with self.assertRaisesRegex(BackendConfigError, "unsafe_permissions"):
            load_backend(str(self.root), expected_mode="observation")
        self.private.chmod(0o700)
        self.config.chmod(0o644)
        with self.assertRaisesRegex(BackendConfigError, "unsafe_permissions"):
            load_backend(str(self.root), expected_mode="observation")
        self.config.chmod(0o600)
        with patch("backend_config.os.geteuid", return_value=os.geteuid() + 1):
            with self.assertRaisesRegex(BackendConfigError, "unsafe_permissions"):
                load_backend(str(self.root), expected_mode="observation")
        self.config.rename(self.private / "elsewhere")
        self.config.symlink_to(self.private / "elsewhere")
        with self.assertRaises(BackendConfigError):
            load_backend(str(self.root), expected_mode="observation")
        self.config.unlink()
        os.link(self.private / "elsewhere", self.config)
        with self.assertRaisesRegex(BackendConfigError, "unsafe_permissions"):
            load_backend(str(self.root), expected_mode="observation")

    def test_credentials_required_and_observation_failure_never_falls_back(self):
        self.configure()
        with self.assertRaisesRegex(BackendConfigError, "missing_config"):
            load_backend(str(self.root), expected_mode="observation")
        self.configure_tls()
        (self.private / "client.key").chmod(0o644)
        with self.assertRaisesRegex(BackendConfigError, "unsafe_permissions"):
            load_backend(str(self.root), expected_mode="observation")
        (self.private / "client.key").chmod(0o600)
        client = self.fake_client()

        def construct(*args, **kwargs):
            for field in ("server_ca", "client_cert", "client_key"):
                self.assertTrue(kwargs[field].startswith("/proc/self/fd/"))
                os.fstat(int(kwargs[field].rsplit("/", 1)[1]))
            return client.return_value

        client.side_effect = construct
        profile = load_backend(str(self.root), expected_mode="observation")
        self.assertIsInstance(profile.backend, WorkerStorageBackend)
        client.return_value.storage_status.side_effect = WorkerTransportError("sensitive mock hostname")
        self.assertEqual(profile.backend.snapshot(), {})
        client.side_effect = OSError("sensitive mock file")
        with self.assertRaisesRegex(BackendConfigError, "^configuration_unavailable$"):
            load_backend(str(self.root), expected_mode="observation")

    def test_official_etc_link_and_upgrade_hooks_preserve_profile(self):
        self.configure({"schema_version": 1, "mode": "simulation"})
        self.configure_tls()
        package_etc = self.base / "package-etc"
        package_etc.symlink_to(self.root, target_is_directory=True)
        target = self.base / "target"
        target.mkdir()
        before = {f.name: (f.read_bytes(), f.stat().st_mode) for f in self.private.iterdir()}
        env = dict(os.environ, TRIM_APPDEST=str(target), TRIM_PKGETC=str(package_etc))
        subprocess.run([str(APP / "cmd/upgrade_init")], check=True, env=env)
        target.rename(self.base / "old-target")
        target.mkdir()
        subprocess.run([str(APP / "cmd/upgrade_callback")], check=True, env=env)
        self.assertEqual(load_backend(str(package_etc)).mode, "simulation")
        self.assertEqual({f.name: (f.read_bytes(), f.stat().st_mode) for f in self.private.iterdir()}, before)

    def test_cli_requires_package_account_and_redacts_outputs(self):
        self.configure()
        self.configure_tls()
        client = self.fake_client()
        status = StorageStatus(True, True, "synthetic-private-identity", False, True, 10, 5)
        client.return_value.storage_status.return_value = {
            "active": type("Observation", (), {"status": status, "diagnostics": ()})(),
        }
        with patch.dict(os.environ, {"TRIM_PKGETC": str(self.root)}):
            for is_package, code, result in ((False, 2, "package_user_required"), (True, 1, "blocked")):
                with patch("storage_diagnose._is_package_user", return_value=is_package), \
                        contextlib.redirect_stdout(io.StringIO()) as output:
                    self.assertEqual(storage_diagnose.main(["--mode", "observation"]), code)
                self.assertEqual(json.loads(output.getvalue())["result"], result)
                for private in ("worker.invalid", "synthetic-private-identity", "client.key", str(self.root)):
                    self.assertNotIn(private, output.getvalue())
