import json
import tempfile
import unittest
from unittest.mock import patch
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
        self.assertIn("Clothing", dayz_shop.CATALOG)
        self.assertIn("Gun Attachments", dayz_shop.CATALOG)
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

    def test_fixed_content_pack_is_saved_and_ordered_as_one_listing(self):
        self.save([
            {
                "key": "pack:plate-carrier-set", "type": "pack", "classname": "PACK",
                "name": "Plate Carrier Set", "category": "Kits & Packs",
                "components": [
                    {"name": "Plate Carrier", "classname": "PlateCarrierVest", "quantity": 1},
                    {"name": "Plate Carrier Pouches", "classname": "PlateCarrierPouches", "quantity": 1},
                    {"name": "Plate Carrier Holster", "classname": "PlateCarrierHolster", "quantity": 1},
                ],
                "price": 1200, "stock": 3, "who_can_buy": "everyone",
            },
        ])
        pack = dayz_shop.list_items(self.shop_path, 123)[0]
        self.assertEqual(pack["type"], "pack")
        self.assertEqual(len(pack["components"]), 3)
        order = dayz_shop.create_order(
            self.shop_path, self.queue_path, 123, 456, pack, 100, 5, 200,
        )
        self.assertEqual(order["item_name"], "Plate Carrier Set")
        self.assertEqual(order["price"], 1200)
        self.assertEqual(
            [(c["classname"], c["quantity"]) for c in order["components"]],
            [("PlateCarrierVest", 1), ("PlateCarrierPouches", 1), ("PlateCarrierHolster", 1)],
        )
        self.assertEqual(dayz_shop.get_shop(self.shop_path, 123)["items"][0]["stock"], 2)

    def test_pack_requires_valid_fixed_components(self):
        with self.assertRaises(ValueError):
            self.save([{
                "key": "pack:empty", "type": "pack", "classname": "PACK",
                "name": "Empty pack", "components": [], "price": 100, "stock": -1,
            }])

    def test_shop_uses_one_permanent_spawner_and_registers_it_once(self):
        self.save([
            {"key": "plate", "classname": "PlateCarrierVest", "name": "Plate Carrier",
             "category": "Gear", "price": 1000, "stock": 2},
        ])
        item = dayz_shop.list_items(self.shop_path, 123)[0]
        first = dayz_shop.create_order(self.shop_path, self.queue_path, 123, 456, item, 100, 5, 200)
        second = dayz_shop.create_order(self.shop_path, self.queue_path, 123, 789, item, 110, 5, 210)
        gameplay = {"WorldsData": {"objectSpawnersArr": ["custom/admin.json"]}}
        writes = []
        config_entry = {"name": "cfggameplay.json", "path": "/games/test/ftproot/mission/cfggameplay.json", "type": "file"}
        remote_store = {config_entry["path"]: json.dumps(gameplay)}
        def fake_download(_cfg, remote):
            return remote_store[remote]
        def fake_write(_cfg, remote, content):
            writes.append((remote, content))
            remote_store[remote] = content
        with patch.object(dayz_shop.dayz_rotator, "list_json_files", return_value=[
                 {"path": "/games/test/ftproot/dayzxb_missions/dayzOffline.enoch/custom/known.json"}
             ]), \
             patch.object(dayz_shop.dayz_sources, "_api_download_file", side_effect=fake_download), \
             patch.object(dayz_shop.dayz_sources, "_api_list_files", side_effect=[[config_entry], []]), \
             patch.object(dayz_shop.dayz_sources, "_api_file_bookmarks", return_value=[]), \
             patch.object(dayz_shop.dayz_sources, "_api_write_file", side_effect=fake_write):
            result1 = dayz_shop.prepare_delivery(
                {"json_rotator": {"config_file": "mission/cfggameplay.json", "custom_directory": "mission/custom"}},
                self.queue_path, 123, first,
            )
        self.assertEqual(result1["spawner_path"], "custom/dpp_shop_spawner.json")
        self.assertEqual(len(writes), 2)
        self.assertTrue(writes[0][0].endswith("/custom/dpp_shop_spawner.json"))
        self.assertTrue(writes[1][0].endswith("/mission/cfggameplay.json"))
        self.assertEqual(json.loads(writes[0][1])["Objects"][0]["name"], "PlateCarrierVest")
        registered = json.loads(writes[1][1])["WorldsData"]["objectSpawnersArr"]
        self.assertEqual(registered, ["custom/admin.json", "custom/dpp_shop_spawner.json"])

        # A second order appends to the same JSON and does not rewrite gameplay.
        existing_objects = [{"name": "PlateCarrierVest", "pos": [100.0, 5.0, 200.0]}]
        writes.clear()
        remote_store = {
            config_entry["path"]: json.dumps({"WorldsData": {"objectSpawnersArr": ["custom/admin.json", "custom/dpp_shop_spawner.json"]}}),
            "/games/test/ftproot/dayzxb_missions/dayzOffline.enoch/custom/dpp_shop_spawner.json": json.dumps({"Objects": existing_objects}),
        }
        with patch.object(dayz_shop.dayz_rotator, "list_json_files", return_value=[
                 {"path": "/games/test/ftproot/dayzxb_missions/dayzOffline.enoch/custom/known.json"}
             ]), \
             patch.object(dayz_shop.dayz_sources, "_api_download_file", side_effect=fake_download), \
             patch.object(dayz_shop.dayz_sources, "_api_list_files", side_effect=[[config_entry], [
                 {"name": "dpp_shop_spawner.json", "path": "/games/test/ftproot/dayzxb_missions/dayzOffline.enoch/custom/dpp_shop_spawner.json", "type": "file"}
             ]]), \
             patch.object(dayz_shop.dayz_sources, "_api_file_bookmarks", return_value=[]), \
             patch.object(dayz_shop.dayz_sources, "_api_write_file", side_effect=fake_write):
            result2 = dayz_shop.prepare_delivery(
                {"json_rotator": {"config_file": "mission/cfggameplay.json", "custom_directory": "mission/custom"}},
                self.queue_path, 123, second,
            )
        self.assertEqual(result2["spawner_path"], result1["spawner_path"])
        self.assertEqual(len(writes), 1)
        self.assertTrue(writes[0][0].endswith("/custom/dpp_shop_spawner.json"))
        updated_objects = json.loads(writes[0][1])["Objects"]
        self.assertEqual(len(updated_objects), 2)
        self.assertEqual(updated_objects[1]["pos"], [110.0, 5.0, 210.0])
        queued = dayz_shop.list_orders(self.queue_path, 123, "queued")
        self.assertEqual({order["spawner_path"] for order in queued}, {"custom/dpp_shop_spawner.json"})

    def test_restart_clears_permanent_spawner_but_keeps_gameplay_reference(self):
        self.save([
            {"key": "apple", "classname": "Apple", "name": "Apple",
             "category": "Food", "price": 5, "stock": -1},
        ])
        item = dayz_shop.list_items(self.shop_path, 123)[0]
        order = dayz_shop.create_order(self.shop_path, self.queue_path, 123, 456, item, 100, 5, 200)
        with dayz_shop._LOCK:
            data = dayz_shop._read(self.queue_path)
            data["guilds"]["123"]["orders"][0]["spawner_path"] = "custom/dpp_shop_spawner.json"
            dayz_shop._write(self.queue_path, data)
        writes = []
        with patch.object(dayz_shop.dayz_rotator, "list_json_files", return_value=[
                 {"path": "/games/test/ftproot/dayzxb_missions/dayzOffline.enoch/custom/known.json"}
             ]), \
             patch.object(dayz_shop.dayz_sources, "_api_list_files", return_value=[
                 {"name": "cfggameplay.json", "path": "/games/test/ftproot/mission/cfggameplay.json", "type": "file"}
             ]), \
             patch.object(dayz_shop.dayz_sources, "_api_file_bookmarks", return_value=[]), \
             patch.object(dayz_shop.dayz_sources, "_api_write_file", side_effect=lambda _cfg, remote, content: writes.append((remote, content))):
            result = dayz_shop.finalize_deliveries(
                {"json_rotator": {"config_file": "mission/cfggameplay.json"}},
                self.queue_path, 123,
            )
        self.assertEqual([entry["id"] for entry in result["delivered"]], [order["id"]])
        self.assertEqual(result["removed_paths"], [])
        self.assertEqual(len(writes), 1)
        self.assertTrue(writes[0][0].endswith("/custom/dpp_shop_spawner.json"))
        self.assertEqual(json.loads(writes[0][1]), {"Objects": []})
        self.assertEqual(dayz_shop.list_orders(self.queue_path, 123)[0]["status"], "delivered")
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


    def test_shop_and_order_queues_are_isolated_between_dayz_profiles(self):
        dayz_shop.save_shop(self.shop_path, 123, {"enabled": True}, [
            {"key": "apple", "classname": "Apple", "name": "Apple", "category": "Food",
             "price": 5, "stock": 2, "who_can_buy": "everyone"},
        ], server_id="chernarus-profile")
        dayz_shop.save_shop(self.shop_path, 123, {"enabled": True}, [
            {"key": "bandage", "classname": "BandageDressing", "name": "Bandage",
             "category": "Medical", "price": 10, "stock": 4, "who_can_buy": "everyone"},
        ], server_id="livonia-profile")
        chernarus_item = dayz_shop.list_items(
            self.shop_path, 123, server_id="chernarus-profile"
        )[0]
        order = dayz_shop.create_order(
            self.shop_path, self.queue_path, 123, 456, chernarus_item,
            100, 5, 200, server_id="chernarus-profile"
        )
        self.assertEqual(
            [item["key"] for item in dayz_shop.list_items(
                self.shop_path, 123, server_id="livonia-profile"
            )],
            ["bandage"],
        )
        self.assertEqual(
            dayz_shop.list_orders(
                self.queue_path, 123, server_id="livonia-profile"
            ),
            [],
        )
        self.assertEqual(
            dayz_shop.list_orders(
                self.queue_path, 123, server_id="chernarus-profile"
            )[0]["id"],
            order["id"],
        )
        self.assertEqual(
            dayz_shop.get_shop(
                self.shop_path, 123, "livonia-profile"
            )["items"][0]["stock"],
            4,
        )


if __name__ == "__main__":
    unittest.main()
