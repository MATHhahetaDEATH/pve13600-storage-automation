"""Logical storage observations and dry-run planning. No physical operations."""

from collections.abc import Mapping
from dataclasses import asdict, dataclass
from typing import Protocol
import unicodedata

# Preserve exact round trips through browser JSON numbers.
MAX_BYTES = (1 << 53) - 1
GIB = 1 << 30
ACTIVE_SEEDING_ROUTE = {"source": "array", "destination": "active"}


@dataclass(frozen=True)
class StorageTarget:
    storage_id: str
    purpose: str
    expected_mount_identity: str
    allowed_roots: tuple[str, ...] = ("resources",)


@dataclass(frozen=True)
class StorageStatus:
    online: bool | None = None
    mounted: bool | None = None
    mount_identity: str | None = None
    read_only: bool | None = None
    maintenance: bool | None = None
    total_bytes: int | None = None
    free_bytes: int | None = None

    def blockers(self, target: StorageTarget) -> list[str]:
        reasons = []
        if self.online is False:
            reasons.append("offline")
        if self.mounted is False:
            reasons.append("unmounted")
        if self.mount_identity is not None and self.mount_identity != target.expected_mount_identity:
            reasons.append("mount_identity_mismatch")
        if self.read_only is True:
            reasons.append("read_only")
        if self.maintenance is True:
            reasons.append("maintenance")

        if (not all(type(value) is bool for value in
                    (self.online, self.mounted, self.read_only, self.maintenance))
                or self.mount_identity is None
                or self.total_bytes is None or self.free_bytes is None):
            reasons.append("unknown_status")
        if any(value is not None and (type(value) is not int or not 0 <= value <= MAX_BYTES)
               for value in (self.total_bytes, self.free_bytes)):
            reasons.append("invalid_capacity")
        elif (self.total_bytes is not None and self.free_bytes is not None
              and self.free_bytes > self.total_bytes):
            reasons.append("invalid_capacity")
        return reasons


class StorageBackend(Protocol):
    def snapshot(self) -> Mapping[str, StorageStatus]:
        """Return one coherent set of observations. Missing IDs are unknown."""


class MockStorageBackend:
    def __init__(self, observations: dict[str, StorageStatus]):
        self._observations = dict(observations)

    def status(self, storage_id: str) -> StorageStatus:
        return self._observations.get(storage_id, StorageStatus())

    def snapshot(self) -> Mapping[str, StorageStatus]:
        return self._observations.copy()


@dataclass(frozen=True)
class StoragePath:
    storage_id: str
    relative_path: str


class StoragePlanner:
    def __init__(self, targets: tuple[StorageTarget, ...], backend: StorageBackend):
        self._targets = {target.storage_id: target for target in targets}
        self._backend = backend

    def statuses(self) -> list[dict]:
        result = []
        snapshot = self._backend.snapshot()
        for target in self._targets.values():
            status = snapshot.get(target.storage_id, StorageStatus())
            result.append({
                "storage_id": target.storage_id,
                "purpose": target.purpose,
                "online": status.online,
                "mounted": status.mounted,
                "read_only": status.read_only,
                "maintenance": status.maintenance,
                "total_bytes": status.total_bytes,
                "free_bytes": status.free_bytes,
                "blockers": status.blockers(target),
            })
        return result

    def _target_for(self, location: StoragePath) -> StorageTarget:
        target = self._targets.get(location.storage_id) if isinstance(location.storage_id, str) else None
        if target is None:
            raise ValueError("Unknown storage ID.")

        path = location.relative_path
        if (not isinstance(path, str) or not 1 <= len(path) <= 1024
                or any(char in "\\:%" or unicodedata.category(char).startswith("C") for char in path)):
            raise ValueError("Invalid relative storage path.")
        parts = path.split("/")
        if any(not part or part != part.strip() or part.endswith(".") for part in parts):
            raise ValueError("Invalid relative storage path.")
        if len(parts) < 2 or parts[0] not in target.allowed_roots:
            raise ValueError("Storage path is outside the allowed roots.")
        return target

    def preview(self, source: StoragePath, destination: StoragePath, required_bytes: int,
                purpose: str) -> dict:
        if type(required_bytes) is not int or not 1 <= required_bytes <= MAX_BYTES:
            raise ValueError("required_bytes must be a positive integer within the supported range.")
        if purpose not in ("relocation", "active_seeding"):
            raise ValueError("Unknown migration purpose.")
        src = self._target_for(source)
        dst = self._target_for(destination)
        if src.storage_id == dst.storage_id:
            raise ValueError("Migration preview requires different logical storage targets.")

        blockers = []
        snapshot = self._backend.snapshot()
        for target, role in ((src, "source"), (dst, "destination")):
            status = snapshot.get(target.storage_id, StorageStatus())
            codes = status.blockers(target)
            if purpose == "active_seeding" and target.storage_id != ACTIVE_SEEDING_ROUTE[role]:
                codes.append(f"{role}_policy")
            if role == "destination" and not codes and status.free_bytes < required_bytes:
                codes.append("insufficient_space")
            blockers.extend({"role": role, "storage_id": target.storage_id, "code": code}
                            for code in codes)

        return {
            "allowed": not blockers,
            "blockers": blockers,
            "dry_run": True,
            "required_bytes": required_bytes,
            "purpose": purpose,
            "source": asdict(source),
            "destination": asdict(destination),
        }


def simulation_storage() -> tuple[tuple[StorageTarget, ...], MockStorageBackend]:
    targets = (
        StorageTarget("array", "Default downloads, general media and user data", "mock-array"),
        StorageTarget("cache", "Fast staging for general data", "mock-cache"),
        StorageTarget("active", "Active seeding, backups and recording material", "mock-active"),
    )
    observations = {
        "array": StorageStatus(True, True, "mock-array", False, False, 24_000 * GIB, 8_000 * GIB),
        "cache": StorageStatus(True, True, "mock-cache", True, False, 1_000 * GIB, 400 * GIB),
        "active": StorageStatus(True, True, "mock-active", False, False, 8_000 * GIB, 3_000 * GIB),
    }
    return targets, MockStorageBackend(observations)


def simulation_planner() -> StoragePlanner:
    targets, backend = simulation_storage()
    return StoragePlanner(targets, backend)
