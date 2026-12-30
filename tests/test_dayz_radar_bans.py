import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import dayz_features


class RadarKillBanZoneTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.data_file = Path(self.temp.name) / "dayz_features.json"
        self.patch = patch.object(dayz_features, "DATA_FILE", self.data_file)
        self.patch.start()
        dayz_features._mutate("123", lambda guild: guild.update({
            "zones": {
                "harbour": {
                    "type": "radar",
                    "name": "Harbour",
                    "visibility": "admin",
                    "x": 100.0,
                    "z": 200.0,
                    "radius": 50.0,
                    "channel_id": "456",
                    "ban_rules": {"kill": True},
                    "ignore": [],
                }
            }
        }))

    def tearDown(self):
        self.patch.stop()
        self.temp.cleanup()

    def event(self, **changes):
        event = {
            "type": "kill",
            "killer": "Shooter",
            "killer_guid": "K123",
            "victim": "Victim",
            "killer_pos": {"x": 110, "z": 210, "y": 3},
        }
        event.update(changes)
        return event

    def test_enabled_admin_radar_matches_killer_position(self):
        matches = dayz_features.radar_kill_ban_zones("123", self.event())
        self.assertEqual([key for key, _zone in matches], ["harbour"])

    def test_kill_rule_off_does_not_match(self):
        dayz_features._mutate("123", lambda guild: guild["zones"]["harbour"]["ban_rules"].update(kill=False))
        self.assertEqual(dayz_features.radar_kill_ban_zones("123", self.event()), [])

    def test_non_admin_radar_does_not_match(self):
        dayz_features._mutate("123", lambda guild: guild["zones"]["harbour"].update(visibility="public"))
        self.assertEqual(dayz_features.radar_kill_ban_zones("123", self.event()), [])

    def test_outside_radius_does_not_match(self):
        self.assertEqual(
            dayz_features.radar_kill_ban_zones(
                "123", self.event(killer_pos={"x": 500, "z": 500, "y": 3})
            ),
            [],
        )

    def test_ignored_killer_does_not_match(self):
        dayz_features._mutate("123", lambda guild: guild["zones"]["harbour"].update(ignore=["Shooter"]))
        self.assertEqual(dayz_features.radar_kill_ban_zones("123", self.event()), [])

    def test_missing_killer_identity_or_position_does_not_match(self):
        self.assertEqual(dayz_features.radar_kill_ban_zones("123", self.event(killer_guid="")), [])
        self.assertEqual(dayz_features.radar_kill_ban_zones("123", self.event(killer_pos=None)), [])


if __name__ == "__main__":
    unittest.main()
