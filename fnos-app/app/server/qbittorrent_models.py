"""Immutable observations of the qBittorrent 5.3.2 full torrent listing."""

import math
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import StrEnum
from unicodedata import category

from qbittorrent_client import QBittorrentClient

_HASH40 = re.compile(r"[0-9a-fA-F]{40}")
_HASH64 = re.compile(r"[0-9a-fA-F]{64}")
_INT64_MAX = (1 << 63) - 1
_CHECKING_STATES = frozenset({"checkingUP", "checkingDL", "checkingResumeData"})
_KNOWN_STATES = _CHECKING_STATES | {
    "error", "missingFiles", "uploading", "stoppedUP", "queuedUP", "stalledUP", "forcedUP",
    "downloading", "metaDL", "forcedMetaDL", "stoppedDL", "queuedDL", "stalledDL", "forcedDL", "moving",
}
_COUNTERS = (
    "size", "amount_left", "completed", "downloaded", "uploaded", "downloaded_session",
    "uploaded_session", "dlspeed", "upspeed", "time_active", "seeding_time",
)
_TIMESTAMPS = ("added_on", "completion_on", "last_activity")
_PATHS = ("save_path", "download_path", "content_path", "root_path")


class TorrentModelError(ValueError):
    """An invalid or ambiguous snapshot. Messages contain schema labels only."""


class TorrentKind(StrEnum):
    V1 = "v1"
    V2 = "v2"
    HYBRID = "hybrid"


class TorrentFileState(StrEnum):
    NO_METADATA = "no_metadata"
    AVAILABLE = "available"
    EMPTY = "empty"


@dataclass(frozen=True, slots=True)
class TorrentIdentity:
    api_id: str = field(repr=False)
    infohash_v1: str | None = field(repr=False)
    infohash_v2: str | None = field(repr=False)

    @property
    def kind(self) -> TorrentKind:
        if self.infohash_v2 is None:
            return TorrentKind.V1
        return TorrentKind.V2 if self.infohash_v1 is None else TorrentKind.HYBRID

    @property
    def infohash_aliases(self) -> tuple[str, ...]:
        return tuple(value for value in (self.infohash_v1, self.infohash_v2) if value is not None)


@dataclass(frozen=True, slots=True)
class TorrentFile:
    index: int
    name: str = field(repr=False)
    size: int
    progress: int | float
    priority: int

    @property
    def selected(self) -> bool:
        return self.priority != 0

    @property
    def path_is_lexically_safe(self) -> bool:
        """Check the reported name as a raw, slash-delimited relative path."""
        if any(char in "\\:" or category(char) in {"Cc", "Cs"} for char in self.name):
            return False
        return all(part not in ("", ".", "..") for part in self.name.split("/"))


@dataclass(frozen=True, slots=True)
class TorrentTask:
    identity: TorrentIdentity
    name: str = field(repr=False)
    state: str = field(repr=False)
    has_metadata: bool
    save_path: str = field(repr=False)
    download_path: str = field(repr=False)
    content_path: str = field(repr=False)
    root_path: str = field(repr=False)
    size: int
    total_size: int | None
    amount_left: int
    completed: int
    progress: int | float
    downloaded: int
    uploaded: int
    downloaded_session: int
    uploaded_session: int
    dlspeed: int
    upspeed: int
    ratio: int | float
    time_active: int
    seeding_time: int
    added_on: int | None
    completion_on: int | None
    last_activity: int | None
    files: tuple[TorrentFile, ...] = field(repr=False)
    file_state: TorrentFileState

    @property
    def state_is_known(self) -> bool:
        return self.state in _KNOWN_STATES

    @property
    def ratio_at_limit(self) -> bool:
        """The API reports -1 for an infinite or saturated share ratio."""
        return self.ratio == -1

    @property
    def selected_content_reported_complete(self) -> bool | None:
        """Interpret task progress only when it reports selected content."""
        if not self.has_metadata or not self.state_is_known or self.state in _CHECKING_STATES:
            return None
        return self.progress == 1 and self.amount_left == 0

    @property
    def all_visible_files_reported_complete(self) -> bool | None:
        if self.file_state is not TorrentFileState.AVAILABLE:
            return None
        return all(item.progress == 1 for item in self.files)


@dataclass(frozen=True, slots=True)
class TorrentSnapshot:
    app_version: str
    webapi_version: str
    started_at: datetime
    observed_at: datetime
    tasks: tuple[TorrentTask, ...]


def _text(data: dict, key: str) -> str:
    value = data.get(key)
    if type(value) is not str or "\0" in value:
        raise TorrentModelError(f"Invalid {key}.")
    try:
        value.encode("utf-8")
    except UnicodeError:
        raise TorrentModelError(f"Invalid {key}.") from None
    return value


def _integer(data: dict, key: str, *, minimum: int = 0, maximum: int = _INT64_MAX) -> int:
    value = data.get(key)
    if type(value) is not int or not minimum <= value <= maximum:
        raise TorrentModelError(f"Invalid {key}.")
    return value


def _number(data: dict, key: str) -> int | float:
    value = data.get(key)
    if type(value) not in (int, float) or (type(value) is float and not math.isfinite(value)):
        raise TorrentModelError(f"Invalid {key}.")
    return value


