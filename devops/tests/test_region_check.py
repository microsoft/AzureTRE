"""Run the capacity checker's lifecycle without Azure credentials or Terraform."""

import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stdout, redirect_stderr
from unittest.mock import Mock, call, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "region_check"))
import ci  # noqa: E402
import region_check as runner  # noqa: E402


# Emulate Terraform and its provider without starting a real Azure deployment.
HELPER = """
import os, signal, sys, time
from pathlib import Path

root = Path(os.environ["RUNNER_TEMP"])
def stop(*args):
    (root / "interrupted").touch()
    sys.exit(0)

signal.signal(signal.SIGINT, stop)
(root / "group").write_text(str(os.getpgrp()))
if "-json" in sys.argv:
    print('{"type":"diagnostic","diagnostic":{"severity":"error","detail":"private error"}}', flush=True)
    if os.fork() == 0:
        signal.signal(signal.SIGINT, signal.SIG_IGN)
        (root / "provider").write_text(str(os.getpid()))
        (root / "ready").touch()
        if os.environ.get("SURVIVING_PROVIDER"):
            deadline = time.monotonic() + 10
            while not (root / "release").exists() and time.monotonic() < deadline:
                time.sleep(0.01)
            sys.exit(0)
    elif os.environ.get("SURVIVING_PROVIDER"):
        sys.exit(0)
else:
    (root / "ready").touch()
time.sleep(10)
"""


