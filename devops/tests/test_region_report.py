"""Verify the public job summary without exposing deployment data."""

import json
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "region_check"))
from report import Report  # noqa: E402


def hook(kind, address):
    return {"type": kind, "hook": {"resource": {"addr": address}, "id_value": "private-group"}}


def diagnostic(address, message):
    return {"type": "diagnostic", "diagnostic": {"address": address, "severity": "error", "detail": message}}


class RegionReportTests(unittest.TestCase):
    def events(self, report, *records):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "events"
            path.write_text("".join(json.dumps(record) + "\n" for record in records) + '{"type":')
            report.read_events(path)

    def test_preflight_keeps_values_private_and_does_not_claim_allocation(self):
        report = Report("uksouth", False)
        report.preflight(
            [
                "App Service P1v2 123/567 used, probe needs 2",
                "private-size listed",
                "Cosmos DB non-zonal access allowed",
            ],
            [],
        )
        text = report.render("Read only", "Not needed")
        self.assertIn("| API App Service plan | Quota available | Not attempted |", text)
        self.assertIn("| Processor VM scale set | SKU listed | Not attempted |", text)
        self.assertIn("| Cosmos DB for MongoDB | Access allowed | Not attempted |", text)
        self.assertNotIn("Workspace", text)
        self.assertNotIn("private", text)
        self.assertNotIn("123", text)
        self.assertNotIn("Created", text)

    def test_mixed_results_are_scoped_to_exact_resources(self):
        report = Report("swedencentral", True)
        airlock = 'azurerm_service_plan.plan["airlock"]'
        self.events(
            report,
            hook("apply_complete", 'azurerm_service_plan.plan["api"]'),
            hook("apply_start", airlock),
            hook("apply_errored", airlock),
            diagnostic(airlock, "03029 private-subscription"),
            diagnostic('azurerm_cosmosdb_account.probe["mongo"]', "High demand /subscriptions/private-id"),
            hook("apply_errored", 'azurerm_cosmosdb_account.probe["mongo"]'),
            hook("apply_complete", 'azurerm_cosmosdb_account.probe["state"]'),
            hook("apply_start", "azurerm_servicebus_namespace.probe"),
            hook("apply_complete", "private-resource"),
            diagnostic("private-name", "private-description\n| injected |"),
        )
        text = report.render("Apply failed", "Verified absent")
        self.assertIn("| API App Service plan | Unknown | Created |", text)
        self.assertIn("| Airlock App Service plan | Unknown | No available instances |", text)
        self.assertIn("| Workspace App Service plan | Unknown | Unknown |", text)
        self.assertIn("| Cosmos DB for MongoDB | Unknown | Capacity unavailable |", text)
        self.assertIn("| Cosmos DB for NoSQL | Unknown | Created |", text)
        self.assertIn("| Premium Service Bus | No check | Unconfirmed |", text)
        self.assertIn("Verified absent", text)
        self.assertNotIn("private", text)
        self.assertNotIn("injected", text)

    def test_blockers_and_diagnostics_only_emit_known_reasons(self):
        report = Report("westeurope", True)
        report.preflight(
            ["Warning: private warning", "Warning: sys.blockwesteurope private details"],
            ["App Service P1v2 123/123 used", "Cosmos DB non-zonal access restricted"],
        )
        text = report.render("Blocked", "Not needed")
        self.assertIn("Quota insufficient", text)
        self.assertIn("Access restricted", text)
        self.assertIn("regional policy may apply", text)
        self.assertNotIn("123", text)
        self.assertNotIn("private", text)
        for detail, reason in (
            ("SkuNotAvailable", "SKU unavailable"),
            ("RequestDisallowedByPolicy", "Blocked by policy"),
            ("quota exceeded", "Quota insufficient"),
            ("private message", "Failed"),
        ):
            with self.subTest(detail=detail):
                probe = Report("uksouth", True)
                self.events(probe, diagnostic("azurerm_linux_virtual_machine_scale_set.processor", detail))
                text = probe.render("Apply failed", "Unconfirmed")
                self.assertIn(f"| Processor VM scale set | Unknown | {reason} |", text)
                self.assertNotIn("private", text)
