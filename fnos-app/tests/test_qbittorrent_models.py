"""Synthetic qBittorrent full listings and a mock verified client."""

import sys
import traceback
import unittest
from dataclasses import FrozenInstanceError
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import create_autospec

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app/server"))
from qbittorrent_client import QBittorrentClient, QBittorrentHTTPError, QBittorrentNotLoggedInError
from qbittorrent_models import (TorrentFileState, TorrentKind, TorrentModelError,
                               fetch_torrent_snapshot, parse_torrent_snapshot)

V1 = "a1" * 20
V2 = "b2" * 32
NOW = datetime(2027, 1, 2, tzinfo=timezone.utc)
OBSERVATION = dict(app_version="v5.3.2", webapi_version="2.16.2", started_at=NOW, observed_at=NOW)


def file_entry(index=0, **changes):
    return {"index": index, "name": "sample.bin", "size": 8, "progress": 1, "priority": 1, **changes}


def task(**changes):
    return {
        "hash": V1, "infohash_v1": V1, "infohash_v2": "", "name": "sample", "state": "uploading",
        "has_metadata": True, "save_path": "/save", "download_path": "", "content_path": "/save/sample.bin",
        "root_path": "", "size": 8, "total_size": 8, "amount_left": 0, "completed": 8, "progress": 1,
        "downloaded": 8, "uploaded": 12, "downloaded_session": 2, "uploaded_session": 0,
        "dlspeed": 0, "upspeed": 3, "ratio": 1.5, "time_active": 30, "seeding_time": 20,
        "added_on": 100, "completion_on": 110, "last_activity": 120, "files": [file_entry()], **changes,
    }


def magnet():
    entry = task(has_metadata=False, state="metaDL", total_size=-1, size=0, completed=0, progress=0,
                 content_path="", root_path="", completion_on=-1, last_activity=100)
    del entry["files"]
    return entry


def parse(*entries):
    return parse_torrent_snapshot(list(entries), **OBSERVATION)


