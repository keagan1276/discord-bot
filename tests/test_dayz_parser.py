import unittest

from dayz_parser import parse_admin_log


class DayZParserTests(unittest.TestCase):
    def test_kill_with_player_keyword_after_killed_by(self):
        line = (
            'Player "Victim" (id=V123, pos=<100.0, 200.0, 3.0>) '
            'killed by Player "Shooter" (id=K456, pos=<110.0, 210.0, 4.0>) '
            'with M4-A1 from 25.5 meters'
        )
        events, _ = parse_admin_log(line)
        self.assertEqual(len(events), 1)
        event = events[0]
        self.assertEqual(event["type"], "kill")
        self.assertEqual(event["killer"], "Shooter")
        self.assertEqual(event["victim"], "Victim")
        self.assertEqual(event["weapon"], "M4-A1")
        self.assertEqual(event["distance"], 25.5)

    def test_kill_without_player_keyword(self):
        line = (
            'Player "Victim" (id=V123, pos=<100, 200, 3>) '
            'killed by "Shooter" (id=K456, pos=<110, 210, 4>)'
        )
        events, _ = parse_admin_log(line)
        self.assertEqual([event["type"] for event in events], ["kill"])
        self.assertEqual(events[0]["weapon"], "Unknown")

    def test_infected_death_is_pve_not_pvp(self):
        line = 'Player "Victim" (DEAD) (id=V123 pos=<100, 200, 3>) killed by Infected'
        events, _ = parse_admin_log(line)
        self.assertEqual([event["type"] for event in events], ["pve_death"])

    def test_connection_and_position_snapshot(self):
        raw = (
            'Player "Survivor" (id=P789, pos=<12.5, 34.5, 2>) is connected\n'
            'Player "Survivor" (id=P789, pos=<12.5, 34.5, 2>)'
        )
        events, positions = parse_admin_log(raw)
        self.assertEqual([event["type"] for event in events], ["join"])
        self.assertEqual(events[0]["player_guid"], "P789")
        self.assertEqual(positions["P789"]["x"], 12.5)
        self.assertEqual(positions["P789"]["z"], 34.5)

    def test_disconnect(self):
        line = 'Player "Survivor" (id=P789) has been disconnected'
        events, _ = parse_admin_log(line)
        self.assertEqual([event["type"] for event in events], ["leave"])

    def test_firework_placement_is_identified_with_guid_and_coordinates(self):
        line = 'Player "Survivor" (id=P789 pos=<123.5, 456.5, 7.0>) placed FireworksLauncher'
        events, _ = parse_admin_log(line)
        placement = next(event for event in events if event["type"] == "placement")
        self.assertTrue(placement["is_firework"])
        self.assertEqual(placement["player_guid"], "P789")
        self.assertEqual(placement["position"], {"x": 123.5, "z": 456.5, "y": 7.0})

    def test_non_firework_placement_is_not_flagged(self):
        line = 'Player "Survivor" (id=P789 pos=<123, 456, 7>) placed WoodenCrate'
        events, _ = parse_admin_log(line)
        placement = next(event for event in events if event["type"] == "placement")
        self.assertFalse(placement["is_firework"])

    def test_player_hit_is_parsed_with_coordinates_and_damage(self):
        line = ('Player "Victim" (id=V123 pos=<100, 200, 3>)[HP: 74] hit by Player "Shooter" (id=K456 pos=<110, 210, 4>) into Head(0) for 26 damage (Bullet_45ACP) with FX-45 from 12.5 meters')
        events, _ = parse_admin_log(line)
        hit = next(event for event in events if event["type"] == "hit")
        self.assertEqual(hit["attacker"], "Shooter")
        quoted = 'Player "Victim" (id=V123 pos=<100, 200, 3>)[HP: 74] hit by "Shooter"(id=K456 pos=<110, 210, 4>) into Head(0) for 26 damage (Bullet_45ACP)'
        quoted_events, _ = parse_admin_log(quoted)
        quoted_hit = next(event for event in quoted_events if event["type"] == "hit")
        self.assertEqual(quoted_hit["attacker"], "Shooter")
        self.assertEqual(hit["hitzone"], "Head(0)")
        self.assertEqual(hit["damage"], 26.0)
        self.assertEqual(hit["position"], {"x": 100.0, "z": 200.0, "y": 3.0})
        self.assertEqual(hit["attacker_pos"], {"x": 110.0, "z": 210.0, "y": 4.0})

    def test_connect_line_with_id_after_status(self):
        events, _ = parse_admin_log('Player "Survivor" is connected (id=P789)')
        self.assertEqual([event["type"] for event in events], ["join"])
        self.assertEqual(events[0]["player_guid"], "P789")

    def test_unrelated_lines_are_ignored(self):
        events, positions = parse_admin_log("Server started\nWeather changed")
        self.assertEqual(events, [])
        self.assertEqual(positions, {})


    def test_hit_without_weapon_does_not_erase_kill_weapon(self):
        hit = ('Player "Victim" (id=V123 pos=<100, 200, 3>)[HP: 74] hit by Player "Shooter" (id=K456 pos=<110, 210, 4>) into Head(0) for 26 damage (Bullet_45ACP)')
        kill = ('Player "Victim" (id=V123, pos=<100, 200, 3>) killed by Player "Shooter" (id=K456, pos=<110, 210, 4>) with M4-A1 from 25.5 meters')
        events, _ = parse_admin_log(hit + "\n" + kill)
        kill_event = next(event for event in events if event["type"] == "kill")
        self.assertEqual(kill_event["weapon"], "M4-A1")

    def test_hit_weapon_is_used_when_kill_line_omits_weapon(self):
        hit = ('Player "Victim" (id=V123 pos=<100, 200, 3>)[HP: 74] hit by Player "Shooter" (id=K456 pos=<110, 210, 4>) into Head(0) for 26 damage (Bullet_45ACP) with FX-45 from 12.5 meters')
        kill = ('Player "Victim" (id=V123, pos=<100, 200, 3>) killed by Player "Shooter" (id=K456, pos=<110, 210, 4>)')
        events, _ = parse_admin_log(hit + "\n" + kill)
        kill_event = next(event for event in events if event["type"] == "kill")
        self.assertEqual(kill_event["weapon"], "FX-45")

if __name__ == "__main__":
    unittest.main()
