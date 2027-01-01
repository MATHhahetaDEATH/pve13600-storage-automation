"""Validate Worker responses with a local, scripted HTTPS transport."""

import http.client
import io
import json
import ssl
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app/server"))
from storage import MAX_BYTES, StoragePath, StoragePlanner, StorageTarget
from worker_client import (MAX_RESPONSE_BYTES, WorkerClient, WorkerHTTPError,
                           WorkerProtocolError, WorkerTransportError)
from worker_storage import WorkerStorageBackend

HEALTH = {"protocol_version": "v1", "mode": "simulation", "status": "ok"}
STATUS = {
    "storage_id": "cache", "online": True, "mounted": True, "mount_identity": "mock-cache",
    "read_only": True, "maintenance": False, "total_bytes": MAX_BYTES, "free_bytes": 1,
    "observed_at": "2026-12-31T00:00:00Z",
}


class WorkerClientTest(unittest.TestCase):
    def setUp(self):
        # Real TLS policy object with test-only credential loading mocked.
        self.context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        with patch("ssl.create_default_context", return_value=self.context) as make_context, \
                patch.object(self.context, "load_cert_chain") as load:
            self.client = WorkerClient("worker.invalid", server_ca="mock-server-ca",
                                       client_cert="mock-client-cert", client_key="mock-client-key",
                                       timeout=0.5)
        make_context.assert_called_once_with(ssl.Purpose.SERVER_AUTH, cafile="mock-server-ca")
        self.assertEqual(load.call_args.args, ("mock-client-cert", "mock-client-key"))
        self.assertEqual(load.call_args.kwargs["password"](), b"")
        self.connection_factory = self.enterContext(patch("http.client.HTTPSConnection"))
        self.connection = self.connection_factory.return_value
        self.connection.sock = Mock()

    def reply(self, body, status=200, length=None, extra_headers=""):
        data = body if isinstance(body, bytes) else json.dumps(body).encode()
        size = len(data) if length is None else length
        raw = (f"HTTP/1.1 {status} Mock\r\nContent-Type: application/json\r\n"
               f"Content-Length: {size}\r\n{extra_headers}\r\n").encode() + data
        response = http.client.HTTPResponse(Mock(makefile=Mock(return_value=io.BytesIO(raw))))
        response.begin()
        self.connection.getresponse.return_value = response

    def reply_status(self, *targets):
        self.reply({"protocol_version": "v1", "mode": "simulation", "targets": targets})

    def test_tls_configuration_and_normal_response(self):
        self.reply(HEALTH)
        self.assertEqual(self.client.health(), "simulation")
        self.assertTrue(self.context.check_hostname)
        self.assertFalse(self.context.hostname_checks_common_name)
        self.assertEqual(self.context.verify_mode, ssl.CERT_REQUIRED)
        self.assertEqual(self.context.minimum_version, ssl.TLSVersion.TLSv1_3)
        self.connection_factory.assert_called_once_with(
            "worker.invalid", 9443, timeout=0.5, context=self.context,
        )
        self.connection.request.assert_called_once_with(
            "GET", "/v1/health", headers={"Accept": "application/json", "Connection": "close"},
        )
        self.connection.close.assert_called_once()

        self.reply_status(STATUS)
        observation = self.client.storage_status()["cache"]
        self.assertEqual(observation.status.total_bytes, MAX_BYTES)
        self.assertTrue(observation.status.read_only)
        self.assertEqual(observation.observed_at.isoformat(), "2026-12-31T00:00:00+00:00")

    def test_unknown_remains_unknown_in_storage_model(self):
        unknown = dict.fromkeys(STATUS)
        unknown.update(storage_id="cache", observed_at=STATUS["observed_at"])
        self.reply_status(unknown)
        result = self.client.storage_status()["cache"]
        self.assertIsNone(result.status.online)
        self.assertIsNone(result.status.free_bytes)
        self.assertEqual(result.status.blockers(StorageTarget("cache", "Test", "mock-cache")),
                         ["unknown_status"])

    def test_invalid_status_fields_are_rejected(self):
        for change in (
            {"online": 1}, {"read_only": "false"}, {"storage_id": ""}, {"mount_identity": "/root"},
            {"total_bytes": MAX_BYTES + 1}, {"total_bytes": 5, "free_bytes": 6},
            {"free_bytes": 0.5}, {"free_bytes": True}, {"free_bytes": -1},
            {"observed_at": "2026-02-30T00:00:00Z"}, {"observed_at": "2026-01-01T00:00:00+00:00"},
            {"observed_at": "2026-01-01T00:00:00.10Z"}, {"extra": True},
        ):
            with self.subTest(change=change):
                self.reply_status({**STATUS, **change})
                with self.assertRaises(WorkerProtocolError):
                    self.client.storage_status()
        self.reply_status(STATUS, STATUS)
        with self.assertRaisesRegex(WorkerProtocolError, "Duplicate"):
            self.client.storage_status()

    def test_protocol_version_mode_and_json_errors(self):
        for data in (
            {**HEALTH, "protocol_version": "v2"},
            {**HEALTH, "mode": "production"},
            {**HEALTH, "status": "degraded"},
            b'{"protocol_version":"v1","mode":"simulation","status":"ok","status":"ok"}',
            b"{}", b"\xff", b"not JSON",
        ):
            with self.subTest(data=data):
                self.reply(data)
                with self.assertRaises(WorkerProtocolError):
                    self.client.health()

    def test_error_responses_are_not_success_or_redirected(self):
        self.reply({"protocol_version": "v1", "error": {"code": "not_found", "message": "Unknown endpoint."}},
                   status=404)
        with self.assertRaises(WorkerHTTPError) as error:
            self.client.health()
        self.assertEqual((error.exception.status, error.exception.code), (404, "not_found"))
        self.reply(HEALTH, status=302, extra_headers="Location: https://worker.invalid/other\r\n")
        with self.assertRaises(WorkerProtocolError):
            self.client.health()
        self.assertEqual(self.connection.request.call_count, 2)

    def test_wrong_server_identity_and_timeout_are_transport_errors(self):
        for failure in (ssl.SSLCertVerificationError("invalid identity"), TimeoutError("test timeout")):
            with self.subTest(failure=failure):
                self.connection.connect.side_effect = failure
                with self.assertRaises(WorkerTransportError):
                    self.client.health()
        self.connection.request.assert_not_called()
        self.assertEqual(self.connection.close.call_count, 2)

    def test_response_budget_and_framing(self):
        for length, headers in (
            (MAX_RESPONSE_BYTES + 1, ""),
            (200, ""),
            (None, "Content-Length: 50\r\n"),
            (None, "Content-Type: text/plain\r\n"),
        ):
            with self.subTest(length=length, headers=headers):
                self.reply(HEALTH, length=length, extra_headers=headers)
                with self.assertRaises(WorkerProtocolError):
                    self.client.health()

    def test_empty_targets_and_observation_freshness(self):
        self.reply_status()
        self.assertEqual(self.client.storage_status(), {})
        self.reply_status(STATUS)
        observation = self.client.storage_status()["cache"]
        five = timedelta(seconds=5)
        timestamp = observation.observed_at
        self.assertTrue(observation.is_fresh(timestamp + five, max_age=five))
        self.assertFalse(observation.is_fresh(timestamp + five * 2, max_age=five))
        self.assertFalse(observation.is_fresh(timestamp - five, max_age=five))
        self.assertTrue(observation.is_fresh(timestamp - five, max_age=five, future_skew=five))
        with self.assertRaises(ValueError):
            observation.is_fresh(timestamp.replace(tzinfo=None), max_age=five)
        self.reply({"protocol_version": "v1", "mode": "observation", "targets": []})
        with self.assertRaisesRegex(WorkerProtocolError, "mode"):
            self.client.storage_status()

    def observation_client(self, *ids):
        with patch("ssl.create_default_context", return_value=self.context), \
                patch.object(self.context, "load_cert_chain"):
            return WorkerClient("worker.invalid", server_ca="ca", client_cert="certificate",
                                client_key="key", expected_mode="observation", expected_storage_ids=ids,
                                max_observation_age=timedelta(seconds=10))

    def observation_target(self, **updates):
        timestamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        return {**STATUS, "observed_at": timestamp, **updates}

    def reply_observation(self, targets, diagnostics=()):
        self.reply({"protocol_version": "v1", "mode": "observation",
                    "targets": targets, "diagnostics": list(diagnostics)})

    def test_observation_modes_are_explicit_and_diagnostics_are_typed(self):
        client = self.observation_client("cache")
        self.reply(HEALTH)
        with self.assertRaisesRegex(WorkerProtocolError, "mode"):
            client.health()
        self.reply({**HEALTH, "mode": "observation"})
        self.assertEqual(client.health(), "observation")

        target = self.observation_target()
        diagnostic = {"storage_id": "cache", "code": "configured_maintenance"}
        self.reply_observation([target], [diagnostic])
        self.assertEqual(client.storage_status()["cache"].diagnostics, ("configured_maintenance",))
        for invalid in ([diagnostic, diagnostic], [{**diagnostic, "storage_id": "unknown"}],
                        [{**diagnostic, "code": 3}], [{**diagnostic, "path": "private"}]):
            with self.subTest(invalid=invalid):
                self.reply_observation([target], invalid)
                with self.assertRaises(WorkerProtocolError):
                    client.storage_status()
        self.reply({"protocol_version": "v1", "mode": "observation", "targets": [target]})
        with self.assertRaises(WorkerProtocolError):
            client.storage_status()

    def test_observation_rejects_unknown_missing_and_duplicate_targets(self):
        client = self.observation_client("cache")
        valid = self.observation_target()
        for invalid in ([], [{**valid, "storage_id": "unexpected"}], [valid, valid]):
            with self.subTest(invalid=invalid):
                self.reply_observation(invalid)
                with self.assertRaises(WorkerProtocolError):
                    client.storage_status()

    def test_observation_rejects_stale_and_future_targets(self):
        client = self.observation_client("cache")
        now = datetime.now(timezone.utc)
        for offset in (-30, 30):
            timestamp = (now + timedelta(seconds=offset)).strftime("%Y-%m-%dT%H:%M:%SZ")
            self.reply_observation([self.observation_target(observed_at=timestamp)])
            with self.assertRaisesRegex(WorkerProtocolError, "stale or in the future"):
                client.storage_status()

    def test_planner_uses_one_snapshot_and_blocks_on_transport_or_protocol_failure(self):
        targets = (StorageTarget("array", "Test", "mock-array"), StorageTarget("active", "Test", "mock-active"))
        client = self.observation_client("array", "active")
        backend = WorkerStorageBackend(client, targets)
        planner = StoragePlanner(targets, backend)
        locations = (StoragePath("array", "resources/demo"), StoragePath("active", "resources/demo"))
        observations = [
            self.observation_target(storage_id="array", mount_identity="mock-array", read_only=False),
            self.observation_target(storage_id="active", mount_identity="mock-active", read_only=False),
        ]
        self.reply_observation(observations)
        self.assertTrue(planner.preview(*locations, 1, "relocation")["allowed"])
        self.connection.request.assert_called_once()

        for cause in (ConnectionRefusedError(), ssl.SSLCertVerificationError(), TimeoutError()):
            self.connection.connect.side_effect = cause
            plan = planner.preview(*locations, 1, "relocation")
            self.assertFalse(plan["allowed"])
            self.assertEqual({reason["code"] for reason in plan["blockers"]}, {"unknown_status"})
        self.connection.connect.side_effect = None

        self.reply({"protocol_version": "v1", "error": {"code": "observation_failed", "message": "test"}},
                   status=503)
        self.assertFalse(planner.preview(*locations, 1, "relocation")["allowed"])
        self.reply_status(*observations)
        self.assertFalse(planner.preview(*locations, 1, "relocation")["allowed"])
        self.reply_observation(observations[:1])
        self.assertFalse(planner.preview(*locations, 1, "relocation")["allowed"])

        for change, blocked_by in (
            ({"read_only": True}, "read_only"), ({"maintenance": True}, "maintenance"),
            ({"mount_identity": "wrong"}, "mount_identity_mismatch"),
            ({"observed_at": "2000-01-01T00:00:00Z"}, "unknown_status"),
            ({"observed_at": "9999-01-01T00:00:00Z"}, "unknown_status"),
        ):
            self.reply_observation([observations[0], {**observations[1], **change}])
            plan = planner.preview(*locations, 1, "relocation")
            self.assertFalse(plan["allowed"])
            self.assertIn(blocked_by, {reason["code"] for reason in plan["blockers"]})

        self.reply_observation(observations, [{"storage_id": "active", "code": "mount_changed"}])
        self.assertFalse(planner.preview(*locations, 1, "relocation")["allowed"])
        with self.assertRaises(ValueError):
            WorkerStorageBackend(self.client, targets)
        with self.assertRaises(ValueError):
            WorkerStorageBackend(client, targets[:1])

    def test_tls_credentials_are_required(self):
        with self.assertRaises(ValueError):
            WorkerClient("worker.invalid", server_ca=None, client_cert="cert", client_key="key")
