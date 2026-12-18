"""Exercise the combined regional report using local workflow artifacts."""

import json
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "region_check"))
from report import POLICY_ADVISORY, RESOURCES  # noqa: E402
from summary import build_summary  # noqa: E402


CHECKED = "No known blocker found. Allocation untested."


class RegionSummaryTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)

    def record(self, region, outcome="Allocated", cleanup="Verified absent", rows=None, notes=()):
        if rows is None:
            creation = "Created" if outcome == "Allocated" else "Not attempted"
            rows = [[name, "Unknown" if check else "No check", creation] for name, check in RESOURCES.values()]
        data = {"outcome": outcome, "cleanup": cleanup, "rows": rows, "notes": notes}
        (self.directory / f"{region}.json").write_text(json.dumps(data))
        suffix = "ok" if outcome in ("Allocated", CHECKED) else "failed"
        (self.directory / f"{region}-{suffix}.md").write_text(f"### `{region}`\n\nDetails for {region}\n")

    def test_ready_regions_come_before_failures_and_details(self):
        rows = [[name, "Unknown", "Created"] for name, _ in RESOURCES.values()]
        rows[1][2] = "No available instances"
        self.record("swedencentral", "Allocation unconfirmed", rows=rows)
        self.record("uksouth")
        markdown, passed = build_summary(["swedencentral", "uksouth"], self.directory)
        self.assertFalse(passed)
        overview = markdown.partition("<details>")[0]
        rows = [line for line in overview.splitlines() if line.startswith("|") and "`" in line]
        self.assertIn("uksouth", rows[0])
        self.assertIn("✅", rows[0])
        self.assertIn("10/10", rows[0])
        self.assertIn("swedencentral", rows[1])
        self.assertNotIn("✅", rows[1])
        self.assertIn("9/10", rows[1])
        self.assertIn("Airlock", rows[1])
        self.assertIn("No available instances", rows[1])
        for region in ("uksouth", "swedencentral"):
            self.assertIn(f"Details for {region}", markdown)

    def test_verified_deployments_pass_together(self):
        for region in ("uksouth", "francecentral"):
            self.record(region)
        markdown, passed = build_summary(["uksouth", "francecentral"], self.directory)
        self.assertTrue(passed)
        rows = [line for line in markdown.splitlines() if line.startswith("|")]
        self.assertEqual(sum("✅" in row for row in rows), 2)

    def test_read_only_success_is_never_proof_of_capacity(self):
        self.record("uksouth", CHECKED, "Not needed")
        markdown, passed = build_summary(["uksouth"], self.directory)
        self.assertTrue(passed)
        self.assertNotIn("✅", markdown)
        self.assertIn("Preflight only", markdown)

    def test_blocked_preflight_fails_the_batch(self):
        rows = [
            [name, "Access restricted" if check == "cosmos" else "Unknown", "Not attempted"]
            for name, check in RESOURCES.values()
        ]
        self.record("northeurope", "Blocked before deployment", "Not needed", rows)
        markdown, passed = build_summary(["northeurope"], self.directory)
        self.assertFalse(passed)
        self.assertNotIn("✅", markdown)
        self.assertIn("Cosmos DB access restricted", markdown)

    def test_policy_advisory_does_not_fail_preflight(self):
        self.record("westeurope", CHECKED, "Not needed", notes=[POLICY_ADVISORY])
        markdown, passed = build_summary(["westeurope"], self.directory)
        self.assertTrue(passed)
        self.assertIn("Preflight only", markdown)
        self.assertIn(POLICY_ADVISORY, markdown)
        self.assertNotIn("Blocked", markdown)

    def test_conflicting_artifacts_cannot_override_failure(self):
        self.record("uksouth")
        (self.directory / "uksouth-failed.md").write_text("Interrupted")
        markdown, passed = build_summary(["uksouth"], self.directory)
        self.assertFalse(passed)
        self.assertNotIn("✅", markdown)

    def test_missing_partial_or_unclean_results_cannot_pass(self):
        rows = [[name, "Unknown", "Created"] for name, _ in RESOURCES.values()]
        self.record("swedencentral", rows=rows[:-1])
        self.record("uksouth", cleanup="Unconfirmed")
        self.record("northeurope", rows=rows[:-1] + rows[:1])
        self.record("francecentral", "Interrupted or incomplete")
        rows[0][2] = "Unknown"
        self.record("polandcentral", rows=rows)
        for region in (
            "germanywestcentral",
            "swedencentral",
            "uksouth",
            "francecentral",
            "polandcentral",
            "northeurope",
        ):
            with self.subTest(region=region):
                markdown, passed = build_summary([region], self.directory)
                self.assertFalse(passed)
                self.assertIn(region, markdown)
                self.assertNotIn("✅", markdown)
                if region == "uksouth":
                    self.assertIn("Check cleanup", markdown)
