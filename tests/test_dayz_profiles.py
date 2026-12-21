import json
import tempfile
import unittest
from pathlib import Path

import dayz_profiles


class DayZProfileTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name) / "profiles.json"

    def tearDown(self):
        self.temp.cleanup()

    def legacy(self):
        return {
            "server_name": "Legacy Livonia",
            "nitrado_service_id": "123456",
            "nitrado_api_token": "secret-token",
            "ftp_password": "secret-password",
            "map_name": "Livonia",
            "enabled": True,
        }

    def test_existing_single_server_migrates_without_losing_credentials(self):
        profiles = dayz_profiles.list_profiles(self.path, "100", self.legacy())
        self.assertEqual(len(profiles), 1)
        self.assertEqual(profiles[0]["id"], dayz_profiles.LEGACY_PROFILE_ID)
        self.assertTrue(profiles[0]["active"])
        self.assertTrue(profiles[0]["nitrado_api_token_configured"])
        self.assertNotIn("nitrado_api_token", profiles[0])
        full = dayz_profiles.get_profile(self.path, "100", legacy_config=self.legacy())
        self.assertEqual(full["nitrado_api_token"], "secret-token")
        self.assertEqual(full["ftp_password"], "secret-password")

    def test_profiles_are_isolated_by_discord_guild(self):
        first = dayz_profiles.create_profile(self.path, "100", {
            "server_name": "Chernarus", "nitrado_service_id": "111"
        })
        second = dayz_profiles.create_profile(self.path, "200", {
            "server_name": "Sakhal", "nitrado_service_id": "222"
        })
        self.assertEqual([p["id"] for p in dayz_profiles.list_profiles(self.path, "100")], [first])
        self.assertEqual([p["id"] for p in dayz_profiles.list_profiles(self.path, "200")], [second])

    def test_select_and_delete_profile(self):
        first = dayz_profiles.create_profile(self.path, "100", {
            "server_name": "One", "nitrado_service_id": "111"
        })
        second = dayz_profiles.create_profile(self.path, "100", {
            "server_name": "Two", "nitrado_service_id": "222"
        })
        dayz_profiles.select_profile(self.path, "100", second)
        self.assertTrue(next(p for p in dayz_profiles.list_profiles(self.path, "100") if p["id"] == second)["active"])
        active = dayz_profiles.delete_profile(self.path, "100", second)
        self.assertEqual(active, first)
        with self.assertRaises(ValueError):
            dayz_profiles.delete_profile(self.path, "100", first)

    def test_update_keeps_existing_secrets_when_form_is_blank(self):
        profile_id = dayz_profiles.create_profile(self.path, "100", {
            "server_name": "One", "nitrado_service_id": "111",
            "nitrado_api_token": "keep-me", "ftp_password": "keep-this"
        })
        updated = dayz_profiles.update_profile(self.path, "100", profile_id, {
            "server_name": "One renamed", "nitrado_service_id": "111",
            "nitrado_api_token": "", "ftp_password": ""
        })
        self.assertEqual(updated["nitrado_api_token"], "keep-me")
        self.assertEqual(updated["ftp_password"], "keep-this")


if __name__ == "__main__":
    unittest.main()
