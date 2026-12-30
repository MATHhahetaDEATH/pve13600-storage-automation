"""Test storage planning against in-memory observations."""

import sys
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app/server"))
from storage import (MAX_BYTES, MockStorageBackend, StoragePath, StoragePlanner,
                     StorageStatus, StorageTarget, simulation_planner)


class PlannerTest(unittest.TestCase):
    targets = (
        StorageTarget("array", "Source", "array-mount"),
        StorageTarget("active", "Target", "active-mount"),
        StorageTarget("cache", "Staging", "cache-mount"),
    )
    source = StoragePath("array", "resources/片名.mkv")
    destination = StoragePath("active", "resources/片名.mkv")
    array = StorageStatus(True, True, "array-mount", False, False, 20, 18)
    active = replace(array, mount_identity="active-mount", free_bytes=10)

    def planner(self, **overrides):
        observations = {"array": self.array, "active": self.active}
        observations.update(overrides)
        return StoragePlanner(self.targets, MockStorageBackend(observations))

    def test_online_exact_bytes_and_insufficient_space(self):
        planner = self.planner()
        self.assertTrue(planner.preview(self.source, self.destination, 10, "relocation")["allowed"])
        blocked = planner.preview(self.source, self.destination, 11, "relocation")
        self.assertFalse(blocked["allowed"])
        self.assertEqual(blocked["blockers"], [
            {"role": "destination", "storage_id": "active", "code": "insufficient_space"}
        ])

    def test_protection_and_unavailable_states_block_both_ends(self):
        cases = [
            ("offline", {"online": False}),
            ("unmounted", {"mounted": False}),
            ("mount_identity_mismatch", {"mount_identity": "wrong"}),
            ("read_only", {"read_only": True}),
            ("maintenance", {"maintenance": True}),
            ("unknown_status", {"mounted": None}),
            ("unknown_status", {"mount_identity": None}),
            ("unknown_status", {"free_bytes": None}),
            ("invalid_capacity", {"free_bytes": -1}),
            ("invalid_capacity", {"free_bytes": 21}),
            ("invalid_capacity", {"free_bytes": True}),
            ("invalid_capacity", {"total_bytes": 1.5}),
            ("invalid_capacity", {"total_bytes": MAX_BYTES + 1}),
        ]
        for code, fields in cases:
            for target_id, role in (("array", "source"), ("active", "destination")):
                with self.subTest(code=code, fields=fields, role=role):
                    observed = replace(getattr(self, target_id), **fields)
                    planner = self.planner(**{target_id: observed})
                    plan = planner.preview(self.source, self.destination, 1, "relocation")
                    self.assertFalse(plan["allowed"])
                    self.assertIn({"role": role, "storage_id": target_id, "code": code},
                                  plan["blockers"])

    def test_missing_observation_is_unknown(self):
        planner = StoragePlanner(self.targets, MockStorageBackend({"array": self.array}))
        self.assertIsNone(planner.statuses()[1]["online"])
        self.assertIn("unknown_status", planner.statuses()[1]["blockers"])
        self.assertFalse(planner.preview(self.source, self.destination, 1, "relocation")["allowed"])

    def test_invalid_paths_and_target_ids(self):
        planner = self.planner()
        cases = [
            StoragePath("array", path) for path in (
                "", "/resources/a", "//resources/a", "resources", "resources/",
                "resources/../a", "resources/./a", "resources//a", "other/a",
                "resources/.. /a", "resources/%2e%2e/a", "resources/%252e", "resources/a\x00",
                "resources/a\n", "resources/a\\b", "C:/resources/a", "resources/" + "a" * 1024,
            )
        ] + [StoragePath("unknown", "resources/a"), StoragePath([], "resources/a")]
        for location in cases:
            with self.subTest(location=location), self.assertRaises(ValueError):
                planner.preview(location, self.destination, 1, "relocation")
        with self.assertRaises(ValueError):
            planner.preview(self.source, StoragePath("array", "resources/other"), 1, "relocation")

    def test_invalid_byte_values(self):
        for size in (True, "1", 1.0, None, 0, -1, MAX_BYTES + 1):
            with self.subTest(size=size), self.assertRaises(ValueError):
                self.planner().preview(self.source, self.destination, size, "relocation")

    def test_repeat_is_pure_and_active_seeding_policy_is_independent(self):
        planner = simulation_planner()
        cache = StoragePath("cache", "resources/example")
        with patch("builtins.open", side_effect=AssertionError("unexpected filesystem access")), \
                patch("socket.socket", side_effect=AssertionError("unexpected network access")):
            states = planner.statuses()
            first = planner.preview(self.source, self.destination, 1, "active_seeding")
            second = planner.preview(self.source, self.destination, 1, "active_seeding")
            self.assertTrue(first["dry_run"])
            self.assertTrue(first["allowed"])
            self.assertEqual(first, second)
            self.assertEqual(first["source"], {"storage_id": "array", "relative_path": "resources/片名.mkv"})
            self.assertEqual(first["destination"], {"storage_id": "active", "relative_path": "resources/片名.mkv"})
            self.assertEqual(planner.statuses(), states)
            self.assertEqual({state["storage_id"] for state in states}, {"array", "cache", "active"})
            blocked = planner.preview(self.source, cache, 1, "active_seeding")
            self.assertEqual({reason["code"] for reason in blocked["blockers"]},
                             {"read_only", "destination_policy"})

    def test_writable_cache_is_only_allowed_for_manual_relocation(self):
        cache = StoragePath("cache", "resources/example")
        observed_cache = replace(self.array, mount_identity="cache-mount")
        planner = self.planner(cache=observed_cache)
        automated = planner.preview(cache, self.destination, 1, "active_seeding")
        self.assertFalse(automated["allowed"])
        self.assertEqual(automated["blockers"], [
            {"role": "source", "storage_id": "cache", "code": "source_policy"}
        ])
        self.assertTrue(planner.preview(cache, self.destination, 1, "relocation")["allowed"])
        self.assertTrue(planner.preview(self.source, cache, 1, "relocation")["allowed"])
        offline = self.planner(cache=replace(observed_cache, online=False))
        blocked = offline.preview(cache, self.destination, 1, "active_seeding")
        self.assertEqual({reason["code"] for reason in blocked["blockers"]},
                         {"offline", "source_policy"})
