"""Exercise the manual workflow without logging in or allocating resources."""

import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "region_check"))
import ci  # noqa: E402
import region_check  # noqa: E402
from report import RESOURCES  # noqa: E402


class RegionWorkflowTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.azure = Mock(subscription="11111111-2222-3333-4444-555555555555", tenant="mock-tenant")
        self.probe_id = "0123456789abcdef"
        self.private_log = io.StringIO()
        self.route = f"resourceGroups/rg-capacity-{self.probe_id}"
        self.group = {
            "id": f"/subscriptions/{self.azure.subscription}/{self.route}",
            "location": "UK South",
            "tags": {"probe_id": self.probe_id, "purpose": "azuretre-capacity-check", "workflow_run": "12-34-1"},
        }
        env = {
            "GITHUB_EVENT_NAME": "workflow_dispatch",
            "CI_VM_SKU": "Standard_B2s_v2",
            "GITHUB_REPOSITORY_ID": "12",
            "GITHUB_RUN_ID": "34",
            "GITHUB_RUN_ATTEMPT": "1",
            "APPROVED_ATTEMPT": "1",
            "GITHUB_OUTPUT": str(self.root / "output"),
            "RUNNER_TEMP": temporary.name,
            "AZURE_CLIENT_ID": "mock-client",
            "AZURE_SUBSCRIPTION_ID": self.azure.subscription,
            "MODE": "check",
            "REGION": "uksouth",
        }
        for item in (
            patch.dict(os.environ, env),
            patch.object(ci, "Azure", return_value=self.azure),
            patch.object(sys, "stdout", io.StringIO()),
            patch.object(sys, "stderr", self.private_log),
        ):
            item.start()
            self.addCleanup(item.stop)

    def test_region_dispatch(self):
        with patch.dict(
            os.environ, REGION="ci-location", CI_LOCATION=" UK South ", MORE_REGIONS="North Europe, uksouth"
        ):
            ci.main("regions")
        output = dict(line.split("=", 1) for line in (self.root / "output").read_text().splitlines())
        self.assertEqual(json.loads(output["regions"]), ["uksouth", "northeurope"])
        self.assertEqual(json.loads(output["batches"]), ["uksouth", "northeurope"])
        for value in ("", "../secret", "uksouth\nnew=value", "uk\nsouth", "uksouth\r\n", "uksouth;echo"):
            with self.assertRaises(ValueError):
                ci.regions("none", value, "")

    def test_capacity_rejects_other_clouds_before_scheduling_jobs(self):
        with (
            patch.dict(os.environ, AZURE_ENVIRONMENT="AzureUSGovernment"),
            self.assertRaisesRegex(ValueError, "only AzureCloud"),
        ):
            ci.main("regions")
        self.assertFalse((self.root / "output").exists())
        ci.Azure.assert_not_called()

    def test_private_exception_and_sanitised_failure_note(self):
        for operation, outcome, note in (
            ("Azure", "Azure session failed", "CICD identity"),
            ("inspect_region", "Preflight failed", "permissions"),
            ("deploy", "Deployment setup failed", "Terraform initialisation"),
        ):
            private = f"/subscriptions/{self.azure.subscription}/private-{operation}"
            with (
                self.subTest(operation=operation),
                patch.dict(os.environ, MODE="deploy"),
                patch.object(ci, "inspect_region", return_value=True),
                patch.object(ci, operation, side_effect=RuntimeError(private)),
                patch.object(sys, "stdout", io.StringIO()),
            ):
                ci.main("probe")
                self.assertIn(private, self.private_log.getvalue())
                with self.assertRaises(SystemExit):
                    ci.main("verdict")
                for filename in ("uksouth.json", "uksouth-failed.md"):
                    report = (self.root / "capacity-summary" / filename).read_text()
                    self.assertIn(outcome, report)
                    self.assertIn(note, report)
                    self.assertNotIn(self.azure.subscription, report)
                self.assertIn(note, sys.stdout.getvalue().partition("###")[0])
                self.assertNotIn(self.azure.subscription, sys.stdout.getvalue())

    def test_non_manual_and_unknown_mode_refused(self):
        for env in ({"GITHUB_EVENT_NAME": "push"}, {"GITHUB_EVENT_NAME": "pull_request"}, {"MODE": "invalid"}):
            with patch.dict(os.environ, env), self.assertRaises((ValueError, RuntimeError)):
                ci.main("probe")
        self.azure.get.assert_not_called()

    def test_check_and_blocked_deployment_never_allocate(self):
        with patch.object(ci, "deploy") as deploy, patch.object(ci, "inspect_region", side_effect=[True, False]):
            ci.main("probe")
            ci.main("verdict")
            self.assertIn("Allocation untested", (self.root / "capacity-summary/uksouth-ok.md").read_text())
            with patch.dict(os.environ, MODE="deploy", REGION="northeurope"):
                ci.main("probe")
                with self.assertRaises(SystemExit) as failed:
                    ci.main("verdict")
                self.assertEqual(failed.exception.code, 1)
            self.assertIn(
                "Blocked before deployment", (self.root / "capacity-summary/northeurope-failed.md").read_text()
            )
            deploy.assert_not_called()

    def previous_probe(self, region, attempt):
        previous = self.root / "previous-capacity"
        marker = previous / f"capacity-started-{region}-{attempt}" / f"{region}-{attempt}.started"
        marker.parent.mkdir(parents=True)
        marker.write_text(region)
        report = previous / f"capacity-{region}-{attempt}" / f"{region}.json"
        report.parent.mkdir()
        return report

    def completed_batches(self, *batches):
        (self.root / "completed-steps").write_text("".join(f"Check capacity batch {batch}\n" for batch in batches))

    def test_parallel_dispatch_runs_fixed_pairs_then_a_final_single_region(self):
        with patch.dict(os.environ, PARALLEL="true", MORE_REGIONS="swedencentral,northeurope"):
            ci.main("regions")
        output = dict(line.split("=", 1) for line in (self.root / "output").read_text().splitlines())
        self.assertEqual(json.loads(output["batches"]), ["uksouth,swedencentral", "northeurope"])
        for batch in ("", "uksouth,swedencentral,northeurope", "uk/south"):
            with patch.dict(os.environ, BATCH_REGIONS=batch), self.assertRaises(ValueError):
                ci.main("batch")

    def test_single_marker_without_report_blocks_even_current_attempt(self):
        self.completed_batches("first")
        previous = self.root / "previous-capacity"
        previous.mkdir()
        # A single marker is extracted without an artifact directory.
        (previous / "first-1.started").write_text("first")
        self.assertFalse(ci.prior_cleanup_confirmed(previous, ["first", "next"], ["next"], 1))

    def test_missing_evidence_blocks_reruns_and_later_batches(self):
        previous = self.root / "previous-capacity"
        selected = ["first", "second"]
        self.assertFalse(ci.prior_cleanup_confirmed(previous, selected, selected, 1))
        self.completed_batches()
        self.assertTrue(ci.prior_cleanup_confirmed(previous, selected, selected, 1))
        self.assertFalse(ci.prior_cleanup_confirmed(previous, selected, selected, 2))
        self.completed_batches("first")
        self.assertFalse(ci.prior_cleanup_confirmed(previous, selected, ["second"], 1))
        self.previous_probe("first", 1).write_text('{"cleanup":"Verified absent"}')
        self.assertTrue(ci.prior_cleanup_confirmed(previous, selected, ["second"], 1))
        self.completed_batches()
        self.assertFalse(ci.prior_cleanup_confirmed(previous, selected, selected, 2))
        report = self.previous_probe("second", 1)
        report.write_text('{"cleanup":"Not needed"}')
        self.assertTrue(ci.prior_cleanup_confirmed(previous, selected, selected, 2))
        next(previous.rglob("second-1.started")).unlink()
        report.write_text('{"cleanup":"Unconfirmed"}')
        self.assertFalse(ci.prior_cleanup_confirmed(previous, selected, selected, 2))
        self.assertFalse(ci.prior_cleanup_confirmed(previous, selected, ["second"], 1))

    def test_rerunning_a_regional_job_alone_cannot_reuse_an_earlier_approval(self):
        with patch.dict(os.environ, GITHUB_RUN_ATTEMPT="2", MODE="deploy"), patch.object(ci, "deploy") as deploy:
            ci.main("probe")
            deploy.assert_not_called()
            with self.assertRaises(SystemExit):
                ci.main("verdict")

    def test_out_of_order_batches_require_evidence_only_for_completed_regions(self):
        selected = ["uksouth", "francecentral", "swedencentral", "polandcentral", "northeurope"]
        previous = self.root / "previous-capacity"
        completed = []
        # GitHub starts the last single region, then the second pair, then the first.
        for batch in (selected[4:], selected[2:4], selected[:2]):
            self.completed_batches(*completed)
            self.assertTrue(ci.prior_cleanup_confirmed(previous, selected, batch, 1))
            for region in batch:
                self.previous_probe(region, 1).write_text('{"cleanup":"Verified absent"}')
            completed.append(",".join(batch))
        self.completed_batches(*completed)
        self.assertFalse(ci.prior_cleanup_confirmed(previous, selected, selected[:2], 1))

    def test_later_pair_cannot_bypass_missing_or_failed_cleanup_after_reordering(self):
        selected = ["uksouth", "swedencentral", "northeurope"]
        previous = self.root / "previous-capacity"
        self.completed_batches("northeurope")
        self.assertFalse(ci.prior_cleanup_confirmed(previous, selected, selected[:2], 1))
        report = self.previous_probe("northeurope", 1)
        report.write_text('{"cleanup":"Unconfirmed"}')
        self.assertFalse(ci.prior_cleanup_confirmed(previous, selected, selected[:2], 1))
        report.write_text('{"cleanup":"Not needed"}')
        self.assertTrue(ci.prior_cleanup_confirmed(previous, selected, selected[:2], 1))

    def test_rerun_cannot_hide_an_earlier_unresolved_probe(self):
        self.completed_batches("uksouth")
        first = self.previous_probe("uksouth", 1)
        second = self.previous_probe("uksouth", 2)
        self.previous_probe("northeurope", 1).write_text('{"cleanup":"Not needed"}')
        second.write_text('{"cleanup":"Verified absent"}')
        args = (self.root / "previous-capacity", ["uksouth", "northeurope"], ["northeurope"], 2)
        self.assertFalse(ci.prior_cleanup_confirmed(*args))
        first.write_text('{"cleanup":"Unconfirmed"}')
        self.assertFalse(ci.prior_cleanup_confirmed(*args))
        first.write_text('{"cleanup":"Verified absent"}')
        self.assertTrue(ci.prior_cleanup_confirmed(*args))
        second.write_text('{"cleanup":"Unconfirmed"}')
        self.assertFalse(ci.prior_cleanup_confirmed(*args))

    def test_earlier_failed_probe_can_continue_only_after_verified_cleanup(self):
        self.completed_batches("first,second")
        report = self.previous_probe("first", 1)
        second = self.previous_probe("second", 1)
        second.write_text('{"cleanup":"Verified absent"}')

        def run_batch():
            with patch.dict(
                os.environ,
                BATCH_REGIONS="uksouth,northeurope",
                SELECTED_REGIONS='["first","second","uksouth","northeurope"]',
            ):
                (self.root / "output").write_text("")
                ci.main("batch")
            outputs = dict(line.split("=", 1) for line in (self.root / "output").read_text().splitlines())
            with patch.dict(os.environ, APPROVED_ATTEMPT=outputs.get("approved_attempt", "")):
                ci.main("probe")

        with patch.dict(os.environ, MODE="deploy"), patch.object(ci, "inspect_region", return_value=True) as inspect:
            for prior in (None, "invalid", "{}", '{"cleanup":"Unconfirmed"}'):
                with self.subTest(prior=prior):
                    if prior is not None:
                        report.write_text(prior)
                    run_batch()
                    inspect.assert_not_called()
                    with self.assertRaises(SystemExit):
                        ci.main("verdict")
                    self.assertIn(
                        "Previous cleanup unconfirmed", (self.root / "capacity-summary/uksouth-failed.md").read_text()
                    )
            with patch.object(ci, "deploy") as deploy:
                for cleanup in ("Not needed", "Verified absent"):
                    with patch.dict(os.environ, REGION="next" if cleanup == "Not needed" else "last"):
                        report.write_text(json.dumps({"outcome": "Allocation unconfirmed", "cleanup": cleanup}))
                        run_batch()
                self.assertEqual(deploy.call_count, 2)

    def test_verdict_requires_complete_results_even_when_apply_succeeded(self):
        flow = ci.Workflow("uksouth")
        flow.cleanup_status = "Verified absent"
        flow.results["azurerm_servicebus_namespace.probe"] = "Created"
        flow.publish("Allocated", True)
        with self.assertRaises(SystemExit):
            ci.main("verdict")
        flow.results = dict.fromkeys(RESOURCES, "Created")
        flow.publish("Allocated", True)
        ci.main("verdict")

    def test_workflow_deploys_with_oidc_and_reports_verified_cleanup(self):
        def setup(command, *, cwd, **kwargs):
            if command[0] == "ssh-keygen":
                (cwd / "key").touch()
                (cwd / "key.pub").write_text("public")

        def apply(directory, env, output, *, workflow):
            self.assertEqual(env["ARM_USE_OIDC"], "true")
            self.assertEqual(env["ARM_USE_CLI"], "false")
            self.assertEqual(env["ARM_CLIENT_ID"], "mock-client")
            self.assertEqual(env["ARM_SUBSCRIPTION_ID"], self.azure.subscription)
            self.assertNotIn("ARM_CLIENT_SECRET", env)
            variables = json.loads((directory / "terraform.tfvars.json").read_text())
            self.assertEqual(variables["workflow_run"], "12-34-1")
            self.assertEqual(variables["vm_sku"], "Standard_B2s_v2")
            self.assertEqual(ci.Workflow("uksouth").marker.read_text(), self.probe_id)
            self.assertEqual(workflow.process.read_text(), "starting")
            workflow.record_process("stopped")
            event = {"type": "apply_complete", "hook": {"resource": {"addr": "azurerm_servicebus_namespace.probe"}}}
            output.write((json.dumps(event) + "\n").encode())
            output.flush()

        instances = {"value": [{"properties": {"provisioningState": "Succeeded"}}]}
        self.azure.get.side_effect = [None, instances, self.group, None]
        with (
            patch.dict(os.environ, MODE="deploy", ARM_CLIENT_SECRET="inherited"),
            patch.object(ci, "inspect_region", return_value=True),
            patch.object(region_check.secrets, "token_hex", return_value=self.probe_id),
            patch.object(region_check.subprocess, "run", side_effect=setup),
            patch.object(region_check, "apply", side_effect=apply),
            patch.object(region_check.time, "sleep"),
        ):
            ci.main("probe")
            ci.main("recover")
        self.azure.request.assert_called_once_with(self.route + region_check.GROUP_API, method="DELETE")
        report = (self.root / "capacity-summary/uksouth-ok.md").read_text()
        self.assertIn("Allocated", report)
        self.assertIn("Verified absent", report)
        self.assertIn("Premium Service Bus | No check | Created", report)
        self.assertNotIn(self.probe_id, report)
        summary = (self.root / "capacity-summary/uksouth.json").read_text()
        self.assertNotIn(self.probe_id, summary)
        self.assertNotIn(self.azure.subscription, summary)
        self.assertIn(["Premium Service Bus", "No check", "Created"], json.loads(summary)["rows"])
        self.assertFalse(ci.Workflow("uksouth").marker.exists())

    def test_recovery_requires_a_known_process_group_or_confirmed_shutdown(self):
        flow = ci.Workflow("uksouth")
        flow.record(self.probe_id)
        self.assertEqual(flow.process.read_text(), "starting")
        self.assertEqual(flow.process.stat().st_mode & 0o777, 0o600)
        with patch.object(os, "killpg") as signal_group:
            for state in ("starting", "", "0", "1", "-12", "9999999999", "123\n"):
                with self.subTest(state=state), self.assertRaisesRegex(ci.CleanupError, "Unknown Terraform"):
                    flow.record_process(state)
                    ci.main("recover")
            flow.process.unlink()
            with self.assertRaises(FileNotFoundError):
                ci.main("recover")
            signal_group.assert_not_called()
        ci.Azure.assert_not_called()
        self.assertTrue(flow.marker.exists())

    def test_recovery_only_checks_the_saved_group_and_fails_closed_on_access_errors(self):
        flow = ci.Workflow("uksouth")
        flow.record(self.probe_id)
        flow.record_process(12345)
        flow.publish("Allocation unconfirmed", False)
        with patch.object(os, "killpg", side_effect=PermissionError()) as signal_group:
            with patch.object(region_check.time, "sleep"), self.assertRaisesRegex(ci.CleanupError, "processes stopped"):
                ci.main("recover")
            ci.Azure.assert_not_called()
            self.assertEqual(json.loads(flow.summary.read_text())["cleanup"], "Unconfirmed")
            signal_group.side_effect = ProcessLookupError()
            with patch.object(ci, "cleanup") as cleanup:
                ci.main("recover")
            cleanup.assert_called_once()
            self.assertEqual({args.args for args in signal_group.call_args_list}, {(12345, 0)})
        self.assertFalse(flow.marker.exists())
        self.assertFalse(flow.process.exists())
        self.assertEqual(json.loads(flow.summary.read_text())["cleanup"], "Verified absent")

    def stopped_workflow(self):
        flow = ci.Workflow("uksouth")
        flow.record(self.probe_id)
        flow.record_process("stopped")
        return flow

    def test_interrupted_success_report_recovers_without_downgrading_the_result(self):
        flow = self.stopped_workflow()
        flow.results = dict.fromkeys(RESOURCES, "Created")
        flow.confirm_cleanup()
        with patch.object(flow, "render", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            flow.publish("Allocated", True)
        self.assertTrue(flow.marker.exists())
        self.assertEqual(flow.process.read_text(), "cleaned")
        self.assertEqual(json.loads(flow.summary.read_text())["cleanup"], "Verified absent")
        self.assertFalse((flow.directory / "uksouth-ok.md").exists())
        ci.main("recover")
        ci.Azure.assert_not_called()
        ci.main("verdict")
        self.assertIn("Verified absent", (flow.directory / "uksouth-ok.md").read_text())
        self.assertFalse((flow.directory / "uksouth-failed.md").exists())
        self.assertFalse(flow.marker.exists())
        self.assertFalse(flow.process.exists())

    def test_recovery_interrupted_after_deletion_retries_only_the_report(self):
        flow = self.stopped_workflow()
        flow.results["azurerm_resource_group.probe"] = "Created"
        flow.publish("Allocation unconfirmed", False)
        with patch.object(ci, "cleanup") as cleanup:
            with (
                patch.object(ci.Workflow, "save_report", side_effect=KeyboardInterrupt),
                self.assertRaises(KeyboardInterrupt),
            ):
                ci.main("recover")
            self.assertTrue(flow.marker.exists())
            self.assertEqual(flow.process.read_text(), "cleaned")
            self.assertEqual(json.loads(flow.summary.read_text())["cleanup"], "Unconfirmed")
            ci.main("recover")
            cleanup.assert_called_once()
            ci.Azure.assert_called_once()
        self.assertEqual(json.loads(flow.summary.read_text())["cleanup"], "Verified absent")
        text = (flow.directory / "uksouth-failed.md").read_text()
        self.assertIn("Verified absent", text)
        self.assertIn("Resource group | No check | Created", text)
        self.assertFalse(flow.marker.exists())
        self.assertFalse(flow.process.exists())

    def test_interruption_before_any_report_preserves_verified_cleanup(self):
        flow = self.stopped_workflow()
        flow.confirm_cleanup()
        ci.main("recover")
        ci.Azure.assert_not_called()
        data = json.loads(flow.summary.read_text())
        self.assertEqual(data["outcome"], "Interrupted or incomplete")
        self.assertEqual(data["cleanup"], "Verified absent")
        self.assertFalse(flow.marker.exists())
        self.assertFalse(flow.process.exists())

    def test_fallback_rechecks_ownership_and_deletes_only_this_run(self):
        flow = self.stopped_workflow()
        other = {**self.group, "tags": {**self.group["tags"], "workflow_run": "12-34-2"}}
        self.azure.get.side_effect = [other, self.group, None]
        with self.assertRaisesRegex(RuntimeError, "Refusing deletion"):
            ci.main("recover")
        self.azure.request.assert_not_called()
        self.assertTrue(flow.marker.exists())
        with patch.object(region_check.time, "sleep"):
            ci.main("recover")
        self.assertFalse(flow.marker.exists())
        self.azure.request.assert_called_once_with(self.route + region_check.GROUP_API, method="DELETE")

    def test_fallback_waits_for_an_existing_delete(self):
        flow = self.stopped_workflow()
        self.azure.get.side_effect = [{**self.group, "properties": {"provisioningState": "Deleting"}}, None]
        with patch.object(region_check.time, "sleep"):
            ci.main("recover")
        self.azure.request.assert_not_called()
        self.assertFalse(flow.marker.exists())
        fallback = (self.root / "capacity-summary/uksouth-failed.md").read_text()
        self.assertIn("Interrupted or incomplete", fallback)
        self.assertIn("Verified absent", fallback)
        self.assertNotIn("Not attempted", fallback)

    def test_recovery_cannot_confirm_absence_until_group_creation_was_confirmed(self):
        flow = self.stopped_workflow()
        self.azure.get.return_value = None
        for state in ("Unconfirmed", "Created"):
            flow.results["azurerm_resource_group.probe"] = state
            flow.publish("Allocation unconfirmed", False)
            with (
                patch.object(region_check.time, "sleep"),
                patch.object(region_check.time, "monotonic", side_effect=[0, 0, 10, 20, 30, 1200]),
            ):
                if state == "Unconfirmed":
                    with self.assertRaisesRegex(RuntimeError, "did not confirm deletion"):
                        ci.main("recover")
                    self.assertTrue(flow.marker.exists())
                    self.assertEqual(json.loads(flow.summary.read_text())["cleanup"], "Unconfirmed")
                else:
                    ci.main("recover")
                    self.assertFalse(flow.marker.exists())
                    self.assertEqual(json.loads(flow.summary.read_text())["cleanup"], "Verified absent")
        self.azure.request.assert_not_called()

    def test_recovery_recreates_missing_markdown_from_saved_results(self):
        flow = self.stopped_workflow()
        flow.results["azurerm_servicebus_namespace.probe"] = "Created"
        flow.publish("Allocation unconfirmed", False)
        report = self.root / "capacity-summary/uksouth-failed.md"
        report.unlink()
        with patch.object(ci, "cleanup"):
            ci.main("recover")
        text = report.read_text()
        self.assertIn("Premium Service Bus | No check | Created", text)
        self.assertIn("Cleanup **Verified absent**", text)

    def test_recovery_preserves_partial_results_and_only_updates_cleanup(self):
        def partial_deployment(azure, region, sku, include_workspace, *, workflow):
            workflow.record(self.probe_id)
            workflow.record_process("stopped")
            workflow.preflight(["App Service P1v2 0/10 used", "Cosmos DB non-zonal access allowed"], [])
            workflow.results['azurerm_service_plan.plan["api"]'] = "Created"
            workflow.results['azurerm_service_plan.plan["airlock"]'] = "No available instances"
            workflow.notes.add("The VM size has zone restrictions.")
            raise ci.CleanupError("Temporary deletion failure")

        with (
            patch.dict(os.environ, MODE="deploy"),
            patch.object(ci, "inspect_region", return_value=True),
            patch.object(ci, "deploy", side_effect=partial_deployment),
            self.assertRaises(ci.CleanupError),
        ):
            ci.main("probe")
        directory = self.root / "capacity-summary"
        report = directory / "uksouth-failed.md"
        summary = directory / "uksouth.json"
        before = report.read_text()
        prior = json.loads(summary.read_text())
        self.assertIn("Quota available | Created", before)
        self.assertEqual(prior["cleanup"], "Unconfirmed")

        with patch.object(ci, "cleanup"):
            ci.main("recover")
        self.assertEqual(report.read_text(), before.replace("Cleanup **Unconfirmed**", "Cleanup **Verified absent**"))
        self.assertEqual(json.loads(summary.read_text()), {**prior, "cleanup": "Verified absent"})
        self.assertFalse((directory / "uksouth-ok.md").exists())
