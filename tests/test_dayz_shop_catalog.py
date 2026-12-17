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

    def test_catalogue_contains_every_vanilla_livonia_ce_type(self):
        total = sum(len(items) for items in dayz_shop.CATALOG.values())
        self.assertEqual(total, 2398)
        self.assertEqual(len(dayz_shop.CATALOG_META), 2398)
        classnames = [classname for items in dayz_shop.CATALOG.values() for _, classname in items]
        self.assertEqual(len(classnames), len(set(classnames)))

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

    def test_crafted_and_event_entries_are_preserved(self):
        self.assertIn("AK101_Black", dayz_shop.CATALOG_META)
        self.assertTrue(dayz_shop.CATALOG_META["AK101_Black"]["crafted"])
        self.assertIn("M67Grenade", dayz_shop.CATALOG_META)
        self.assertIn("CivilianSedan", dayz_shop.CATALOG_META)
        self.assertFalse(dayz_shop.CATALOG_META["CivilianSedan"]["purchasable"])

    def test_non_item_ce_entities_are_not_purchasable(self):
        self.assertNotIn("Animal_BosTaurusF_Brown", dayz_shop.PURCHASABLE_CLASSNAMES)
        self.assertNotIn("Land_Container_1Aoh_DE", dayz_shop.PURCHASABLE_CLASSNAMES)


if __name__ == "__main__":
    unittest.main()
