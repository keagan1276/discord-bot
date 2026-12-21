import unittest
import xml.etree.ElementTree as ET

import dayz_rentals


EVENTS = """<?xml version="1.0"?>
<events>
  <event name="VehicleOffroad02CUSTOM">
    <nominal>1</nominal><min>1</min><max>1</max><lifetime>38800</lifetime>
    <restock>0</restock><saferadius>5</saferadius><distanceradius>5</distanceradius>
    <cleanupradius>200</cleanupradius>
    <flags deletable="0" init_random="0" remove_damaged="0" />
    <position>Fixed</position><limit>Mixed</limit><active>1</active>
    <children><child lootmax="0" lootmin="0" max="1" min="1" type="Offroad_02" /></children>
  </event>
</events>
"""

SPAWNS = """<?xml version="1.0"?>
<eventposdef>
  <event name="VehicleOffroad02CUSTOM">
    <pos x="100" z="200" a="0" />
  </event>
</eventposdef>
"""


class RentalExpiryTests(unittest.TestCase):
    def setUp(self):
        self.purchase = {
            "order_id": "ABC123DEF0",
            "server_id": "server-1",
            "guild_id": "guild-1",
            "buyer_name": "Test player",
            "x": 500.0,
            "z": 600.0,
            "angle": 90,
        }
        self.template = {
            "classname": "Offroad_02",
            "event_xml": {"event_name": "VehicleOffroad02CUSTOM"},
        }
        self.registry = {"purchases": [], "baselines": {}}

    def test_purchase_uses_isolated_deletable_event(self):
        events, spawns, registry = dayz_rentals.add_purchase(
            EVENTS, SPAWNS, self.template, self.purchase, self.registry
        )
        root = ET.fromstring(events)
        base = next(node for node in root.findall("event")
                    if node.get("name") == "VehicleOffroad02CUSTOM")
        rental = next(node for node in root.findall("event")
                      if node.get("name") == "Rental_ABC123DEF0")
        self.assertEqual(base.find("flags").get("deletable"), "0")
        self.assertEqual(rental.find("flags").get("deletable"), "1")
        self.assertEqual(rental.findtext("lifetime"), "31536000")
        self.assertEqual(rental.findtext("nominal"), "1")
        self.assertIn("Order: ABC123DEF0", spawns)
        self.assertIn('name="Rental_ABC123DEF0"', spawns)
        self.assertTrue(registry["purchases"][0]["isolated_event"])

    def test_expiry_arms_central_economy_cleanup(self):
        events, spawns, registry = dayz_rentals.add_purchase(
            EVENTS, SPAWNS, self.template, self.purchase, self.registry
        )
        purchase = registry["purchases"][0]
        events_after, spawns_after, registry = dayz_rentals.expire_purchase(
            events, spawns, purchase, registry
        )
        root = ET.fromstring(events_after)
        rental = next(node for node in root.findall("event")
                      if node.get("name") == "Rental_ABC123DEF0")
        child = rental.find("children").find("child")
        self.assertEqual(rental.findtext("active"), "0")
        self.assertEqual(rental.findtext("lifetime"), "1")
        self.assertEqual(rental.findtext("nominal"), "0")
        self.assertEqual(child.get("min"), "0")
        self.assertEqual(child.get("max"), "0")
        self.assertEqual(rental.find("flags").get("deletable"), "1")
        self.assertIn("Order: ABC123DEF0", spawns_after)
        self.assertTrue(purchase["cleanup_pending"])
        self.assertFalse(purchase["active"])


if __name__ == "__main__":
    unittest.main()
