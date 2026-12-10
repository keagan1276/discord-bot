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

    def test_infected_death(self):
        line = (
            'Player "Victim" (id=V123, pos=<100, 200, 3>) '
            'killed by Infected'
        )
        events, _ = parse_admin_log(line)
        self.assertEqual([event["type"] for event in events], ["death"])
        self.assertEqual(events[0]["reason"], "killed by Infected")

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

    def test_unrelated_lines_are_ignored(self):
        events, positions = parse_admin_log("Server started\nWeather changed")
        self.assertEqual(events, [])
        self.assertEqual(positions, {})


if __name__ == "__main__":
    unittest.main()
