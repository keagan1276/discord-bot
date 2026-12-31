import tempfile
import unittest
from pathlib import Path

import dayz_customs


def layout():
    return {"Objects": [
        {"name": "Stone", "pos": [10, 20, 30], "ypr": [0, 0, 0], "scale": 1},
        {"name": "Wall", "pos": [12, 20, 30], "ypr": [90, 0, 0], "scale": 1},
    ]}


class CustomsTests(unittest.TestCase):
    def test_validate_layout_rejects_missing_objects(self):
        with self.assertRaises(ValueError):
            dayz_customs.validate_layout({"Objects": []})

    def test_save_custom_and_active_object_offsets(self):
        with tempfile.TemporaryDirectory() as directory:
            path = str(Path(directory) / "customs.json")
            custom = dayz_customs.save_custom(path, "1", "server", {
                "name": "Smithy", "category": "Builds", "layout": layout(),
                "prices": {"1": 100, "7": 500}, "permanent_price": 900, "mode": "both"
            })
            location = dayz_customs.record_firework(path, "1", "server", "Pirate", "guid",
                {"x": 100, "y": 5, "z": 200}, recorded_at=1000)
            purchase = dayz_customs.purchase(path, "1", "server", "22", "guid",
                location["id"], custom["id"], "7", now=1000)
            self.assertEqual(purchase["expires_at"], 1000 + 7 * 86400)
            objects = dayz_customs.active_objects(path, "1", "server", now=1001)["Objects"]
            self.assertEqual(objects[0]["pos"], [100.0, 5.0, 200.0])
            # The complete layout is rigidly rotated toward the player anchor.
            # Relative spacing is preserved even when the target heading is not +Z.
            dx = objects[1]["pos"][0] - objects[0]["pos"][0]
            dz = objects[1]["pos"][2] - objects[0]["pos"][2]
            self.assertAlmostEqual((dx * dx + dz * dz) ** 0.5, 2.0, places=3)
            self.assertAlmostEqual(objects[1]["ypr"][0] - objects[0]["ypr"][0], 90.0, places=3)
            self.assertFalse(objects[0]["enableCEPersistency"])

    def test_firework_location_is_owner_bound(self):
        with tempfile.TemporaryDirectory() as directory:
            path = str(Path(directory) / "customs.json")
            custom = dayz_customs.save_custom(path, "1", "server", {
                "name": "Smithy", "category": "Builds", "layout": layout(),
                "prices": {"1": 100}, "mode": "rental"
            })
            location = dayz_customs.record_firework(path, "1", "server", "Pirate", "guid",
                {"x": 100, "y": 5, "z": 200}, recorded_at=1000)
            with self.assertRaises(ValueError):
                dayz_customs.purchase(path, "1", "server", "22", "other-guid",
                    location["id"], custom["id"], "1", now=1001)

    def test_expired_rental_is_not_spawned(self):
        with tempfile.TemporaryDirectory() as directory:
            path = str(Path(directory) / "customs.json")
            custom = dayz_customs.save_custom(path, "1", "server", {
                "name": "Smithy", "category": "Builds", "layout": layout(),
                "prices": {"1": 100}, "mode": "rental"
            })
            location = dayz_customs.record_firework(path, "1", "server", "Pirate", "guid",
                {"x": 100, "y": 5, "z": 200}, recorded_at=1000)
            dayz_customs.purchase(path, "1", "server", "22", "guid",
                location["id"], custom["id"], "1", now=1000)
            self.assertEqual(dayz_customs.active_objects(path, "1", "server", now=1000 + 86401)["Objects"], [])


if __name__ == "__main__":
    unittest.main()
