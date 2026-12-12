import tempfile
import unittest
from pathlib import Path

import dayz_shop


class DayZShopTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.shop = str(Path(self.temp.name) / "shop.json")
        self.queue = str(Path(self.temp.name) / "queue.json")

    def tearDown(self):
        self.temp.cleanup()

    def test_admin_can_add_and_reprice_catalogue_item(self):
        first = dayz_shop.add_item(self.shop, 123, "Food & Drink", "Apple", 50)
        second = dayz_shop.add_item(self.shop, 123, "Food & Drink", "Apple", 75)
        self.assertEqual(first["price"], 50)
        self.assertEqual(second["price"], 75)
        self.assertEqual(len(dayz_shop.list_items(self.shop, 123)), 1)

    def test_unknown_classname_rejected(self):
        with self.assertRaises(ValueError):
            dayz_shop.add_item(self.shop, 123, "Weapons", "FakeGun", 100)

    def test_order_saved_with_coordinates_and_spawner_format(self):
        item = dayz_shop.add_item(self.shop, 123, "Food & Drink", "Apple", 25)
        order = dayz_shop.create_order(self.queue, 123, 456, item, 7500, 120, 8500)
        self.assertEqual(order["status"], "queued")
        payload = dayz_shop.build_spawner_payload(dayz_shop.list_orders(self.queue, 123, "queued"))
        self.assertEqual(payload["Objects"][0]["name"], "Apple")
        self.assertEqual(payload["Objects"][0]["pos"], [7500.0, 120.0, 8500.0])
        self.assertTrue(payload["Objects"][0]["enableCEPersistency"])

    def test_invalid_coordinates_rejected(self):
        item = dayz_shop.add_item(self.shop, 123, "Food & Drink", "Apple", 25)
        with self.assertRaises(ValueError):
            dayz_shop.create_order(self.queue, 123, 456, item, -1, 120, 8500)

    def test_cancelled_order_not_in_spawner_payload(self):
        item = dayz_shop.add_item(self.shop, 123, "Food & Drink", "Apple", 25)
        order = dayz_shop.create_order(self.queue, 123, 456, item, 7500, 120, 8500)
        dayz_shop.cancel_order(self.queue, 123, order["id"])
        self.assertEqual(dayz_shop.build_spawner_payload(dayz_shop.list_orders(self.queue, 123)), {"Objects": []})


if __name__ == "__main__":
    unittest.main()
