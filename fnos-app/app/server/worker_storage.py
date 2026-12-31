"""Opt-in Worker adapter for storage planning. The FPK web app does not use it."""

from dataclasses import replace

from storage import StorageStatus, StorageTarget
from worker_client import WorkerClient, WorkerError


class WorkerStorageBackend:
    def __init__(self, client: WorkerClient, targets: tuple[StorageTarget, ...]):
        self._targets = {target.storage_id: target for target in targets}
        if (client.expected_mode != "observation" or not targets
                or len(self._targets) != len(targets)
                or self._targets.keys() != client.expected_storage_ids
                or any(not target.expected_mount_identity for target in targets)):
            raise ValueError("Worker backend requires matching observation targets and identities.")
        self._client = client

    def snapshot(self) -> dict[str, StorageStatus]:
        try:
            observations = self._client.storage_status()
        except WorkerError:
            # Missing entries are unknown. No cached or simulated fallbacks
            # participate in planning after a failed observation request.
            return {}

        result = {}
        for storage_id, target in self._targets.items():
            observation = observations.get(storage_id)
            if observation is None:
                continue
            status = observation.status
            if status.mount_identity != target.expected_mount_identity:
                status = replace(status, online=False if status.mount_identity else None,
                                 total_bytes=None, free_bytes=None)
            elif observation.diagnostics and not status.blockers(target):
                status = replace(status, online=None)
            result[storage_id] = status
        return result
