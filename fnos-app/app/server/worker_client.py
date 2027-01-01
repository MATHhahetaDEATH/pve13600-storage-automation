"""Explicit mTLS client for the v1 Worker observation protocol."""

import http.client
import json
import math
import re
import ssl
import time
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone

from storage import MAX_BYTES, StorageStatus

MAX_RESPONSE_BYTES = 64 * 1024
MAX_TARGETS = 128
STORAGE_ID = re.compile(r"[a-z][a-z0-9_-]{0,63}")
MOUNT_IDENTITY = re.compile(r"[A-Za-z0-9._:-]{1,128}")
TIMESTAMP = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z")
FLAGS = ("online", "mounted", "read_only", "maintenance")
STATUS_FIELDS = {"storage_id", "mount_identity", "total_bytes", "free_bytes", "observed_at", *FLAGS}


class WorkerError(Exception):
    """The Worker did not provide a usable response."""


class WorkerTransportError(WorkerError):
    pass


class WorkerProtocolError(WorkerError):
    pass


class WorkerHTTPError(WorkerError):
    def __init__(self, status: int, code: str):
        self.status = status
        self.code = code
        super().__init__(f"Worker returned HTTP {status} ({code}).")


@dataclass(frozen=True)
class WorkerObservation:
    storage_id: str
    observed_at: datetime
    status: StorageStatus
    diagnostics: tuple[str, ...] = ()

    def is_fresh(self, now: datetime, *, max_age: timedelta,
                 future_skew: timedelta = timedelta(0)) -> bool:
        """Evaluate a caller-supplied observation policy without caching state."""
        if now.utcoffset() is None or max_age < timedelta(0) or future_skew < timedelta(0):
            raise ValueError("Freshness requires an aware time and nonnegative limits.")
        return -future_skew <= now - self.observed_at <= max_age


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise WorkerProtocolError("Duplicate Worker response field.")
        result[key] = value
    return result


def _number(value):
    return value is None or type(value) is int and 0 <= value <= MAX_BYTES


