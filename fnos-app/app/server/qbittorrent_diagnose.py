#!/usr/bin/env python3.11
"""Run one read-only qBittorrent diagnosis as the fnOS package account."""

import json
import os
import pwd
import sys

import qbittorrent_client as qbt
from qbittorrent_config import QBittorrentConfigError, load_qbittorrent_config
from qbittorrent_models import TorrentFileState, TorrentModelError, fetch_torrent_snapshot

PACKAGE_USER = "pvestorage_lab"
_ERROR_CODES = (
    (qbt.QBittorrentAuthenticationError, "authentication_failed"),
    (qbt.QBittorrentPermissionError, "permission_denied"),
    (qbt.QBittorrentTimeoutError, "timeout"),
    (qbt.QBittorrentTransportError, "connection_failed"),
    (qbt.QBittorrentHTTPError, "http_error"),
    (qbt.QBittorrentProtocolError, "protocol_error"),
    (qbt.QBittorrentUnsupportedVersionError, "unsupported_version"),
    (qbt.QBittorrentResponseTooLargeError, "response_too_large"),
    (qbt.QBittorrentNotLoggedInError, "session_unavailable"),
    (TorrentModelError, "model_error"),
)
_CONFIG_CODES = frozenset({"invalid_config_root", "missing_config", "unsafe_permissions",
                           "invalid_config", "configuration_unavailable"})


def _is_package_user():
    uid = os.geteuid()
    try:
        return uid != 0 and pwd.getpwuid(uid).pw_name == PACKAGE_USER
    except KeyError:
        return False


def _failure(stage, code, exit_code):
    payload = {"result": "error", "stage": stage, "code": code}
    if stage != "arguments":
        payload["mode"] = "observation"
    return exit_code, payload


def _summary(snapshot):
    tasks = snapshot.tasks
    return {
        "result": "ok",
        "mode": "observation",
        "app_version": snapshot.app_version,
        "webapi_version": snapshot.webapi_version,
        "task_count": len(tasks),
        "metadata_ready_count": sum(task.has_metadata for task in tasks),
        "file_list_available_count": sum(task.file_state is TorrentFileState.AVAILABLE for task in tasks),
        "file_list_empty_count": sum(task.file_state is TorrentFileState.EMPTY for task in tasks),
        "file_count": sum(len(task.files) for task in tasks),
        "unsafe_file_path_count": sum(not file.path_is_lexically_safe for task in tasks for file in task.files),
    }


def _diagnose(argv):
    stage = "arguments"
    try:
        if argv not in (["--mode", "observation"], ["--mode=observation"]):
            return _failure(stage, "invalid_arguments", 2)

        stage = "identity"
        if not _is_package_user():
            return _failure(stage, "package_user_required", 2)

        stage = "config"
        try:
            config = load_qbittorrent_config(os.environ.get("TRIM_PKGETC"))
        except QBittorrentConfigError as error:
            # Only emit codes from the configuration contract.
            code = str(error)
            if code not in _CONFIG_CODES:
                return _failure(stage, "internal_error", 1)
            return _failure(stage, code, 2)

        stage = "login"
        client = qbt.QBittorrentClient(port=8080, timeout=config.timeout_seconds)
        client.login(config.username, config.password)
        stage = "snapshot"
        snapshot_finished = False
        try:
            snapshot = fetch_torrent_snapshot(client)
            summary = _summary(snapshot)
            snapshot_finished = True
        finally:
            if snapshot_finished:
                stage = "logout"
            try:
                client.logout()
            except Exception:
                if snapshot_finished:
                    raise
        return 0, summary
    except Exception as error:
        code = next((code for error_type, code in _ERROR_CODES if isinstance(error, error_type)), "internal_error")
        return _failure(stage, code, 1)


def main(argv=None):
    exit_code, payload = _diagnose(sys.argv[1:] if argv is None else argv)
    print(json.dumps(payload, sort_keys=True))
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
