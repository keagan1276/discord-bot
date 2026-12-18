import unittest

# Regression coverage for Nitrado restart detection and safe JSON rotation.
from unittest.mock import patch

import dayz_rotator


class DayZRotatorTests(unittest.TestCase):
    def test_normalizes_nitrado_online_status_variants(self):
        for status in ("started", "running", "online"):
            with self.subTest(status=status):
                self.assertTrue(dayz_rotator.nitrado_status_is_online(status))
        for status in ("stopped", "offline", "stopping"):
            with self.subTest(status=status):
                self.assertFalse(dayz_rotator.nitrado_status_is_online(status))

    def test_detects_restart_when_polling_misses_intermediate_offline_state(self):
        self.assertTrue(dayz_rotator.nitrado_restart_detected(
            {"status": "running", "last_status_change": "100"},
            {"status": "online", "last_status_change": "200"},
        ))

    def test_detects_nitrado_restart_from_stopped_or_restarted_status(self):
        self.assertTrue(dayz_rotator.nitrado_restart_detected(
            {"status": "stopped", "last_status_change": "100"},
            {"status": "started", "last_status_change": "200"},
        ))
        self.assertTrue(dayz_rotator.nitrado_restart_detected(
            {"status": "started", "last_status_change": "100"},
            {"status": "started", "last_status_change": "200"},
        ))
        self.assertFalse(dayz_rotator.nitrado_restart_detected(
            {"status": "started", "last_status_change": "100"},
            {"status": "started", "last_status_change": "100"},
        ))
        self.assertFalse(dayz_rotator.nitrado_restart_detected(
            {"status": "started", "last_status_change": "100"},
            {"status": "stopping", "last_status_change": "200"},
        ))
        self.assertFalse(dayz_rotator.nitrado_restart_detected(
            {},
            {"status": "started", "last_status_change": "200"},
        ))

    def test_sequential_rotation_order_wraps_after_three_files(self):
        self.assertEqual(
            dayz_rotator.SEQUENTIAL_ROTATION_FILES,
            (
                "1stcontainerrotate.json",
                "2nd rotatemovecontainer.json",
                "3rdrotationcontainer.json",
            ),
        )


    def test_detects_pre_reset_nitrado_status_transition(self):
        self.assertTrue(dayz_rotator.nitrado_reset_starting(
            {"status": "started"}, {"status": "restarting"}
        ))
        self.assertTrue(dayz_rotator.nitrado_reset_starting(
            {"status": "started"}, {"status": "stopping"}
        ))
        self.assertFalse(dayz_rotator.nitrado_reset_starting(
            {"status": "stopped"}, {"status": "restarting"}
        ))
        self.assertFalse(dayz_rotator.nitrado_reset_starting(
            {"status": "started"}, {"status": "started"}
        ))

    def test_rotation_is_queued_two_minutes_after_server_returns_online(self):
        state = {}
        self.assertTrue(dayz_rotator.rotation_due(state, 1000))
        dayz_rotator.record_rotation_success(state, 1000)
        self.assertFalse(dayz_rotator.rotation_due(state, 2000))
        due_at = dayz_rotator.queue_rotation_after_reset(state, 2000)
        self.assertEqual(due_at, 2120)
        self.assertFalse(dayz_rotator.rotation_due(state, 2119))
        self.assertTrue(dayz_rotator.rotation_due(state, 2120))

    def test_pending_rotation_schedule_survives_bot_restart(self):
        persisted = {
            "initialized": True,
            "pending_rotation": True,
            "pending_rotation_at": 12000,
        }
        self.assertFalse(dayz_rotator.rotation_due(persisted, 11999))
        self.assertTrue(dayz_rotator.rotation_due(persisted, 12000))
        dayz_rotator.record_rotation_success(persisted, 12000)
        self.assertFalse(dayz_rotator.rotation_due(persisted, 20000))
        self.assertNotIn("pending_rotation_at", persisted)

    def test_rejects_unsafe_remote_paths(self):
        for value in ("../outside.json", "/absolute/file.json", "custom/../../file.json"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                dayz_rotator.safe_remote_path(value)

    def test_validates_json_objects_and_arrays(self):
        self.assertEqual(dayz_rotator.validate_json_text('{"ok": true}'), {"ok": True})
        self.assertEqual(dayz_rotator.validate_json_text('[1, 2]'), [1, 2])
        with self.assertRaises(ValueError):
            dayz_rotator.validate_json_text("{broken")
        with self.assertRaises(ValueError):
            dayz_rotator.validate_json_text('"scalar"')

    def test_only_explicitly_selected_available_json_files_are_used(self):
        group = {"selected_files": ["a.json", "missing.json", "../unsafe.json", "notes.txt"]}
        self.assertEqual(
            dayz_rotator.selected_group_files(group, ["a.json", "b.json"]),
            ["a.json"],
        )

    def test_user_can_select_all_ten_files_for_one_rotation(self):
        names = [f"event_{index}.json" for index in range(10)]
        group = {"name": "Dpp_Airdrop", "selected_files": names, "active_count": 10}
        chosen, state = dayz_rotator.choose_rotation_files(
            group, names, {}, rng=dayz_rotator._OrderedRandom()
        )
        self.assertEqual(set(chosen), set(names))
        self.assertEqual(state["remaining"], [])

    def test_random_cycle_does_not_repeat_until_all_selected_files_are_used(self):
        names = [f"event_{index}.json" for index in range(7)]
        group = {"id": "airdrops", "selected_files": names, "active_count": 2}
        state = {}
        seen = []
        rng = __import__("random").Random(7)
        for _ in range(4):
            chosen, state = dayz_rotator.choose_rotation_files(group, names, state, rng=rng)
            self.assertFalse(set(seen).intersection(chosen))
            seen.extend(chosen)
        self.assertEqual(set(seen), set(names))

    def test_gameplay_adds_and_removes_only_rotator_owned_paths(self):
        original = {"objectSpawnersArr": ["custom/admin.json", "custom/other.json"]}
        updated = dayz_rotator.gameplay_with_managed_files(
            original, ["custom/dpp_rotator_airdrop_1.json"]
        )
        self.assertEqual(
            updated["objectSpawnersArr"],
            ["custom/admin.json", "custom/other.json", "custom/dpp_rotator_airdrop_1.json"],
        )
        restored = dayz_rotator.remove_managed_files(
            updated, ["custom/dpp_rotator_airdrop_1.json"]
        )
        self.assertEqual(restored, original)

    def test_gameplay_updates_only_nested_worldsdata_spawner_array(self):
        original = {
            "WorldsData": {"objectSpawnersArr": ["custom/admin.json", "custom/old.json"]},
            "OtherSettings": {"keep": True},
        }
        updated = dayz_rotator.remove_managed_files(
            original, ["custom/old.json"]
        )
        updated = dayz_rotator.gameplay_with_managed_files(
            updated, ["custom/dpp_rotator_airdrop_1.json"]
        )
        self.assertEqual(
            updated["WorldsData"]["objectSpawnersArr"],
            ["custom/admin.json", "custom/dpp_rotator_airdrop_1.json"],
        )
        self.assertTrue(updated["OtherSettings"]["keep"])
        self.assertEqual(
            original["WorldsData"]["objectSpawnersArr"],
            ["custom/admin.json", "custom/old.json"],
        )

    def test_execute_rotation_activates_one_file_and_advances_sequence(self):
        config_path = "/games/test/ftproot/mission/cfggameplay.json"
        custom_dir = "/games/test/ftproot/dayzxb_missions/dayzOffline.enoch/custom"
        original = {
            "WorldsData": {"objectSpawnersArr": ["custom/admin.json", "custom/dpp_rotator_old.json"]},
            "OtherSettings": {"keep": True},
        }
        payloads = {
            "1stcontainerrotate.json": '{"Objects": [{"name": "First"}]}',
            "2nd rotatemovecontainer.json": '{"Objects": [{"name": "Second"}]}',
            "3rdrotationcontainer.json": '{"Objects": [{"name": "Third"}]}',
        }
        remote = {config_path: __import__("json").dumps(original)}
        writes = []

        def download(_config, path):
            return remote[path]

        def upload(_config, path, content):
            writes.append(path)
            remote[path] = content

        config = {
            "json_rotator": {
                "enabled": True,
                "custom_directory": "dayzxb_missions/dayzOffline.enoch/custom",
            }
        }
        state = {"managed_paths": ["custom/dpp_rotator_old.json"]}
        with (
            patch("dayz_shop._resolve_remote_delivery_paths", return_value=(config_path, custom_dir)),
            patch.object(
                dayz_rotator, "list_uploaded_json_files",
                return_value=[{"name": name} for name in payloads],
            ),
            patch.object(
                dayz_rotator, "read_uploaded_json_file",
                side_effect=lambda _guild, name: payloads[name],
            ),
            patch.object(dayz_rotator.dayz_sources, "_api_download_file", side_effect=download),
            patch.object(dayz_rotator.dayz_sources, "_api_write_file", side_effect=upload),
        ):
            results = []
            for _ in range(4):
                result = dayz_rotator.execute_rotation(config, state, "12345")
                results.append(result)

        self.assertEqual(
            [item["active_source"] for item in results],
            [
                "1stcontainerrotate.json",
                "2nd rotatemovecontainer.json",
                "3rdrotationcontainer.json",
                "1stcontainerrotate.json",
            ],
        )
        for result in results:
            self.assertTrue(result["verified"])
            self.assertEqual(len(result["managed_paths"]), 1)
        saved = __import__("json").loads(remote[config_path])
        spawners = saved["WorldsData"]["objectSpawnersArr"]
        active = [item for item in spawners if item.rsplit("/", 1)[-1].startswith("dpp_rotator_")]
        self.assertEqual(len(active), 1)
        self.assertEqual(state["sequence_index"], 1)
        self.assertTrue(saved["OtherSettings"]["keep"])
        self.assertEqual(len([path for path in writes if path == config_path]), 4)

    def test_execute_rotation_refuses_to_advance_if_a_required_file_is_missing(self):
        config = {"json_rotator": {"enabled": True}}
        state = {"sequence_index": 2}
        with (
            patch("dayz_shop._resolve_remote_delivery_paths", return_value=("config.json", "custom")),
            patch.object(dayz_rotator.dayz_sources, "_api_download_file", return_value='{"WorldsData":{"objectSpawnersArr":[]}}'),
            patch.object(dayz_rotator, "list_uploaded_json_files", return_value=[{"name": "1stcontainerrotate.json"}]),
        ):
            with self.assertRaisesRegex(ValueError, "missing"):
                dayz_rotator.execute_rotation(config, state, "12345")
        self.assertEqual(state["sequence_index"], 2)


    def test_dashboard_upload_library_validates_and_persists_json(self):
        import tempfile
        import os
        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, {"DAYZ_DATA_DIR": folder}):
            saved = dayz_rotator.save_uploaded_json_file("12345", "event.json", '{"Objects": []}')
            self.assertEqual(saved["name"], "event.json")
            self.assertEqual(
                dayz_rotator.read_uploaded_json_file("12345", "event.json"),
                '{"Objects": []}',
            )
            self.assertEqual(
                [item["name"] for item in dayz_rotator.list_uploaded_json_files("12345")],
                ["event.json"],
            )
            with self.assertRaises(ValueError):
                dayz_rotator.save_uploaded_json_file("12345", "../bad.json", "{}")
            with self.assertRaises(ValueError):
                dayz_rotator.save_uploaded_json_file("12345", "broken.json", "{broken")

    def test_remote_json_listing_checks_custom_folder_beside_gameplay_config(self):
        entries = [{"name": "Airdrop_East.json"}]
        with patch.object(
            dayz_rotator.dayz_sources,
            "_api_list_files",
            side_effect=[[], entries],
        ) as listing:
            files = dayz_rotator.list_json_files(
                {"json_rotator": {"config_file": "dayzxb/config/cfggameplay.json"}},
                "custom",
            )
        self.assertEqual([item["name"] for item in files], ["Airdrop_East.json"])
        self.assertEqual(listing.call_args_list[1].args[1], "dayzxb/config/custom")

    def test_legacy_custom_setting_also_checks_confirmed_nitrado_mission_folder(self):
        entries = [{"name": "Airdrop_East.json"}]
        with patch.object(
            dayz_rotator.dayz_sources,
            "_api_list_files",
            side_effect=[[], [], entries],
        ) as listing:
            files = dayz_rotator.list_json_files(
                {"json_rotator": {"config_file": "dayzxb/config/cfggameplay.json"}},
                "custom",
            )
        self.assertEqual([item["name"] for item in files], ["Airdrop_East.json"])
        self.assertEqual(
            listing.call_args_list[2].args[1],
            "dayzxb_missions/dayzOffline.enoch/custom",
        )

    def test_remote_json_listing_filters_non_json_and_rotator_outputs(self):
        entries = [
            {"name": "Airdrop_A.json"},
            {"name": "readme.txt"},
            {"name": "dpp_rotator_old_1.json"},
        ]
        with patch.object(dayz_rotator.dayz_sources, "_api_list_files", return_value=entries):
            files = dayz_rotator.list_json_files({"nitrado_api_token": "x"}, "custom")
        self.assertEqual([item["name"] for item in files], ["Airdrop_A.json"])


if __name__ == "__main__":
    unittest.main()
