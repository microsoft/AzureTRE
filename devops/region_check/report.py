"""Produce a public summary using fixed labels instead of raw ARM and Terraform messages."""

import json
from pathlib import Path


EVENTS = {"apply_start": "Unconfirmed", "apply_complete": "Created", "apply_errored": "Failed"}
FAILURE_NOTES = {
    "Azure session failed": "Check the CICD identity and subscription.",
    "Preflight failed": "Could not read Azure data. Check permissions and service availability.",
    "Deployment setup failed": "Check Terraform initialisation, SSH key generation and resource group access.",
}
POLICY_ADVISORY = "A regional policy may apply. Check exclusions and exemptions."
WORKSPACE = 'azurerm_service_plan.plan["workspace"]'
RESOURCES = {
    'azurerm_service_plan.plan["api"]': ("API App Service plan", "web"),
    'azurerm_service_plan.plan["airlock"]': ("Airlock App Service plan", "web"),
    WORKSPACE: ("Workspace App Service plan", "web"),
    'azurerm_cosmosdb_account.probe["state"]': ("Cosmos DB for NoSQL", "cosmos"),
    'azurerm_cosmosdb_account.probe["mongo"]': ("Cosmos DB for MongoDB", "cosmos"),
    "azurerm_servicebus_namespace.probe": ("Premium Service Bus", None),
    "azurerm_linux_virtual_machine_scale_set.processor": ("Processor VM scale set", "compute"),
    "azurerm_virtual_network.probe": ("Virtual network and subnet", None),
    "azurerm_network_security_group.isolated": ("Network security group", None),
    "azurerm_resource_group.probe": ("Resource group", None),
}


def _reason(diagnostic):
    message = f"{diagnostic.get('summary')} {diagnostic.get('detail')}".lower()
    for reason, phrases in (
        ("No available instances", ("03029", "no available instances")),
        ("Capacity unavailable", ("high demand", "allocationfailed", "insufficient capacity")),
        ("Blocked by policy", ("requestdisallowedbypolicy", "disallowed by policy")),
        ("SKU unavailable", ("skunotavailable", "notavailableforsubscription", "sku is not available")),
        ("Quota insufficient", ("quota", "exceeding approved")),
    ):
        if any(phrase in message for phrase in phrases):
            return reason
    return "Failed"


class Report:
    def __init__(self, region, include_workspace):
        self.region = region
        self.include_workspace = include_workspace
        self.checks = {None: "No check"}
        self.results = {}
        self.missing = "Not attempted"
        self.notes = set()

    def preflight(self, observations, blockers):
        for line in observations:
            if line.startswith("App Service P1v2"):
                self.checks["web"] = "Quota available"
            elif line == "Cosmos DB non-zonal access allowed":
                self.checks["cosmos"] = "Access allowed"
            elif line.endswith(" listed"):
                self.checks["compute"] = "SKU listed"
            elif "restricted in zones" in line:
                self.notes.add("The VM size has zone restrictions.")
            elif line.startswith("Warning: sys.blockwesteurope"):
                self.notes.add(POLICY_ADVISORY)
            elif line.startswith("Warning:"):
                self.notes.add("Some preflight information is unavailable or needs review.")

        for line in blockers:
            if line.startswith("App Service P1v2"):
                self.checks["web"] = "Quota insufficient"
            elif line.startswith("Cosmos DB"):
                self.checks["cosmos"] = "Access restricted"
            elif "vCPUs" in line:
                self.checks["compute"] = "Quota insufficient"
            elif any(text in line for text in ("not listed", "restricted in", "encryption at host")):
                self.checks["compute"] = "SKU unavailable"
            else:
                self.notes.add("A preflight check blocked deployment.")

    def read_events(self, path):
        """Accept Terraform's newline-delimited JSON, including an interrupted final record."""
        try:
            stream = Path(path).open(encoding="utf-8", errors="replace")
        except OSError:
            self.missing = "Unknown"
            self.notes.add("The Terraform event log is unavailable.")
            return
        with stream as events:
            for line in events:
                try:
                    event = json.loads(line)
                except json.JSONDecodeError:
                    self.missing = "Unknown"
                    continue
                if not isinstance(event, dict):
                    continue
                kind = event.get("type")
                if kind == "diagnostic":
                    diagnostic = event.get("diagnostic") or {}
                    if diagnostic.get("severity") != "error":
                        continue
                    address = diagnostic.get("address")
                    reason = _reason(diagnostic)
                    if address in RESOURCES:
                        self.results[address] = reason
                    elif reason != "Failed":
                        self.notes.add(reason)
                elif kind in EVENTS:
                    address = event.get("hook", {}).get("resource", {}).get("addr")
                    # A diagnostic can arrive before the generic failure event.
                    if address in RESOURCES and self.results.get(address) in (None, "Unconfirmed"):
                        self.results[address] = EVENTS[kind]

    def rows(self):
        for address, (name, category) in RESOURCES.items():
            if address == WORKSPACE and not self.include_workspace:
                continue
            yield name, self.checks.get(category, "Unknown"), self.results.get(address, self.missing)

    def render(self, outcome, cleanup, *, rows=None, notes=None):
        """Use a validated region code and fixed outcome labels supplied by the runner."""
        if rows is None:
            rows = self.rows()
        if notes is None:
            notes = self.notes
        lines = [
            f"### `{self.region}`",
            "",
            f"**{outcome}** · Cleanup **{cleanup}**",
            "",
            "| Resource | Preflight | Terraform creation |",
            "| --- | --- | --- |",
        ]
        for name, check, creation in rows:
            lines.append(f"| {name} | {check} | {creation} |")
        if notes:
            lines.append("")
            lines.extend(f"- {note}" for note in sorted(notes))
        return "\n".join(lines) + "\n\n"
