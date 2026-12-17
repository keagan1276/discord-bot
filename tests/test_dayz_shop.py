import tempfile
import unittest
from pathlib import Path

import dayz_shop


class DayZShopTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.shop_path = Path(self.temp.name) / "shop.json"
        self.queue_path = Path(self.temp.name) / "orders.json"

    def tearDown(self):
        self.temp.cleanup()

    def save(self, items, enabled=True):
        return dayz_shop.save_shop(
            self.shop_path, 123,
            {"enabled": enabled, "title": "Test shop"},
            items,
        )

    def test_dashboard_catalogue_contains_common_categories(self):
        self.assertIn("Clothing & Gear", dayz_shop.CATALOG)
        self.assertIn("Weapons", dayz_shop.CATALOG)
        self.assertTrue(any(code == "M4A1" for _, code in dayz_shop.CATALOG["Weapons"]))

    def test_admin_only_items_are_hidden_from_members(self):
        self.save([
            {"key": "m4", "classname": "M4A1", "name": "M4-A1", "category": "Weapons",
             "price": 500, "stock": -1, "who_can_buy": "admin"},
            {"key": "apple", "classname": "Apple", "name": "Apple", "category": "Food",
             "price": 5, "stock": -1, "who_can_buy": "everyone"},
        ])
        self.assertEqual([item["key"] for item in dayz_shop.list_items(self.shop_path, 123)], ["apple"])
        self.assertEqual(
            {item["key"] for item in dayz_shop.list_items(self.shop_path, 123, user_is_admin=True)},
            {"m4", "apple"},
        )

    def test_admin_only_purchase_is_rechecked_when_order_is_confirmed(self):
        self.save([
            {"key": "m4", "classname": "M4A1", "name": "M4-A1", "category": "Weapons",
             "price": 500, "stock": -1, "who_can_buy": "admin"},
        ])
        item = dayz_shop.get_shop(self.shop_path, 123)["items"][0]
        with self.assertRaises(ValueError):
            dayz_shop.create_order(self.shop_path, self.queue_path, 123, 456, item, 100, 5, 200)
        order = dayz_shop.create_order(
            self.shop_path, self.queue_path, 123, 456, item, 100, 5, 200,
            user_is_admin=True,
        )
        self.assertEqual(order["status"], "queued")

    def test_new_shop_is_closed_until_dashboard_enables_it(self):
        shop = dayz_shop.get_shop(self.shop_path, 123)
        self.assertFalse(shop["settings"]["enabled"])

    def test_order_decrements_limited_stock_and_can_be_delivered(self):
        self.save([
            {"key": "apple", "classname": "Apple", "name": "Apple", "category": "Food",
             "price": 5, "stock": 2, "who_can_buy": "everyone"},
        ])
        item = dayz_shop.list_items(self.shop_path, 123)[0]
        order = dayz_shop.create_order(self.shop_path, self.queue_path, 123, 456, item, 100, 5, 200)
        self.assertEqual(order["status"], "queued")
        self.assertEqual(dayz_shop.get_shop(self.shop_path, 123)["items"][0]["stock"], 1)
        delivered = dayz_shop.update_order(self.queue_path, 123, order["id"], "delivered")
        self.assertEqual(delivered["status"], "delivered")
        with self.assertRaises(ValueError):
            dayz_shop.update_order(self.queue_path, 123, order["id"], "cancelled")

    def test_refund_restock_returns_item_to_available_stock(self):
        self.save([
            {"key": "apple", "classname": "Apple", "name": "Apple", "category": "Food",
             "price": 5, "stock": 1, "who_can_buy": "everyone"},
        ])
        item = dayz_shop.list_items(self.shop_path, 123)[0]
        order = dayz_shop.create_order(self.shop_path, self.queue_path, 123, 456, item, 100, 5, 200)
        self.assertEqual(dayz_shop.list_items(self.shop_path, 123), [])
        dayz_shop.update_order(self.queue_path, 123, order["id"], "cancelled")
        dayz_shop.restock_item(self.shop_path, 123, "apple")
        self.assertEqual(dayz_shop.list_items(self.shop_path, 123)[0]["stock"], 1)


if __name__ == "__main__":
    unittest.main()