class RegionCheckTests(unittest.TestCase):
    def setUp(self):
        self.output = io.StringIO()
        for redirection in (redirect_stdout, redirect_stderr):
            context = redirection(self.output)
            context.__enter__()
            self.addCleanup(context.__exit__, None, None, None)
        self.azure = Mock(subscription="11111111-2222-3333-4444-555555555555", tenant="tenant")
        self.probe_id = "0123456789abcdef"
        self.route = f"resourceGroups/rg-capacity-{self.probe_id}"
        self.group = {
            "id": f"/subscriptions/{self.azure.subscription}/{self.route}",
            "location": "UK South",
            "tags": {"probe_id": self.probe_id, "purpose": "azuretre-capacity-check"},
        }
        self.args = ["--subscription", self.azure.subscription, "--region", "uksouth"]

    def test_read_only_by_default_and_blocked_regions_skip_apply(self):
        with patch.object(runner, "Azure", return_value=self.azure), patch.object(runner, "deploy") as deploy:
            with patch.object(runner, "check_region", return_value=([], [])) as check:
                self.assertEqual(runner.main(self.args), 0)
                check.assert_called_once_with(self.azure.get, "uksouth", "Standard_B2as_v2", 3)
                self.assertIn("Allocation untested", self.output.getvalue())
            with patch.object(runner, "check_region", return_value=([], ["Cosmos DB restricted"])) as check:
                self.assertEqual(runner.main(self.args + ["--vm-sku", "Standard_B2s_v2", "--deploy", "--core-only"]), 1)
                check.assert_called_once_with(self.azure.get, "uksouth", "Standard_B2s_v2", 2)
            deploy.assert_not_called()

    def test_deploy_needs_explicit_region(self):
        with self.assertRaises(SystemExit) as error:
            runner.main(["--subscription", "example", "--deploy"])
        self.assertEqual(error.exception.code, 2)

    def test_policy_assignment_alone_only_warns_about_west_europe(self):
        for properties in ({}, {"notScopes": [f"/subscriptions/{self.azure.subscription}"]}):
            self.azure.get.return_value = {"value": [{"name": "sys.blockwesteurope", "properties": properties}]}
            with patch.object(runner, "check_region", return_value=([], [])):
                self.assertTrue(runner.inspect_region(self.azure, "westeurope", "Standard_B2s_v2", 3))
        self.assertEqual(self.output.getvalue().count("Warning: sys.blockwesteurope"), 2)
        self.assertNotIn("BLOCKED", self.output.getvalue())

    @staticmethod
    def fake_setup(command, *, cwd, **kwargs):
        if command[0] == "ssh-keygen":
            (cwd / "key").write_text("unused")
            (cwd / "key.pub").write_text("test public key")
        elif command[:2] != ["terraform", "init"]:
            raise AssertionError(command)

    def run_probe(self, responses, apply_error=None):
        self.azure.get.side_effect = responses
        self.applied = False

        def fake_apply(directory, env):
            self.applied = True
            self.directory = directory
            for filename in ("main.tf", "variables.tf", "outputs.tf", ".terraform.lock.hcl"):
                self.assertEqual((directory / filename).read_bytes(), (runner.TERRAFORM / filename).read_bytes())
            self.assertFalse((directory / "key").exists())
            self.assertNotIn("TF_CLI_ARGS_apply", env)
            self.assertNotIn("ARM_CLIENT_ID", env)
            values = json.loads((directory / "terraform.tfvars.json").read_text())
            self.assertEqual(values["subscription_id"], self.azure.subscription)
            self.assertEqual(values["probe_id"], self.probe_id)
            self.assertEqual(values["vm_sku"], "Standard_B2s_v2")
            if apply_error:
                raise apply_error

        with (
            patch.object(runner.secrets, "token_hex", return_value=self.probe_id),
            patch.object(runner.subprocess, "run", side_effect=self.fake_setup),
            patch.object(runner, "apply", side_effect=fake_apply),
            patch.dict(os.environ, {"TF_CLI_ARGS_apply": "-destroy", "ARM_CLIENT_ID": "inherited"}),
            patch.object(runner.time, "sleep"),
        ):
            runner.deploy(self.azure, "uksouth", "Standard_B2s_v2", True)

    def test_fresh_ssh_key_files_are_removed_before_terraform(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(tempfile, "tempdir", tmp):
            first = runner.generate_public_key()
            second = runner.generate_public_key()
            self.assertNotEqual(first, second)
            for public_key in (first, second):
                self.assertTrue(public_key.startswith("ssh-rsa "))
                self.assertEqual(len(public_key.splitlines()), 1)
            self.assertEqual(list(Path(tmp).iterdir()), [])

    def test_success_verifies_instance_then_waits_for_group_to_disappear(self):
        instances = {"value": [{"properties": {"provisioningState": "Succeeded"}}]}
        self.run_probe([None, instances, self.group, self.group, None])
        self.azure.request.assert_called_once_with(self.route + runner.GROUP_API, method="DELETE")
        self.assertEqual(self.azure.get.call_count, 5)
        self.assertFalse(self.directory.exists())

    def test_no_instance_is_a_failed_allocation_even_after_apply_succeeds(self):
        with self.assertRaisesRegex(RuntimeError, "scale set instance"):
            self.run_probe([None, {"value": []}, self.group, None])
        self.azure.request.assert_called_once_with(self.route + runner.GROUP_API, method="DELETE")

    def test_cleanup_after_partial_failure_timeout_and_interruption(self):
        for error in (RuntimeError("409"), KeyboardInterrupt(), subprocess.TimeoutExpired("terraform", 1800)):
            with self.subTest(error=error), self.assertRaises(type(error)):
                self.azure.reset_mock()
                self.run_probe([None, self.group, None], error)
            self.azure.request.assert_called_once_with(self.route + runner.GROUP_API, method="DELETE")
            self.assertFalse(self.directory.exists())

    def exercise_process_group(self, *, workflow, surviving_provider=False):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        executable = root / "terraform"
        executable.write_text(f"#!{sys.executable}\n" + HELPER)
        executable.chmod(0o700)
        wait = subprocess.Popen.wait

        def bounded_wait(process, timeout=None):
            if timeout == 1800:
                deadline = time.monotonic() + 4
                while not (root / "ready").exists() and time.monotonic() < deadline:
                    time.sleep(0.01)
                self.assertTrue((root / "ready").exists())
                if not workflow:
                    raise KeyboardInterrupt
                timeout = 3 if surviving_provider else 0.05
            return wait(process, timeout)

        def verify_stopped(*args, **kwargs):
            self.assertTrue((root / "interrupted").exists())
            try:
                os.killpg(int((root / "group").read_text()), 0)
            except ProcessLookupError:
                return
            # Containers without an init process can retain the dead provider until exit.
            self.assertEqual(sys.platform, "linux")
            provider = (root / "provider").read_text()
            try:
                self.assertEqual(Path(f"/proc/{provider}/stat").read_text().split()[2], "Z")
            except FileNotFoundError:
                with self.assertRaises(ProcessLookupError):
                    os.killpg(int((root / "group").read_text()), 0)

        self.azure.get.return_value = None
        with (
            patch.dict(
                os.environ,
                PATH=str(root),
                RUNNER_TEMP=str(root),
                GITHUB_RUN_ID="34",
                GITHUB_RUN_ATTEMPT="1",
                APPROVED_ATTEMPT="1",
                GITHUB_REPOSITORY_ID="12",
                SURVIVING_PROVIDER="yes" if surviving_provider else "",
                AZURE_CLIENT_ID="fake",
                AZURE_SUBSCRIPTION_ID=self.azure.subscription,
                CI_VM_SKU="Standard_B2s_v2",
            ),
            patch.object(runner.subprocess, "run", side_effect=self.fake_setup),
            patch.object(subprocess.Popen, "wait", bounded_wait),
            patch.object(runner, "cleanup", side_effect=verify_stopped) as cleanup,
            patch.object(ci, "Azure", return_value=self.azure),
            patch.object(ci, "inspect_region", return_value=True),
        ):
            if surviving_provider:
                flow = ci.Workflow("uksouth")
                self.azure.get.side_effect = [None, {"value": [{"properties": {"provisioningState": "Succeeded"}}]}]
                with patch.object(ci, "cleanup") as recovery:
                    try:
                        # Keep the provider alive until both deletion paths have refused to proceed.
                        with patch.object(runner, "time", wraps=time) as clock:
                            clock.sleep.return_value = None
                            with self.assertRaisesRegex(ci.CleanupError, "processes stopped"):
                                flow.run("deploy")
                            self.assertEqual(flow.process.read_text(), (root / "group").read_text())
                            with self.assertRaisesRegex(ci.CleanupError, "processes stopped"):
                                ci.Workflow("uksouth").recover()
                        self.assertEqual(json.loads(flow.summary.read_text())["cleanup"], "Unconfirmed")
                        cleanup.assert_not_called()
                        recovery.assert_not_called()
                    finally:
                        (root / "release").touch()
                    ci.Workflow("uksouth").recover()
                    recovery.assert_called_once()
                self.assertEqual(json.loads(flow.summary.read_text())["cleanup"], "Verified absent")
                return
            if workflow:
                flow = ci.Workflow("uksouth")
                flow.run("deploy")
                self.assertIn("private error", self.output.getvalue())
                self.assertIn("TimeoutExpired", self.output.getvalue())
                for report in flow.directory.iterdir():
                    self.assertNotIn("private error", report.read_text())
                self.assertEqual(json.loads(flow.summary.read_text())["cleanup"], "Verified absent")
            else:
                with self.assertRaises(KeyboardInterrupt):
                    runner.deploy(self.azure, "uksouth", "Standard_B2s_v2", True)
            cleanup.assert_called_once()

    def test_interrupt_waits_for_graceful_shutdown_before_cleanup(self):
        self.exercise_process_group(workflow=False)

    def test_workflow_timeout_kills_surviving_provider_before_cleanup(self):
        self.exercise_process_group(workflow=True)

    def test_recovery_waits_for_provider_even_after_clean_cli_exit(self):
        self.exercise_process_group(workflow=True, surviving_provider=True)

    def test_existing_group_never_reused(self):
        with self.assertRaisesRegex(RuntimeError, "reuse"):
            self.run_probe([self.group])
        self.assertFalse(self.applied)
        self.azure.request.assert_not_called()

    def test_late_create_and_temporary_delete_conflict(self):
        self.azure.request.side_effect = [runner.TransientError("409"), None]
        with self.assertRaisesRegex(RuntimeError, "partial"):
            self.run_probe([None] * 8 + [self.group, self.group, None], RuntimeError("partial"))
        self.assertEqual(self.azure.request.call_args_list, [call(self.route + runner.GROUP_API, method="DELETE")] * 2)

    def test_interrupted_create_stays_unconfirmed_after_only_missing_reads(self):
        with (
            patch.object(runner.time, "monotonic", side_effect=[0, 0, 10, 20, 30, 1199, 1200]),
            self.assertRaisesRegex(runner.CleanupError, "did not confirm"),
        ):
            self.run_probe([None] * 6, KeyboardInterrupt())
        self.assertEqual(self.azure.get.call_count, 6)
        self.azure.request.assert_not_called()

    def test_confirmed_create_permits_repeated_absence_on_recovery(self):
        self.azure.get.return_value = None
        with patch.object(runner.time, "sleep"):
            runner.cleanup(self.azure, self.probe_id, "uksouth", created=True)
        self.assertEqual(self.azure.get.call_count, 4)
        self.azure.request.assert_not_called()

    def test_retry_checks_ownership_again(self):
        self.azure.request.side_effect = runner.TransientError("429")
        with self.assertRaisesRegex(runner.CleanupError, "Refusing deletion"):
            self.run_probe([None, self.group, {**self.group, "tags": {}}], RuntimeError("partial"))
        self.azure.request.assert_called_once()

    def test_foreign_groups_never_deleted(self):
        for changes in ({"id": "/other"}, {"tags": {}}, {"location": "other"}, {"tags": {"probe_id": "other"}}):
            with self.subTest(changes=changes), self.assertRaisesRegex(runner.CleanupError, "Refusing deletion"):
                self.run_probe([None, {**self.group, **changes}], RuntimeError("partial"))
        self.azure.request.assert_not_called()

    def test_unconfirmed_cleanup_aborts_remaining_regions(self):
        with (
            patch.object(runner, "Azure", return_value=self.azure),
            patch.object(runner, "inspect_region", return_value=True),
            patch.object(runner, "deploy", side_effect=runner.CleanupError("check group")) as deploy,
            self.assertRaises(runner.CleanupError),
        ):
            runner.main(self.args + ["swedencentral", "--deploy"])
        self.assertEqual(deploy.call_args_list, [call(self.azure, "uksouth", "Standard_B2as_v2", True)])

    def test_pagination_rejects_another_subscription(self):
        client = runner.Azure.__new__(runner.Azure)
        client.root = runner.ARM + "subscriptions/one/"
        client.request = Mock(return_value={"value": [], "nextLink": runner.ARM + "subscriptions/two/other"})
        with self.assertRaisesRegex(RuntimeError, "outside"):
            client.get("providers/Microsoft.Compute/skus")
        client.request.assert_called_once()

    def test_only_resource_group_not_found_confirms_cleanup(self):
        client = runner.Azure.__new__(runner.Azure)
        client.root, client.context, client.refresh, client.token = (
            runner.ARM + "subscriptions/one/",
            None,
            float("inf"),
            "mock",
        )
        with patch.object(runner, "urlopen") as request:
            for route in ("file:///tmp", "https://other", "providers/../other"):
                with self.assertRaises(ValueError):
                    client.get(route)
            request.assert_not_called()
            route = self.route + runner.GROUP_API
            for code in ("SubscriptionNotFound", "ResourceGroupNotFound"):
                body = io.BytesIO(json.dumps({"error": {"code": code}}).encode())
                request.side_effect = runner.HTTPError(client.root + route, 404, "missing", {}, body)
                if code == "SubscriptionNotFound":
                    with self.assertRaisesRegex(RuntimeError, code):
                        client.get(route)
                else:
                    self.assertIsNone(client.get(route))