class TorrentModelTest(unittest.TestCase):
    def test_identity_and_hybrid_transition(self):
        before = parse(magnet()).tasks[0].identity
        v2 = parse(task(hash=V2[:40].upper(), infohash_v1="", infohash_v2=V2.upper())).tasks[0].identity
        hybrid = parse(task(hash=V2[:40], infohash_v1=V1.upper(), infohash_v2=V2)).tasks[0].identity
        self.assertEqual((before.kind, v2.kind, hybrid.kind), (TorrentKind.V1, TorrentKind.V2, TorrentKind.HYBRID))
        self.assertEqual((before.api_id, v2.api_id, hybrid.api_id), (V1, V2[:40], V2[:40]))
        self.assertEqual(before.infohash_aliases, (V1,))
        self.assertEqual(v2.infohash_aliases, (V2,))
        self.assertEqual(hybrid.infohash_aliases, (V1, V2))
        self.assertIsNone(before.infohash_v2)
        self.assertIsNone(v2.infohash_v1)

    def test_invalid_hashes_and_relations(self):
        for changes in ({"hash": V2}, {"hash": V1 + "\n"}, {"hash": "c" * 40}, {"infohash_v1": ""},
                        {"infohash_v1": "g" * 40}, {"infohash_v1": "0" * 40}, {"infohash_v2": V2[:40]},
                        {"infohash_v2": "0" * 64}, {"infohash_v2": None}, {"infohash_v2": V2},
                        {"hash": V2[:40], "infohash_v1": "", "infohash_v2": V2[:-1] + "z"}):
            with self.subTest(changes=changes), self.assertRaises(TorrentModelError):
                parse(task(**changes))

    def test_duplicate_ids_and_aliases_reject_entire_listing(self):
        with self.assertRaisesRegex(TorrentModelError, "Duplicate API"):
            parse(task(), task(hash=V1.upper(), infohash_v1=V1.upper()))
        with self.assertRaisesRegex(TorrentModelError, "Duplicate full infohash"):
            parse(magnet(), task(hash=V2[:40], infohash_v2=V2))
        with self.assertRaisesRegex(TorrentModelError, "Duplicate API"):
            parse(task(hash=V2[:40], infohash_v2=V2),
                  task(hash=V2[:40], infohash_v1="", infohash_v2=V2[:40] + "f" * 24))

    def test_magnet_and_empty_files_are_distinct(self):
        pending = parse(magnet()).tasks[0]
        empty = parse(task(files=[], total_size=0, size=0, completed=0, progress=0)).tasks[0]
        self.assertEqual(pending.file_state, TorrentFileState.NO_METADATA)
        self.assertEqual(empty.file_state, TorrentFileState.EMPTY)
        self.assertIsNone(pending.total_size)
        self.assertEqual(empty.total_size, 0)
        self.assertEqual((pending.content_path, pending.root_path), ("", ""))
        for item in (pending, empty):
            self.assertEqual(item.files, ())
            self.assertIsNone(item.all_visible_files_reported_complete)
        self.assertIsNone(pending.selected_content_reported_complete)
        for data in (dict(magnet(), files=[]), task(files=None), task(files={}), task(files=[False]),
                     task(total_size=-1)):
            with self.assertRaises(TorrentModelError):
                parse(data)

    def test_layout_and_current_location_are_preserved(self):
        single = parse(task()).tasks[0]
        self.assertEqual((single.content_path, single.root_path), ("/save/sample.bin", ""))
        for root, paths in (("/temp/group", ("group/a", "group/b")), ("", ("a", "b"))):
            entries = [file_entry(i, name=name, size=4) for i, name in enumerate(paths)]
            item = parse(task(files=entries, download_path="/temp", content_path=root or "/temp",
                              root_path=root)).tasks[0]
            self.assertEqual((item.save_path, item.download_path), ("/save", "/temp"))
            self.assertEqual((item.content_path, item.root_path), (root or "/temp", root))
            self.assertEqual(tuple(f.name for f in item.files), paths)

    def test_lexical_paths_preserve_original_names(self):
        for name in ("/abs", "../a", "a/../b", "a//b", "a/./b", "a/", "", "C:/a", "a\\b", "a\nfile"):
            with self.subTest(name=name):
                item = parse(task(files=[file_entry(name=name)])).tasks[0].files[0]
                self.assertEqual(item.name, name)
                self.assertFalse(item.path_is_lexically_safe)
        for name in ("e\u0301/雪 + #.mkv", "é/字幕.srt", ".hidden", "a..b"):
            item = parse(task(files=[file_entry(name=name)])).tasks[0].files[0]
            self.assertEqual(item.name, name)
            self.assertTrue(item.path_is_lexically_safe)
        for name in ("a\0b", "\ud800"):
            with self.assertRaises(TorrentModelError):
                parse(task(files=[file_entry(name=name)]))

    def test_file_indices_must_match_full_api_order(self):
        for indices in ((1,), (0, 0), (0, 2), (1, 0), (-1,), (False,), (0.0,)):
            with self.subTest(indices=indices), self.assertRaises(TorrentModelError):
                parse(task(files=[file_entry(i) for i in indices]))

    def test_selected_and_visible_completion_padding_and_zero_bytes(self):
        files = [file_entry(), file_entry(1, size=4, priority=0, progress=0.25), file_entry(2, size=0)]
        item = parse(task(files=files, total_size=16)).tasks[0]
        self.assertEqual(item.file_state, TorrentFileState.AVAILABLE)
        self.assertTrue(item.files[0].selected)
        self.assertFalse(item.files[1].selected)
        self.assertEqual(item.files[2].size, 0)
        self.assertEqual(sum(f.size for f in item.files), 12)
        self.assertTrue(item.selected_content_reported_complete)
        self.assertFalse(item.all_visible_files_reported_complete)
        self.assertTrue(parse(task()).tasks[0].all_visible_files_reported_complete)
        self.assertFalse(parse(task(progress=0.5, amount_left=4, completed=4)).tasks[0].selected_content_reported_complete)

    def test_sentinels_and_independent_counters(self):
        item = parse(task(added_on=-1, completion_on=-1, last_activity=-1, ratio=-1)).tasks[0]
        self.assertEqual((item.added_on, item.completion_on, item.last_activity), (None, None, None))
        self.assertTrue(item.ratio_at_limit)
        self.assertEqual((item.uploaded, item.uploaded_session), (12, 0))
        self.assertEqual((item.downloaded, item.downloaded_session), (8, 2))
        zero = parse(task(added_on=0, last_activity=0, ratio=0)).tasks[0]
        self.assertEqual((zero.added_on, zero.last_activity), (0, 0))
        self.assertFalse(zero.ratio_at_limit)

    def test_unknown_and_checking_states_do_not_imply_completion(self):
        for state in ("futureState", "unknown", "checkingUP", "checkingDL", "checkingResumeData"):
            item = parse(task(state=state)).tasks[0]
            self.assertEqual(item.state, state)
            self.assertEqual(item.state_is_known, state.startswith("checking"))
            self.assertIsNone(item.selected_content_reported_complete)

    def test_all_core_fields_required(self):
        for key in task():
            entry = task()
            del entry[key]
            with self.subTest(key=key), self.assertRaises(TorrentModelError):
                parse(entry)
        for key in file_entry():
            entry = file_entry()
            del entry[key]
            with self.subTest(key=key), self.assertRaises(TorrentModelError):
                parse(task(files=[entry]))

    def test_invalid_core_values(self):
        for key, value in task().items():
            if type(value) is int and key != "progress":
                for invalid in (True, 1.0, -2, 1 << 63):
                    with self.subTest(key=key, invalid=invalid), self.assertRaises(TorrentModelError):
                        parse(task(**{key: invalid}))
            if type(value) is str:
                for invalid in (None, "a\0b"):
                    with self.subTest(key=key), self.assertRaises(TorrentModelError):
                        parse(task(**{key: invalid}))
        for invalid in (True, "1", float("nan"), float("inf"), float("-inf"), -0.1, 1.01):
            with self.assertRaises(TorrentModelError):
                parse(task(progress=invalid))
            with self.assertRaises(TorrentModelError):
                parse(task(files=[file_entry(progress=invalid)]))
        for invalid in (False, "1", -2, float("inf"), float("nan")):
            with self.assertRaises(TorrentModelError):
                parse(task(ratio=invalid))
        for changes in ({"size": -1}, {"size": False}, {"priority": -1}, {"priority": 8}, {"priority": True}):
            with self.assertRaises(TorrentModelError):
                parse(task(files=[file_entry(**changes)]))
        with self.assertRaises(TorrentModelError):
            parse(task(has_metadata=1))

    def test_immutable_snapshot_and_no_unused_fields(self):
        source = task(magnet_uri="private", tracker="private", comment="private")
        snapshot = parse(source)
        item = snapshot.tasks[0]
        source["files"].clear()
        self.assertIsInstance(snapshot.tasks, tuple)
        self.assertIsInstance(item.files, tuple)
        self.assertEqual(len(item.files), 1)
        for model, key in ((snapshot, "tasks"), (item, "files"), (item.identity, "api_id"), (item.files[0], "name")):
            with self.assertRaises(FrozenInstanceError):
                setattr(model, key, None)
        for key in ("magnet_uri", "tracker", "comment"):
            self.assertFalse(hasattr(item, key))

    def test_sensitive_values_absent_from_repr_and_failure(self):
        source = task(name="private-title", state="private-state", save_path="/private-path",
                      files=[file_entry(name="private-file")], comment="private-comment")
        snapshot = parse(source)
        item = snapshot.tasks[0]
        rendered = repr((snapshot, item, item.identity, item.files[0]))
        invalid = dict(source, hash=V2[:40], infohash_v1="", infohash_v2=V2, progress="private-response")
        try:
            parse(task(), invalid)
        except TorrentModelError as error:
            self.assertIn("Task index 1", str(error))
            rendered += repr(error) + traceback.format_exc()
        else:
            self.fail("Expected a model error")
        for secret in (V1, V2, V2[:40], "private-", "sample.bin"):
            self.assertNotIn(secret, rendered)

    def test_invalid_snapshot_envelope(self):
        for payload in (None, {}, [None]):
            with self.assertRaises(TorrentModelError):
                parse_torrent_snapshot(payload, **OBSERVATION)
        for changes in ({"webapi_version": "other"}, {"started_at": NOW.replace(tzinfo=None)}):
            with self.assertRaises(TorrentModelError):
                parse_torrent_snapshot([], **(OBSERVATION | changes))