def _progress(data: dict) -> int | float:
    value = _number(data, "progress")
    if not 0 <= value <= 1:
        raise TorrentModelError("Invalid progress.")
    return value


def _hash(data: dict, key: str, pattern: re.Pattern, *, optional: bool = False) -> str | None:
    value = _text(data, key)
    if optional and value == "":
        return None
    if not pattern.fullmatch(value) or not value.strip("0"):
        raise TorrentModelError(f"Invalid {key}.")
    return value.lower()


def _identity(data: dict) -> TorrentIdentity:
    api_id = _hash(data, "hash", _HASH40)
    v1 = _hash(data, "infohash_v1", _HASH40, optional=True)
    v2 = _hash(data, "infohash_v2", _HASH64, optional=True)
    expected = v1 if v2 is None else v2[:40]
    if api_id != expected:
        raise TorrentModelError("API hash does not match the reported infohashes.")
    return TorrentIdentity(api_id, v1, v2)


def _files(data: dict, has_metadata: bool) -> tuple[TorrentFileState, tuple[TorrentFile, ...]]:
    if not has_metadata:
        if "files" in data:
            raise TorrentModelError("Unexpected files without metadata.")
        return TorrentFileState.NO_METADATA, ()

    entries = data.get("files")
    if type(entries) is not list:
        raise TorrentModelError("Expected a files array with metadata.")
    if not entries:
        return TorrentFileState.EMPTY, ()

    files = []
    for position, entry in enumerate(entries):
        if type(entry) is not dict:
            raise TorrentModelError(f"Invalid files entry {position}.")
        index = _integer(entry, "index")
        if index != position:
            raise TorrentModelError("Expected consecutive files indexes starting at zero in API order.")
        files.append(TorrentFile(index=index, name=_text(entry, "name"), size=_integer(entry, "size"),
                                 progress=_progress(entry), priority=_integer(entry, "priority", maximum=7)))
    return TorrentFileState.AVAILABLE, tuple(files)


def _task(data: dict) -> TorrentTask:
    if type(data) is not dict:
        raise TorrentModelError("Expected a torrent object.")
    identity = _identity(data)
    has_metadata = data.get("has_metadata")
    if type(has_metadata) is not bool:
        raise TorrentModelError("Invalid has_metadata.")
    total_size = _integer(data, "total_size", minimum=0 if has_metadata else -1)
    ratio = _number(data, "ratio")
    if ratio != -1 and not 0 <= ratio <= _INT64_MAX:
        raise TorrentModelError("Invalid ratio.")
    timestamps = {key: _integer(data, key, minimum=-1) for key in _TIMESTAMPS}
    file_state, files = _files(data, has_metadata)
    return TorrentTask(
        identity=identity, name=_text(data, "name"), state=_text(data, "state"), has_metadata=has_metadata,
        total_size=None if total_size == -1 else total_size, progress=_progress(data), ratio=ratio,
        files=files, file_state=file_state,
        **{key: _text(data, key) for key in _PATHS},
        **{key: _integer(data, key) for key in _COUNTERS},
        **{key: None if value == -1 else value for key, value in timestamps.items()},
    )


def parse_torrent_snapshot(
    payload: list[dict], *, app_version: str, webapi_version: str,
    started_at: datetime, observed_at: datetime,
) -> TorrentSnapshot:
    """Parse a complete includeFiles response and caller-supplied observation times."""
    if type(payload) is not list:
        raise TorrentModelError("Expected a torrents array.")
    if type(app_version) is not str or type(webapi_version) is not str or (
        app_version, webapi_version
    ) != ("v5.3.2", "2.16.2"):
        raise TorrentModelError("Unsupported snapshot version pair.")
    if any(type(value) is not datetime or value.tzinfo is not timezone.utc
           for value in (started_at, observed_at)):
        raise TorrentModelError("Expected UTC snapshot observation times.")

    tasks = []
    api_ids = set()
    aliases = set()
    for position, entry in enumerate(payload):
        try:
            task = _task(entry)
        except TorrentModelError as error:
            raise TorrentModelError(f"Task index {position}. {error}") from None
        identity = task.identity
        if identity.api_id in api_ids:
            raise TorrentModelError(f"Task index {position}. Duplicate API hash.")
        if aliases.intersection(identity.infohash_aliases):
            raise TorrentModelError(f"Task index {position}. Duplicate full infohash alias.")
        api_ids.add(identity.api_id)
        aliases.update(identity.infohash_aliases)
        tasks.append(task)
    return TorrentSnapshot(app_version, webapi_version, started_at, observed_at, tuple(tasks))


def fetch_torrent_snapshot(client: QBittorrentClient) -> TorrentSnapshot:
    """Fetch a single full listing using the client's verified session."""
    app_version = client.app_version()
    webapi_version = client.webapi_version()
    started_at = datetime.now(timezone.utc)
    payload = client.torrents_info(include_files=True)
    observed_at = datetime.now(timezone.utc)
    return parse_torrent_snapshot(payload, app_version=app_version, webapi_version=webapi_version,
                                  started_at=started_at, observed_at=observed_at)
