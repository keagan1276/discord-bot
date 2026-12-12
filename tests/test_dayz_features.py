import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import dayz_features
import discord
from discord.ext import commands


class DayZFeatureStorageTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name) / "dayz_features.json"
        self.patch = patch.object(dayz_features, "DATA_FILE", self.path)
        self.patch.start()

    def tearDown(self):
        self.patch.stop()
        self.temp.cleanup()

    def test_kill_is_saved_for_heatmap(self):
        dayz_features.record_kill(123, {
            "killer": "Shooter", "victim": "Target", "weapon": "Rifle",
            "victim_pos": {"x": 100.5, "z": 200.25},
        })
        points = dayz_features.heatmap_data(123)
        self.assertEqual(len(points), 1)
        self.assertEqual(points[0]["x"], 100.5)
        self.assertEqual(points[0]["z"], 200.25)
        self.assertEqual(points[0]["victim"], "Target")

    def test_zone_records_are_separate(self):
        def save_zone(guild):
            guild["zones"]["trader"] = {
                "name": "Trader", "radius": 500, "ban_enabled": True,
                "ignore": ["111"],
            }
            guild["zones"]["faction"] = {
                "name": "Faction", "radius": 300, "ban_enabled": False,
                "ignore": [],
            }
        dayz_features._mutate(123, save_zone)
        zones = dayz_features.guild_data(123)["zones"]
        self.assertEqual(zones["trader"]["ignore"], ["111"])
        self.assertEqual(zones["faction"]["ignore"], [])
        self.assertTrue(zones["trader"]["ban_enabled"])
        self.assertFalse(zones["faction"]["ban_enabled"])


    def test_radar_zones_store_independent_channels_and_visibility(self):
        def save(guild):
            guild["zones"]["public-hub"] = {"name": "Public Hub", "type": "radar", "channel_id": "101", "visibility": "public", "ignore": []}
            guild["zones"]["faction-base"] = {"name": "Faction Base", "type": "radar", "channel_id": "202", "visibility": "faction", "ignore": ["333"]}
        dayz_features._mutate(456, save)
        zones = dayz_features.guild_data(456)["zones"]
        self.assertEqual(zones["public-hub"]["channel_id"], "101")
        self.assertEqual(zones["faction-base"]["channel_id"], "202")
        self.assertEqual(zones["public-hub"]["visibility"], "public")
        self.assertEqual(zones["faction-base"]["visibility"], "faction")
        self.assertEqual(zones["faction-base"]["ignore"], ["333"])

    def test_pvp_wipe_preserves_pve_and_playtime(self):
        dayz_features._mutate(123, lambda g: g.update({
            "player_stats": {"survivor": {"kills": 4, "deaths": 2, "pve_deaths": 7}},
            "heatmap": [{"x": 1, "z": 2}],
            "playtime": {"guid": {"seconds": 3600}},
        }))
        dayz_features.wipe_pvp_data(123)
        g = dayz_features.guild_data(123)
        self.assertEqual(g["player_stats"]["survivor"]["kills"], 0)
        self.assertEqual(g["player_stats"]["survivor"]["deaths"], 0)
        self.assertEqual(g["player_stats"]["survivor"]["pve_deaths"], 7)
        self.assertEqual(g["playtime"]["guid"]["seconds"], 3600)
        self.assertEqual(g["heatmap"], [])

    def test_slash_command_groups_register(self):
        bot = commands.Bot(command_prefix="!", intents=discord.Intents.none())
        dayz_features.register_dayz_commands(bot)
        groups = {command.name: command for command in bot.tree.get_commands()}
        self.assertTrue({"zone", "faction", "radar", "reset", "event"}.issubset(groups))
        zone_commands = {command.name for command in groups["zone"].commands}
        self.assertIn("ignore", zone_commands)
        faction_commands = {command.name for command in groups["faction"].commands}
        self.assertNotIn("link-player", faction_commands)
        self.assertIn("link-player", groups)
        self.assertIn("unlink-player", groups)
        self.assertIn("stats", faction_commands)
        self.assertIn("share-permissions", faction_commands)
        radar_commands = {command.name for command in groups["radar"].commands}
        self.assertTrue({"create", "update", "assign-leader", "leader-permission", "share-permissions", "ignore-add", "ignore-remove", "ignore-list", "set-channel", "set-visibility", "list", "delete", "status", "allow-role", "permissions"}.issubset(radar_commands))

    def test_playtime_accumulates_on_disconnect(self):
        with patch.object(dayz_features.time, "time", side_effect=[1000, 1600]):
            dayz_features.record_playtime(123, {
                "type": "join", "player_guid": "private-guid",
                "player": "Survivor",
            })
            dayz_features.record_playtime(123, {
                "type": "leave", "player_guid": "private-guid",
                "player": "Survivor",
            })
        record = dayz_features.guild_data(123)["playtime"]["private-guid"]
        self.assertEqual(record["seconds"], 600)
        self.assertIsNone(record["joined_at"])


if __name__ == "__main__":
    unittest.main()