class SnapshotFetchTest(unittest.TestCase):
    def setUp(self):
        self.client = create_autospec(QBittorrentClient, instance=True)
        self.client.app_version.return_value = "v5.3.2"
        self.client.webapi_version.return_value = "2.16.2"

    def test_single_full_request_and_utc_observation(self):
        self.client.torrents_info.return_value = [task()]
        before = datetime.now(timezone.utc)
        snapshot = fetch_torrent_snapshot(self.client)
        self.assertLessEqual(before, snapshot.started_at)
        self.assertLessEqual(snapshot.started_at, snapshot.observed_at)
        self.assertLessEqual(snapshot.observed_at, datetime.now(timezone.utc))
        self.assertEqual((snapshot.app_version, snapshot.webapi_version), ("v5.3.2", "2.16.2"))
        self.assertEqual(len(snapshot.tasks), 1)
        self.client.torrents_info.assert_called_once_with(include_files=True)
        self.client.torrent_files.assert_not_called()
        self.client.login.assert_not_called()
        self.client.logout.assert_not_called()

    def test_empty_is_valid(self):
        self.client.torrents_info.return_value = []
        self.assertEqual(fetch_torrent_snapshot(self.client).tasks, ())
        self.client.torrents_info.assert_called_once_with(include_files=True)

    def test_http_failure_propagates_without_retry(self):
        self.client.torrents_info.side_effect = QBittorrentHTTPError(503)
        with self.assertRaises(QBittorrentHTTPError):
            fetch_torrent_snapshot(self.client)
        self.client.torrents_info.assert_called_once_with(include_files=True)
        self.client.login.assert_not_called()
        self.client.logout.assert_not_called()

    def test_invalid_second_task_fails_whole_fetch(self):
        self.client.torrents_info.return_value = [task(), task(hash=V2[:40], infohash_v2=V2, files=[{}])]
        with self.assertRaisesRegex(TorrentModelError, "Task index 1"):
            fetch_torrent_snapshot(self.client)
        self.client.torrents_info.assert_called_once_with(include_files=True)

    def test_unverified_client_fails_before_listing(self):
        self.client.app_version.side_effect = QBittorrentNotLoggedInError()
        with self.assertRaises(QBittorrentNotLoggedInError):
            fetch_torrent_snapshot(self.client)
        self.client.torrents_info.assert_not_called()
