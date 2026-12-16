"""Check the order and the checks of the Porter upgrade cases without Azure."""

import asyncio
from contextlib import asynccontextmanager
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch
import xml.etree.ElementTree as ET

from httpx import AsyncClient, MockTransport, Response

from e2e_tests import helpers
from e2e_tests import test_porter_upgrade as upgrade
from e2e_tests.resources import resource
from e2e_tests.unit_tests.test_airlock_upgrade import OTHER_WORKSPACES, TEST_IDENTITY, admin_token, seed_workspace

WORKSPACE = "33333333-3333-4333-8333-333333333333"
PATH = f"/workspaces/{WORKSPACE}"
SERVICE = f"{PATH}/workspace-services/service"
VMS = {
    upgrade.ACTION_VM: f"{SERVICE}/user-resources/action",
    upgrade.UNINSTALL_VM: f"{SERVICE}/user-resources/uninstall",
}
BLOCKED = f"Error message: Cannot run this action: {upgrade.UPGRADE_REQUIRED} can replace current values."


class PorterUpgradeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.events = []
        self.request = SimpleNamespace(node=SimpleNamespace(user_properties=[]))
        self.seeds = []
        self.upgraded = set()
        self.vm_exists = True
        self.enterContext(
            patch.dict(
                os.environ,
                AZURE_ENVIRONMENT="AzureCloud",
                PORTER_UPGRADE_VALIDATION_DEADLINE="",
                PORTER_SEED_WORKSPACE_ID=WORKSPACE,
            )
        )
        for name, value in (("TEST_WORKSPACE_APP_ID", "app"), ("TEST_WORKSPACE_APP_SECRET", "s")):
            self.enterContext(patch.object(upgrade.config, name, value))
        self.create = self.enterContext(
            patch.object(upgrade, "create_or_get_test_workspace", AsyncMock(return_value=(PATH, WORKSPACE)))
        )
        self.enterContext(
            patch.object(
                upgrade,
                "create_or_get_test_workpace_service",
                AsyncMock(side_effect=lambda *a: self.events.append("service") or (SERVICE, "service")),
            )
        )
        self.clean_up = self.enterContext(
            patch.object(
                upgrade,
                "clean_up_test_workspace",
                AsyncMock(side_effect=lambda *a: self.events.append("delete-workspace")),
            )
        )
        self.disable_and_delete = self.enterContext(
            patch.object(
                upgrade,
                "disable_and_delete_resource",
                AsyncMock(side_effect=lambda *a, **kw: self.events.append("delete-workspace")),
            )
        )
        self.owner_token = self.enterContext(
            patch.object(upgrade, "get_workspace_owner_token", AsyncMock(return_value="owner"))
        )
        self.admin = admin_token({"oid": TEST_IDENTITY})
        self.admin_token = self.enterContext(
            patch.object(upgrade, "get_admin_token", AsyncMock(side_effect=lambda verify: self.admin))
        )

        def vm(name, enabled):
            return {
                "resourcePath": VMS[name],
                "isEnabled": enabled,
                "templateVersion": "3.0.2",
                "properties": {"display_name": name, "azure_resource_id": f"/vm/{name}"},
            }

        async def resource(endpoint, *args):
            if endpoint == "/api/workspaces":
                return {"workspaces": self.seeds}
            if endpoint.endswith("/workspace-services"):
                return {
                    "workspaceServices": [
                        {"templateName": "tre-service-guacamole", "templateVersion": "0.14.4", "resourcePath": SERVICE}
                    ]
                }
            if endpoint.endswith("/user-resources"):
                return {"userResources": [vm(upgrade.ACTION_VM, True), vm(upgrade.UNINSTALL_VM, False)]}
            status = "updated" if endpoint.removeprefix("/api") in self.upgraded else "deployed"
            return {"userResource": {"templateVersion": "3.0.2", "_etag": "etag", "deploymentStatus": status}}

        self.enterContext(patch.object(upgrade, "get_resource", resource))

        async def post(payload, endpoint, *args, method="POST", **kwargs):
            if method == "POST":
                name = payload["properties"]["display_name"]
                self.events.append(f"create {name}")
                return VMS[name], name
            path = endpoint.removeprefix("/api")
            if payload == {"isEnabled": False}:
                self.events.append(f"disable {path}")
            else:
                self.assertEqual(payload, {"templateVersion": "3.0.2"})
                self.assertEqual(kwargs["etag"], "etag")
                self.events.append(f"upgrade {path}")
                self.upgraded.add(path)
            return path, path

        self.enterContext(patch.object(upgrade, "post_resource", post))

        async def action(path, name, *args):
            self.events.append(f"blocked-{name}" if path not in self.upgraded else name)
            if path in self.upgraded:
                return "action_succeeded", False
            return "action_failed", True

        self.enterContext(patch.object(upgrade, "send_action", action))

        async def delete(path, *args):
            if path not in self.upgraded:
                self.events.append("blocked-delete")
                return "deleting_failed", True
            self.events.append("delete")
            self.vm_exists = False
            return "deleted", False

        self.enterContext(patch.object(upgrade, "send_delete", delete))

        class Arm:
            async def request(arm, method, resource_id, api, missing_ok=False):
                self.events.append("vm-exists" if self.vm_exists else "vm-gone")
                return {} if self.vm_exists else None

        @asynccontextmanager
        async def arm_client():
            yield Arm()

        self.enterContext(patch.object(upgrade, "arm_client", arm_client))

    def seed(self, **fields):
        self.seeds = [seed_workspace(WORKSPACE, upgrade.SEED_NAME, templateVersion="2.10.1", **fields)]

    async def test_both_cases_stop_before_any_request_outside_azure_cloud(self):
        # The verify case reads the VM through the Resource Manager endpoint of AzureCloud.
        self.seed()
        self.enterContext(patch.dict(os.environ, AZURE_ENVIRONMENT="AzureUSGovernment"))
        with self.assertRaisesRegex(ValueError, "AzureCloud only"):
            await upgrade.test_seed_resources_with_legacy_overrides(True, self.request)
        with self.assertRaisesRegex(ValueError, "AzureCloud only"):
            await upgrade.test_upgrade_clears_legacy_overrides(True)
        self.admin_token.assert_not_awaited()
        self.assertEqual(self.events, [])

    async def test_seed_keeps_two_vms_and_disables_one(self):
        await upgrade.test_seed_resources_with_legacy_overrides(True, self.request)
        self.assertEqual(
            self.events,
            [
                "service",
                f"create {upgrade.ACTION_VM}",
                f"create {upgrade.UNINSTALL_VM}",
                f"disable {VMS[upgrade.UNINSTALL_VM]}",
            ],
        )
        self.assertEqual(self.create.await_args.kwargs["properties"], {"display_name": upgrade.SEED_NAME})
        self.assertEqual(self.create.await_args.kwargs["auth_type"], "Manual")
        self.assertEqual(self.request.node.user_properties, [("PORTER_SEED_WORKSPACE_ID", WORKSPACE)])

    async def test_seed_refuses_a_second_seed(self):
        self.seed()
        with self.assertRaisesRegex(ValueError, "already exists"):
            await upgrade.test_seed_resources_with_legacy_overrides(True, self.request)
        self.create.assert_not_awaited()

    async def test_seed_does_not_start_without_the_time_for_its_clean_up(self):
        # The job gives all its lifecycle cases one deadline. A late seed must not start a workspace install.
        self.enterContext(patch.dict(os.environ, PORTER_UPGRADE_VALIDATION_DEADLINE=str(time.time() + 60 * 60)))
        with self.assertRaisesRegex(TimeoutError, "Insufficient"):
            await upgrade.test_seed_resources_with_legacy_overrides(True, self.request)
        self.create.assert_not_awaited()
        self.assertEqual(self.events, [])

    async def test_a_failed_seed_is_deleted(self):
        self.enterContext(patch.object(upgrade, "post_resource", AsyncMock(side_effect=AssertionError("failed"))))
        with self.assertRaises(AssertionError):
            await upgrade.test_seed_resources_with_legacy_overrides(True, self.request)
        self.assertEqual(self.events[-1], "delete-workspace")
        self.assertEqual(self.request.node.user_properties, [])

    async def test_cancelled_vm_install_recovers_the_child_before_workspace_cleanup(self):
        for name, vm_path in VMS.items():
            self.events.clear()

            def handle(request):
                vm = json.loads(request.content)["properties"]["display_name"]
                return Response(
                    202,
                    headers={"Location": f"/api{VMS[vm]}/operations/install"},
                    json={"operation": {"resourceId": vm, "resourcePath": VMS[vm]}},
                )

            async def poll(client, endpoint, token):
                if endpoint == f"/api{vm_path}/operations/install":
                    if "cancel-poll" not in self.events:
                        self.events.append("cancel-poll")
                        raise asyncio.CancelledError
                    self.events.append("install-finished")
                return True, "deployed", "", ""

            async def delete(endpoint, *args, **kwargs):
                self.events.append(f"delete {endpoint}")

            with (
                self.subTest(vm=name),
                patch.object(helpers.config, "TRE_URL", "https://tre.example.test"),
                patch.object(upgrade, "post_resource", resource.post_resource),
                patch.object(
                    resource, "AsyncClient", side_effect=lambda **_: AsyncClient(transport=MockTransport(handle))
                ),
                patch.object(resource, "install_done", poll),
                patch.object(resource, "disable_and_delete_resource", delete),
            ):
                with self.assertRaises(asyncio.CancelledError):
                    await upgrade.test_seed_resources_with_legacy_overrides(True, self.request)
                self.assertEqual(
                    self.events,
                    ["service", "cancel-poll", "install-finished", f"delete /api{vm_path}", "delete-workspace"],
                )
                self.assertEqual(self.request.node.user_properties, [])

    async def test_verify_follows_the_documented_order(self):
        self.seed()
        await upgrade.test_upgrade_clears_legacy_overrides(True)
        self.disable_and_delete.assert_awaited_once_with(f"/api{PATH}", self.admin, True, defer_disable_failure=True)
        self.assertEqual(
            self.events,
            [
                "blocked-stop",
                "blocked-delete",
                "vm-exists",
                f"upgrade {VMS[upgrade.ACTION_VM]}",
                f"upgrade {VMS[upgrade.UNINSTALL_VM]}",
                "stop",
                "start",
                "delete",
                "vm-gone",
                "delete-workspace",
            ],
        )

    async def test_verify_needs_the_seed(self):
        with self.assertRaisesRegex(ValueError, "porter_upgrade_seed"):
            await upgrade.test_upgrade_clears_legacy_overrides(True)

    async def test_verify_requires_the_full_id_from_its_seed_run(self):
        # Even an identical name, test identity and application cannot identify this run's workspace.
        self.seed()
        for expected_id in ("", WORKSPACE[-4:], "99999999" + WORKSPACE[8:]):
            with self.subTest(expected_id=expected_id), patch.dict(os.environ, PORTER_SEED_WORKSPACE_ID=expected_id):
                with self.assertRaisesRegex(ValueError, "PORTER_SEED_WORKSPACE_ID"):
                    await upgrade.test_upgrade_clears_legacy_overrides(True)
                self.owner_token.assert_not_awaited()
                self.disable_and_delete.assert_not_awaited()
                self.assertEqual(self.events, [])

    async def test_verify_checks_the_template_application_and_last_user(self):
        # The display name of a workspace is not unique, and the clean-up of the verify case deletes its workspace.
        for name, fields in OTHER_WORKSPACES.items():
            with self.subTest(workspace=name):
                self.seed(**fields)
                with self.assertRaisesRegex(ValueError, f"made no change to workspace {WORKSPACE}"):
                    await upgrade.test_upgrade_clears_legacy_overrides(True)
                self.owner_token.assert_not_awaited()
                self.disable_and_delete.assert_not_awaited()
                self.assertEqual(self.events, [])

    async def test_verify_makes_no_change_when_the_admin_token_does_not_show_the_test_identity(self):
        # A token without the oid claim must not be equal to a workspace without a user.
        self.admin = admin_token({"roles": ["TREAdmin"]})
        self.seed(user={})
        with self.assertRaisesRegex(ValueError, f"no oid claim.*made no change to workspace {WORKSPACE}"):
            await upgrade.test_upgrade_clears_legacy_overrides(True)
        self.owner_token.assert_not_awaited()
        self.disable_and_delete.assert_not_awaited()
        self.assertEqual(self.events, [])

    async def test_an_action_without_the_upgrade_message_fails_the_case(self):
        self.seed()
        for result in (("action_succeeded", False), ("action_failed", False)):
            with self.subTest(result=result):
                self.events.clear()
                self.enterContext(patch.object(upgrade, "send_action", AsyncMock(return_value=result)))
                with self.assertRaises(AssertionError):
                    await upgrade.test_upgrade_clears_legacy_overrides(True)
                self.assertFalse([e for e in self.events if e.startswith("upgrade")])
                self.assertEqual(self.events[-1], "delete-workspace")

    async def test_an_uninstall_that_passes_with_overrides_fails_the_case(self):
        self.seed()
        self.enterContext(patch.object(upgrade, "send_delete", AsyncMock(return_value=("deleted", False))))
        with self.assertRaises(AssertionError):
            await upgrade.test_upgrade_clears_legacy_overrides(True)
        self.assertFalse([e for e in self.events if e.startswith("upgrade")])
        self.assertEqual(self.events[-1], "delete-workspace")

    async def test_upgrade_required_message_can_be_in_the_operation_or_a_step(self):
        for message, steps in ((BLOCKED, ""), ("Failed", BLOCKED)):
            with patch.object(upgrade, "check_deployment", AsyncMock(return_value=("action_failed", message, steps))):
                self.assertEqual(await upgrade.finished(None, "/operation", "token"), ("action_failed", True))

    async def test_failed_workspace_disable_fails_verification_even_after_recovery_deletes_it(self):
        self.seed()
        requests = []

        def handle(request):
            requests.append((request.method, request.url.path))
            if request.method == "GET" and request.url.path == f"/api{PATH}":
                return Response(200, json={"workspace": {"isEnabled": False}})
            phase = "disable" if request.method == "PATCH" or request.url.path.endswith("/disable") else "delete"
            state = "updating_failed" if phase == "disable" else "deleted"
            return Response(
                202 if request.method == "PATCH" else 200,
                headers={"Location": f"/api/operations/{phase}"},
                json={"operation": {"resourceId": WORKSPACE, "status": state, "message": "", "steps": []}},
            )

        with (
            patch.object(helpers.config, "TRE_URL", "https://tre.example.test"),
            patch.object(upgrade, "disable_and_delete_resource", resource.disable_and_delete_resource),
            patch.object(resource, "AsyncClient", side_effect=lambda **_: AsyncClient(transport=MockTransport(handle))),
            self.assertRaisesRegex(AssertionError, "disable operation failed"),
        ):
            await upgrade.test_upgrade_clears_legacy_overrides(True)
        self.assertEqual(
            requests,
            [
                ("PATCH", f"/api{PATH}"),
                ("GET", "/api/operations/disable"),
                ("GET", f"/api{PATH}"),
                ("DELETE", f"/api{PATH}"),
                ("GET", "/api/operations/delete"),
            ],
        )


