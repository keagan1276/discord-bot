import json
import unittest
from pathlib import Path

import dayz_shop


class DayZShopCatalogTests(unittest.TestCase):
    def test_catalogue_has_all_requested_sections(self):
        expected = {
            "Weapons", "Gun Attachments", "Storage", "Magazines",
            "Ammunition", "Clothing", "Building Supplies", "Medical",
            "Explosives", "Miscellaneous",
        }
        self.assertTrue(expected.issubset(set(dayz_shop.CATALOG)))

    def test_catalogue_contains_large_vanilla_livonia_item_set(self):
        total = sum(len(items) for items in dayz_shop.CATALOG.values())
        self.assertGreater(total, 1600)

    def test_exact_colour_variants_are_available(self):
        clothing = {classname for _, classname in dayz_shop.CATALOG["Clothing"]}
        self.assertIn("PlateCarrierVest_Black", clothing)
        self.assertIn("PlateCarrierVest_Green", clothing)

    def test_magazines_ammunition_and_attachments_are_separate(self):
        magazines = {classname for _, classname in dayz_shop.CATALOG["Magazines"]}
        ammunition = {classname for _, classname in dayz_shop.CATALOG["Ammunition"]}
        attachments = {classname for _, classname in dayz_shop.CATALOG["Gun Attachments"]}
        self.assertIn("Mag_AK74_30Rnd", magazines)
        self.assertIn("Ammo_556x45", ammunition)
        self.assertIn("ACOGOptic", attachments)


if __name__ == "__main__":
    unittest.main()
