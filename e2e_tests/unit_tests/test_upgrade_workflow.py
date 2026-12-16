"""Check the manual branch workflow's upgrade inputs and destructive Airlock opt-in."""

from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest

import yaml

GITHUB = Path(__file__).resolve().parents[2] / ".github"


def workflow(name):
    # BaseLoader keeps the workflow's "on" key as a string.
    return yaml.load((GITHUB / "workflows" / name).read_text(), Loader=yaml.BaseLoader)


class UpgradeWorkflowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.branch = workflow("deploy_tre_branch.yml")
        cls.prepare = cls.branch["jobs"]["prepare-not-main"]
        cls.deploy = cls.branch["jobs"]["run-deploy-tre-not-main"]
        cls.reusable = workflow("deploy_tre_reusable.yml")

    def test_seed_ids_reach_the_container_without_becoming_shell_commands(self):
        steps = self.reusable["jobs"]["e2e_tests_custom"]["steps"]
        runner = next(step for step in steps if step["name"] == "Run E2E Tests")
        action = (GITHUB / "actions/devcontainer_run_command/action.yml").read_text()
        for case in ("airlock", "porter"):
            name = f"{case}SeedWorkspaceId"
            variable = f"{case.upper()}_SEED_WORKSPACE_ID"
            binding = "${{ inputs." + name + " }}"
            self.assertEqual(self.branch["on"]["workflow_dispatch"]["inputs"][name]["default"], "")
            self.assertEqual(self.deploy["with"][name], binding)
            self.assertEqual(self.reusable["on"]["workflow_call"]["inputs"][name]["default"], "")
            self.assertEqual(runner["env"][variable], binding)
            self.assertNotIn(name, runner["with"]["COMMAND"])
            self.assertIn(f"-e {variable} ", action)

    def test_only_confirmed_branch_deployments_override_legacy_airlock(self):
        self.assertEqual(self.branch["on"]["workflow_dispatch"]["inputs"]["removeLegacyAirlockForTre"]["default"], "")
        self.assertEqual(self.prepare["outputs"]["removeLegacyAirlock"], "${{ steps.check-airlock.outputs.confirmed }}")
        self.assertEqual(
            self.deploy["with"]["removeLegacyAirlock"],
            "${{ needs.prepare-not-main.outputs.removeLegacyAirlock == 'true' }}",
        )
        flag = self.reusable["on"]["workflow_call"]["inputs"]["removeLegacyAirlock"]
        self.assertEqual((flag["type"], flag["default"]), ("boolean", "false"))
        steps = self.reusable["jobs"]["deploy_tre"]["steps"]
        core = next(step for step in steps if step["name"] == "Deploy TRE Core")
        self.assertEqual(
            core["with"]["ENABLE_LEGACY_AIRLOCK"],
            "${{ inputs.removeLegacyAirlock && 'false' || vars.ENABLE_LEGACY_AIRLOCK || 'true' }}",
        )

    def test_removal_requires_the_exact_branch_tre_and_a_full_v2_test_deployment(self):
        check = next(step for step in self.prepare["steps"] if step.get("id") == "check-airlock")
        self.assertEqual(check["if"], "inputs.removeLegacyAirlockForTre != ''")
        self.assertEqual(check["env"]["TARGET_TRE"], "${{ inputs.removeLegacyAirlockForTre }}")
        self.assertEqual(check["env"]["BRANCH_TRE"], "${{ steps.run-id.outputs.treid }}")
        selection = {
            "TARGET_TRE": "tre1234",
            "BRANCH_TRE": "tre1234",
            "SELECTOR": "airlock and not airlock_validation",
            "BUNDLE": "",
            "SKIP_DEPLOYMENT": "false",
        }
        for change in (
            {},
            {"TARGET_TRE": "tre9999"},
            {"TARGET_TRE": "*"},
            {"TARGET_TRE": "", "BRANCH_TRE": ""},
            {"SELECTOR": "airlock_upgrade_verify"},
            {"BUNDLE": "tre-workspace-base"},
            {"SKIP_DEPLOYMENT": "true"},
        ):
            with self.subTest(change=change), TemporaryDirectory() as directory:
                output = Path(directory) / "outputs"
                result = subprocess.run(
                    ["bash", "-e", "-c", check["run"]],
                    env={**selection, **change, "GITHUB_OUTPUT": str(output)},
                    capture_output=True,
                    timeout=5,
                )
                if change:
                    self.assertNotEqual(result.returncode, 0)
                    self.assertFalse(output.exists())
                else:
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(output.read_text(), "confirmed=true\n")