# Exercise pytest's actual assertion rewriting, output capture and XML reporting against the mocked E2E cases.
REPORT_CASES = """
import os
from unittest.mock import AsyncMock, patch
import pytest
from e2e_tests.unit_tests import test_airlock_upgrade as airlock, test_porter_upgrade as porter

@pytest.mark.parametrize("case, seed", [
    (airlock.UpgradeFlowTests, airlock.upgrade.test_seed_legacy_airlock_workspace),
    (porter.PorterUpgradeTests, porter.upgrade.test_seed_resources_with_legacy_overrides),
])
async def test_seed(request, case, seed):
    mocks = case()
    mocks.setUp()
    try:
        await seed(True, request)
    finally:
        mocks.doCleanups()

@pytest.mark.parametrize("operation, state", [("send_action", "action_failed"), ("send_delete", "deleting_failed")])
async def test_failure(operation, state):
    mocks = porter.PorterUpgradeTests()
    mocks.setUp()
    try:
        mocks.seed()
        details = os.environ["UNEXPECTED_PORTER_OUTPUT"]
        result = AsyncMock(return_value=(state, details, details))
        with patch.object(porter.upgrade, "check_deployment", result):
            failure = await porter.upgrade.finished(None, "/operation", "token")
        with patch.object(porter.upgrade, operation, AsyncMock(return_value=failure)):
            await porter.upgrade.test_upgrade_clears_legacy_overrides(True)
    finally:
        mocks.doCleanups()
"""