def _observation(data):
    if not isinstance(data, dict) or data.keys() != STATUS_FIELDS:
        raise WorkerProtocolError("Invalid Worker observation fields.")
    storage_id = data["storage_id"]
    if not isinstance(storage_id, str) or not STORAGE_ID.fullmatch(storage_id):
        raise WorkerProtocolError("Invalid Worker storage ID.")
    identity = data["mount_identity"]
    if identity is not None and (not isinstance(identity, str) or not MOUNT_IDENTITY.fullmatch(identity)):
        raise WorkerProtocolError("Invalid Worker mount identity.")
    if any(value is not None and type(value) is not bool for value in (data[name] for name in FLAGS)):
        raise WorkerProtocolError("Invalid Worker observation flag.")
    total, free = data["total_bytes"], data["free_bytes"]
    if not _number(total) or not _number(free) or (total is not None and free is not None and free > total):
        raise WorkerProtocolError("Invalid Worker capacity.")
    observed_at = data["observed_at"]
    if not isinstance(observed_at, str) or not TIMESTAMP.fullmatch(observed_at):
        raise WorkerProtocolError("Invalid Worker observation timestamp.")
    try:
        timestamp = datetime.strptime(observed_at, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except ValueError as exc:
        raise WorkerProtocolError("Invalid Worker observation timestamp.") from exc
    status = StorageStatus(**{key: data[key] for key in STATUS_FIELDS - {"storage_id", "observed_at"}})
    return WorkerObservation(storage_id, timestamp, status)


class WorkerClient:
    def __init__(self, host: str, *, server_ca, client_cert, client_key,
                 port: int = 9443, timeout: float = 5.0, expected_mode: str = "simulation",
                 expected_storage_ids=(), max_observation_age: timedelta = timedelta(seconds=120)):
        if not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("Worker timeout must be positive and finite.")
        if not server_ca or not client_cert or not client_key:
            raise ValueError("Worker server CA and client certificate/key are required.")
        if expected_mode not in ("simulation", "observation"):
            raise ValueError("Unsupported Worker mode.")
        ids = list(expected_storage_ids)
        if (any(not isinstance(value, str) or not STORAGE_ID.fullmatch(value) for value in ids)
                or len(ids) != len(set(ids)) or len(ids) > MAX_TARGETS
                or (expected_mode == "observation" and not ids)):
            raise ValueError("Observation mode requires distinct expected storage IDs.")
        if max_observation_age <= timedelta(0):
            raise ValueError("Invalid Worker observation freshness limits.")
        context = ssl.create_default_context(ssl.Purpose.SERVER_AUTH, cafile=server_ca)
        context.minimum_version = ssl.TLSVersion.TLSv1_3
        context.hostname_checks_common_name = False
        context.load_cert_chain(client_cert, client_key, password=lambda: b"")
        self._context = context
        self._host = host
        self._port = port
        self._timeout = timeout
        self._expected_mode = expected_mode
        self._expected_ids = frozenset(ids)
        self._max_observation_age = max_observation_age

    @property
    def expected_mode(self) -> str:
        return self._expected_mode

    @property
    def expected_storage_ids(self) -> frozenset[str]:
        return self._expected_ids

    def health(self) -> str:
        payload = self._get_json("/v1/health")
        if payload.keys() != {"protocol_version", "mode", "status"} or payload["status"] != "ok":
            raise WorkerProtocolError("Invalid Worker health response.")
        return payload["mode"]

    def storage_status(self) -> dict[str, WorkerObservation]:
        payload = self._get_json("/v1/storage/status")
        fields = {"protocol_version", "mode", "targets"}
        if self.expected_mode == "observation":
            fields.add("diagnostics")
        if payload.keys() != fields:
            raise WorkerProtocolError("Invalid Worker status response.")
        targets = payload["targets"]
        if not isinstance(targets, list) or len(targets) > MAX_TARGETS:
            raise WorkerProtocolError("Invalid Worker observation list.")

        result = {}
        for target in targets:
            observation = _observation(target)
            if observation.storage_id in result:
                raise WorkerProtocolError("Duplicate Worker storage ID.")
            result[observation.storage_id] = observation
        if self._expected_ids and result.keys() != self._expected_ids:
            raise WorkerProtocolError("Unexpected or missing Worker storage ID.")
        if self.expected_mode == "observation":
            diagnostics = self._diagnostics(payload["diagnostics"], result)
            now = datetime.now(timezone.utc)
            for storage_id, observation in result.items():
                if not observation.is_fresh(
                    now, max_age=self._max_observation_age,
                ):
                    raise WorkerProtocolError("Worker observation is stale or in the future.")
                result[storage_id] = replace(observation, diagnostics=tuple(diagnostics[storage_id]))
        return result

    @staticmethod
    def _diagnostics(data, observations):
        if not isinstance(data, list) or len(data) > 4 * MAX_TARGETS:
            raise WorkerProtocolError("Invalid Worker diagnostics list.")
        result = {storage_id: [] for storage_id in observations}
        for item in data:
            if not isinstance(item, dict) or item.keys() != {"storage_id", "code"}:
                raise WorkerProtocolError("Invalid Worker diagnostic fields.")
            storage_id, code = item["storage_id"], item["code"]
            if (not isinstance(storage_id, str) or storage_id not in result
                    or not isinstance(code, str) or not STORAGE_ID.fullmatch(code)
                    or code in result[storage_id]):
                raise WorkerProtocolError("Invalid or duplicate Worker diagnostic.")
            result[storage_id].append(code)
        return result

    def _get_json(self, path: str) -> dict:
        deadline = time.monotonic() + self._timeout

        def remaining():
            budget = deadline - time.monotonic()
            if budget <= 0:
                raise TimeoutError("Worker request timed out.")
            return budget

        connection = http.client.HTTPSConnection(
            self._host, self._port, timeout=self._timeout, context=self._context,
        )
        try:
            connection.connect()
            peer = connection.sock
            peer.settimeout(remaining())
            connection.request("GET", path, headers={"Accept": "application/json", "Connection": "close"})
            peer.settimeout(remaining())
            with connection.getresponse() as response:
                status = response.status
                data = self._read_json(response, peer, remaining)
        except (OSError, http.client.HTTPException) as exc:
            raise WorkerTransportError("Worker HTTPS request failed.") from exc
        finally:
            connection.close()

        if not isinstance(data, dict) or data.get("protocol_version") != "v1":
            raise WorkerProtocolError("Unsupported Worker protocol version.")
        if not 200 <= status < 300:
            error = data.get("error")
            if (data.keys() != {"protocol_version", "error"}
                    or not isinstance(error, dict) or error.keys() != {"code", "message"}
                    or not isinstance(error["code"], str) or not STORAGE_ID.fullmatch(error["code"])
                    or not isinstance(error["message"], str)):
                raise WorkerProtocolError("Invalid Worker error response.")
            raise WorkerHTTPError(status, error["code"])
        if status != 200 or data.get("mode") != self.expected_mode:
            raise WorkerProtocolError("Unsupported Worker response status or mode.")
        return data

    @staticmethod
    def _read_json(response, peer, remaining):
        lengths = response.headers.get_all("Content-Length", [])
        content_types = response.headers.get_all("Content-Type", [])
        if (len(content_types) != 1 or response.headers.get_content_type() != "application/json"
                or response.headers.get("Transfer-Encoding") is not None
                or len(lengths) != 1 or not re.fullmatch(r"[0-9]{1,5}", lengths[0])):
            raise WorkerProtocolError("Invalid Worker response headers.")
        size = int(lengths[0])
        if not 0 < size <= MAX_RESPONSE_BYTES:
            raise WorkerProtocolError("Invalid Worker response size.")
        body = bytearray()
        while len(body) < size:
            peer.settimeout(remaining())
            chunk = response.read1(size - len(body))
            if not chunk:
                raise WorkerProtocolError("Incomplete Worker response.")
            body.extend(chunk)
        remaining()
        try:
            return json.loads(body.decode("utf-8"), object_pairs_hook=_unique_object)
        except (ValueError, RecursionError) as exc:
            raise WorkerProtocolError("Invalid Worker JSON response.") from exc
