import json
import unittest
from pathlib import Path

import dayz_shop


class DayZShopCatalogTests(unittest.TestCase):
    def test_catalogue_has_all_requested_sections(self):
        expected = {
            "Weapons", "Gun Attachments", "Storage", "Magazines",
            "Ammunition", "Clothing", "Building Supplies", "Medical",
            "Explosives", "Miscellaneous", "Vehicle Parts", "Other CE Entries",
        }
        self.assertTrue(expected.issubset(set(dayz_shop.CATALOG)))

    def test_catalogue_contains_union_of_all_four_vanilla_maps(self):
        payload = json.loads(Path("dayz_shop_catalog.json").read_text(encoding="utf-8"))
        self.assertEqual(len(dayz_shop.CATALOG_META), 2466)
        self.assertEqual(payload["map_totals"], {
            "Chernarus": 2389, "Livonia": 2398, "Sakhal": 2410, "Nasdara": 2427
        })
        self.assertEqual(set(payload["source_files"]), {"Chernarus", "Livonia", "Sakhal", "Nasdara"})
        classnames = [classname for items in dayz_shop.CATALOG.values() for _, classname in items]
        self.assertEqual(len(classnames), len(set(classnames)))
        self.assertTrue(set(classnames).issubset(dayz_shop.PURCHASABLE_CLASSNAMES))

    def test_every_catalogue_entry_records_its_map_availability(self):
        expected_maps = {"Chernarus", "Livonia", "Sakhal", "Nasdara"}
        for meta in dayz_shop.CATALOG_META.values():
            self.assertTrue(meta["maps"])
            self.assertTrue(set(meta["maps"]).issubset(expected_maps))

    def test_new_map_specific_items_are_available(self):
        for classname in (
            "MK4Optic_black", "MorseCodeLeaflet_Blood", "Land_House_1M1",
            "Land_ContainerLocked_Blue_DE", "Ammo_40mm_Chemgas", "FoxPelt",
        ):
            self.assertIn(classname, dayz_shop.CATALOG_META)
        self.assertIn("Nasdara", dayz_shop.CATALOG_META["Land_House_1M1"]["maps"])
        self.assertIn("Sakhal", dayz_shop.CATALOG_META["MK4Optic_black"]["maps"])
        self.assertIn("MK4Optic_black", dayz_shop.PURCHASABLE_CLASSNAMES)
        self.assertIn("MorseCodeLeaflet_Blood", dayz_shop.PURCHASABLE_CLASSNAMES)
        self.assertIn("FoxPelt", dayz_shop.PURCHASABLE_CLASSNAMES)
        self.assertNotIn("Land_House_1M1", dayz_shop.PURCHASABLE_CLASSNAMES)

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
        self.assertNotIn("Land_House_1M1", dayz_shop.PURCHASABLE_CLASSNAMES)


if __name__ == "__main__":
    unittest.main()