class UpgradeReportTests(unittest.TestCase):
    def test_pytest_reports_seed_ids_and_withholds_unexpected_porter_messages(self):
        root = Path(__file__).resolve().parents[2]
        sentinel = "SIMULATED_PRIVATE_PORTER_OUTPUT"
        environment = dict(
            os.environ,
            PYTHONPATH=os.pathsep.join((str(root), str(root / "e2e_tests"))),
            PYTEST_DISABLE_PLUGIN_AUTOLOAD="1",
            UNEXPECTED_PORTER_OUTPUT=sentinel,
        )
        environment.pop("PYTEST_ADDOPTS", None)
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            (folder / "test_report.py").write_text(REPORT_CASES)
            (folder / "pytest.ini").write_text((root / "e2e_tests/pytest.ini").read_text())
            result = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "pytest",
                    "-p",
                    "pytest_asyncio.plugin",
                    "-p",
                    "pytest_timeout",
                    "--junitxml=results.xml",
                    "--tb=short",
                    "-q",
                    "test_report.py",
                ],
                cwd=folder,
                env=environment,
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
            console = result.stdout + result.stderr
            self.assertEqual(result.returncode, 1, console)
            xml = (folder / "results.xml").read_text()
            for report in (console, xml):
                self.assertIn("The stop action failed without the upgrade-required message", report)
                self.assertIn("The uninstall failed without the upgrade-required message", report)
                self.assertNotIn(sentinel, report)
            properties = {p.get("name"): p.get("value") for p in ET.fromstring(xml).iter("property")}
            for variable in ("AIRLOCK_SEED_WORKSPACE_ID", "PORTER_SEED_WORKSPACE_ID"):
                self.assertIn(f"{variable}={properties[variable]}", console)


if __name__ == "__main__":
    unittest.main()
