"""Exercise subscription checks using the ARM response shapes seen in CI regions."""

from pathlib import Path
import sys
import unittest
from urllib.parse import parse_qs

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "region_check"))
from preflight import check_region  # noqa: E402


def usage(name, used, limit):
    return {"name": {"value": name}, "currentValue": used, "limit": limit}


class PreflightTests(unittest.TestCase):
    def setUp(self):
        self.web = [usage("P1v2", 0, 3), usage("*", 0, 0)]
        self.cosmos = {"status": "Online", "isSubscriptionRegionAccessAllowedForRegular": True}
        self.sku = {
            "resourceType": "virtualMachines",
            "name": "Standard_B2as_v2",
            "family": "standardBasv2Family",
            "capabilities": [{"name": "vCPUs", "value": "2"}],
            "restrictions": [],
        }
        self.compute = [usage("cores", 8, 10), usage("standardBasv2Family", 0, 2)]

    def get(self, route):
        path, query = route.split("?")
        if path == "providers/Microsoft.Compute/skus":
            self.assertEqual(parse_qs(query)["$filter"], ["location eq 'francecentral'"])
            return {"value": [self.sku]}
        responses = {
            "providers/Microsoft.Web/locations/francecentral/usages": self.web,
            "providers/Microsoft.DocumentDB/locations": [{"name": "France Central", "properties": self.cosmos}],
            "providers/Microsoft.Compute/locations/francecentral/usages": self.compute,
        }
        return {"value": responses[path]}

    def check(self, plans=3):
        return check_region(self.get, "francecentral", "Standard_B2as_v2", plans)

    def test_zonal_restrictions_and_regional_app_total_are_advisory(self):
        self.sku["restrictions"] = [
            {"type": "Zone", "restrictionInfo": {"locations": ["FranceCentral"], "zones": ["3"]}},
            {"type": "Location", "values": ["SwedenCentral"]},
        ]
        observations, blockers = self.check()
        self.assertEqual(blockers, [])
        self.assertIn("zones 3", str(observations))
        self.assertIn("0/0 used (advisory)", str(observations))

    def test_only_two_spare_workers_suffice_for_core_alone(self):
        self.web[0]["currentValue"] = 1
        self.assertEqual(self.check(plans=2)[1], [])
        self.assertIn("P1v2", str(self.check(plans=3)[1]))

    def test_online_cosmos_can_still_deny_access_and_compute_can_exhaust_both_quotas(self):
        self.cosmos["isSubscriptionRegionAccessAllowedForRegular"] = False
        self.sku["restrictions"] = [{"type": "Location", "values": ["FranceCentral"]}]
        self.compute = [usage("cores", 9, 10), usage("standardBASv2Family", 1, 2)]
        _, blockers = self.check()
        for expected in ("Cosmos DB", "restricted in francecentral", "Regional vCPUs", "standardBasv2Family"):
            self.assertIn(expected, str(blockers))

    def test_unlisted_vm_or_unsupported_encryption_blocks_deployment(self):
        self.sku["capabilities"].append({"name": "EncryptionAtHostSupported", "value": "False"})
        self.assertIn("encryption at host", str(self.check()[1]))
        self.sku["name"] = "Standard_B2s_v2"
        self.assertIn("not listed", str(self.check()[1]))

    def test_missing_fields_are_unknown_and_transport_errors_propagate(self):
        self.web.clear()
        self.cosmos.clear()
        self.sku["capabilities"].clear()
        observations, _ = self.check()
        for expected in ("P1v2 quota unknown", "access unknown", "vCPU count unknown"):
            self.assertIn(expected, str(observations))

        def denied(_):
            raise RuntimeError("Access denied")

        with self.assertRaisesRegex(RuntimeError, "Access denied"):
            check_region(denied, "francecentral", "Standard_B2as_v2", 3)
