"""Check the file share backup probe, the Azure Backup helpers and the backup case set-up."""

from contextlib import asynccontextmanager
import json
from pathlib import Path
import re
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from httpx import AsyncClient, MockTransport, Response
from jsonschema import validate
import yaml

from api_app.services.schema_service import enrich_user_resource_template
from e2e_tests import test_backup_restore as case
from e2e_tests.resources import backup
from e2e_tests.resources import backup_probe as probe
from e2e_tests.resources import sql_lifecycle
from e2e_tests.resources.sql_probe import ArmClient

ROOT = Path(__file__).resolve().parents[2]
VAULT = "/subscriptions/sub/resourceGroups/rg-tre-ws-abcd/providers/Microsoft.RecoveryServices/vaults/arsv-tre-ws-abcd"
ACCOUNT = "/subscriptions/sub/resourceGroups/rg-tre-ws-abcd/providers/Microsoft.Storage/storageAccounts/stgwsabcd"
BACKUP_LOCK = f"{ACCOUNT}/providers/Microsoft.Authorization/locks/AzureBackupProtectionLock"
BACKUP_STATUS = "/subscriptions/sub/providers/Microsoft.RecoveryServices/locations/westeurope/backupStatus"
UNREGISTERED = {
    "containerName": "storagecontainer;Storage;rg-tre-ws-abcd;stgwsabcd",
    "registrationStatus": "NotRegistered",
    "protectionStatus": "NotProtected",
    "protectedItemsCount": 0,
}
OPERATION = f"{VAULT}/backupOperations/item-delete"
CONTAINER = f"{VAULT}/backupFabrics/Azure/protectionContainers/StorageContainer;storage;rg-tre-ws-abcd;stgwsabcd"
ITEM = f"{CONTAINER}/protectedItems/AzureFileShare;x"
PROBE_ID = "0123456789abcdef0123456789abcdef"
WORKSPACE = "00000000-0000-0000-0000-00000000abcd"
# The names of the group, the vault and the account have only the last four characters of the workspace ID.
OTHER_WORKSPACE = "11111111-1111-1111-1111-11111111abcd"
CONFIG = f"{VAULT}/backupconfig/vaultconfig"
# The error code of the HTTP 400 that Azure gives for each change while soft delete stays on.
REFUSALS = {
    CONFIG: "BMSUserErrorDisablingSoftDeleteStateNotAllowed",
    CONTAINER: "BMSUserErrorContainerHasDatasources",
    VAULT: "BMSUserErrorVaultDeletionNotAllowed",
}
ERROR_TEXT = "The message text of an Azure error"


def result(evidence, state="Succeeded", code=0, output=None):
    return {
        "properties": {
            "provisioningState": "Succeeded",
            "instanceView": {
                "executionState": state,
                "exitCode": code,
                "output": output if output is not None else "BACKUP_PROBE_RESULT=" + json.dumps(evidence),
            },
        }
    }


class ProbeTests(unittest.TestCase):
    def test_the_custom_job_gives_the_lifecycle_cases_one_deadline_from_the_job_start(self):
        # One selection can run more than one lifecycle case in the same 300-minute job.
        jobs = yaml.safe_load((ROOT / ".github/workflows/deploy_tre_reusable.yml").read_text())["jobs"]
        steps = jobs["e2e_tests_custom"]["steps"]
        reserve = next(s for s in steps if "LIFECYCLE_VALIDATION_DEADLINE" in s.get("run", ""))
        run = next(s for s in steps if s["name"] == "Run E2E Tests")
        self.assertEqual(steps.index(reserve), 0)
        self.assertIn("270 * 60", reserve["run"])
        for variable in (
            "BACKUP_VALIDATION_DEADLINE",
            "AIRLOCK_MIGRATION_VALIDATION_DEADLINE",
            "AIRLOCK_UPGRADE_VALIDATION_DEADLINE",
            "PORTER_UPGRADE_VALIDATION_DEADLINE",
            "SQL_VALIDATION_DEADLINE",
            "MYSQL_VALIDATION_DEADLINE",
            "GITEA_VALIDATION_DEADLINE",
            "HEALTH_VALIDATION_DEADLINE",
            "CYCLECLOUD_VALIDATION_DEADLINE",
            "OHDSI_VALIDATION_DEADLINE",
        ):
            self.assertIn(f"{variable}=${{{{ env.LIFECYCLE_VALIDATION_DEADLINE }}}}", run["with"]["COMMAND"])

    def test_access_needs_a_denied_request_and_data_phases_need_the_expected_file(self):
        access = probe.expected_result("access", PROBE_ID)
        self.assertEqual(access["unassigned"], 403)
        self.assertTrue(probe.probe_result(result(access), "access", PROBE_ID))
        with self.assertRaises(AssertionError):
            probe.probe_result(result({**access, "unassigned": 200}), "access", PROBE_ID)
        for phase in ("write", "change", "read"):
            evidence = probe.expected_result(phase, PROBE_ID)
            with self.subTest(phase=phase):
                self.assertTrue(probe.probe_result(result(evidence), phase, PROBE_ID))
                for change in ({"matches": False}, {"private_dns": False}):
                    with self.assertRaises(AssertionError):
                        probe.probe_result(result({**evidence, **change}), phase, PROBE_ID)

    def test_running_command_is_not_a_pass_and_failure_names_the_stage(self):
        running = result({})
        running["properties"]["instanceView"] = {}
        self.assertFalse(probe.probe_result(running, "write", PROBE_ID))
        failed = result({}, state="Failed", code=1, output="BACKUP_PROBE_FAILED=file-role\n")
        with self.assertRaisesRegex(AssertionError, "stage=file-role"):
            probe.probe_result(failed, "write", PROBE_ID)

    def test_script_accepts_the_names_that_the_case_builds(self):
        found = re.findall(r"ValidatePattern\('([^']+)'\)\]\[string\]\$(\w+)", probe.SCRIPT.read_text())
        patterns = {name: pattern for pattern, name in found}
        self.assertRegex(backup.names("0123-abcd", "tre")["account"], patterns["Account"])
        self.assertRegex(backup.SHARE, patterns["Share"])
        self.assertRegex(PROBE_ID, patterns["ProbeId"])

    def test_names_follow_the_base_workspace(self):
        self.assertEqual(
            backup.names("00000000-0000-0000-0000-00000000abcd", "tre"),
            {"group": "rg-tre-ws-abcd", "vault": "arsv-tre-ws-abcd", "account": "stgwsabcd"},
        )
        locals_tf = (ROOT / "templates/workspaces/base/terraform/locals.tf").read_text()
        self.assertIn('shared_storage_name       = "vm-shared-storage"', locals_tf)

    def test_vm_payload_matches_the_enriched_api_schema(self):
        schema = json.loads(
            (
                ROOT
                / "templates/workspace_services/guacamole/user_resources/guacamole-azure-windowsvm/template_schema.json"
            ).read_text()
        )
        validate(
            case.VM_PAYLOAD["properties"], enrich_user_resource_template(SimpleNamespace(model_dump=lambda **_: schema))
        )


class FakeResponse:
    def __init__(self, status_code, body=None, headers=None):
        self.status_code = status_code
        self._body = body or {}
        self.headers = headers or {}
        self.text = ""

    def json(self):
        return self._body


def fake_arm(post=None, get=None, request=None):
    credential = SimpleNamespace(get_token=lambda scope: SimpleNamespace(token="token"))
    client = SimpleNamespace(post=AsyncMock(return_value=post), get=AsyncMock(side_effect=get or []))
    return SimpleNamespace(client=client, credential=credential, request=AsyncMock(side_effect=request))


class AzureBackupTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        sleep = patch.object(backup.asyncio, "sleep", AsyncMock())
        sleep.start()
        self.addCleanup(sleep.stop)

    async def test_a_request_returns_the_job_that_azure_backup_starts(self):
        arm = fake_arm(
            post=FakeResponse(202, headers={"Azure-AsyncOperation": f"{backup.ARM}{OPERATION}"}),
            get=[
                FakeResponse(200, {"status": "InProgress"}),
                FakeResponse(200, {"status": "Succeeded", "properties": {"jobId": "job-1"}}),
            ],
        )
        self.assertEqual(await backup.start_job(arm, f"{ITEM}/backup", {}), "job-1")
        self.assertEqual(arm.client.post.await_args.kwargs["params"], {"api-version": backup.BACKUP_API})

    async def test_a_request_that_starts_no_job_fails(self):
        for post, get in (
            (FakeResponse(400), []),
            (
                FakeResponse(202, headers={"Location": f"{backup.ARM}{OPERATION}"}),
                [FakeResponse(200, {"status": "Failed"})],
            ),
        ):
            with self.subTest(status=post.status_code), self.assertRaises((RuntimeError, AssertionError)):
                await backup.start_job(fake_arm(post=post, get=get), f"{ITEM}/backup", {})

    async def test_a_polling_url_outside_arm_does_not_receive_a_token(self):
        arm = fake_arm()
        with self.assertRaisesRegex(RuntimeError, "operation URL"):
            await backup.wait_for_operation(arm, Response(202, headers={"Location": "https://other.example/operation"}))
        arm.client.get.assert_not_awaited()

    async def test_only_a_completed_job_passes(self):
        def job(state):
            return {"properties": {"status": state}}

        arm = fake_arm(request=[job("InProgress"), job("Completed")])
        await backup.wait_for_job(arm, VAULT, "job-1")
        self.assertEqual(arm.request.await_count, 2)
        for state in ("Failed", "CompletedWithWarnings", "Cancelled"):
            with self.subTest(state=state), self.assertRaisesRegex(AssertionError, state):
                await backup.wait_for_job(fake_arm(request=[job(state)]), VAULT, "job-1")

    async def test_the_protected_item_is_the_shared_file_share(self):
        # Azure Backup returns IDs that start with /Subscriptions/.
        items = {
            "value": [
                {"id": "/Subscriptions/sub/other", "properties": {"friendlyName": "other"}},
                {
                    "id": "/Subscriptions/" + ITEM.removeprefix("/subscriptions/"),
                    "properties": {"friendlyName": backup.SHARE},
                },
            ]
        }
        self.assertEqual((await backup.protected_share(fake_arm(request=[items]), VAULT))["id"], ITEM)
        with self.assertRaises(AssertionError):
            await backup.protected_share(fake_arm(request=[{"value": []}]), VAULT)

    async def test_a_restore_puts_one_file_back_in_its_original_place(self):
        with (
            patch.object(backup, "start_job", AsyncMock(return_value="job-2")) as start,
            patch.object(backup, "wait_for_job", AsyncMock()) as wait,
        ):
            await backup.restore_file(MagicMock(), VAULT, ITEM, "point-1", "/account", "e2e.txt")
        path, body = start.await_args.args[1:]
        self.assertEqual(path, f"{ITEM}/recoveryPoints/point-1/restore")
        self.assertEqual(body["properties"]["recoveryType"], "OriginalLocation")
        self.assertEqual(body["properties"]["restoreFilePaths"], [{"path": "e2e.txt", "fileSpecType": "File"}])
        wait.assert_awaited_once_with(unittest.mock.ANY, VAULT, "job-2")

    def retained_backup_requests(
        self, group, soft_delete, refused=(), owners=None, statuses=None, errors=None, replies=None
    ):
        """Run the real ARM client with a local transport. Override individual responses by method and path."""
        calls = []
        self.requests = []
        owners = owners or {}
        errors = errors or {}
        replies = replies or {}
        statuses = {resource: list(codes) for resource, codes in (statuses or {}).items()}
        locks = {
            lock_id: {"id": lock_id.lower(), "properties": {"level": "CanNotDelete"}}
            for lock_id in (
                BACKUP_LOCK,
                f"{ACCOUNT}/providers/Microsoft.Authorization/locks/OperationsHold",
                f"{group}/providers/Microsoft.Authorization/locks/OperationsHold",
            )
        }

        def handle(request):
            method, resource_id = request.method, request.url.path
            self.requests.append(request)
            calls.append((method, resource_id))
            if replies.get((method, resource_id)):
                return replies[method, resource_id].pop(0)
            if (method, resource_id) == ("POST", BACKUP_STATUS):
                return Response(200, json=UNREGISTERED)
            if method == "GET":
                if resource_id == OPERATION:
                    return Response(200, json={"status": "Succeeded"})
                if resource_id == CONFIG:
                    return Response(200, json={"properties": {"softDeleteFeatureState": soft_delete}})
                if resource_id.endswith("/locks"):
                    return Response(200, json={"value": list(locks.values())})
                if resource_id in locks:
                    return Response(200, json=locks[resource_id])
                if resource_id.endswith("/backupProtectedItems"):
                    item = {"id": "/Subscriptions/" + ITEM.removeprefix("/subscriptions/"), "properties": {}}
                    return Response(200, json={"value": [item]})
                if resource_id == ITEM and soft_delete == "Enabled":
                    return Response(
                        200,
                        json={
                            "properties": {
                                "isScheduledForDeferredDelete": True,
                                "deferredDeleteTimeInUTC": "2030-04-12T00:00:00Z",
                            }
                        },
                    )
                if ("DELETE", resource_id) in calls:
                    return Response(404, json={"error": {"code": "ResourceNotFound"}})
                if resource_id == CONTAINER:
                    return Response(
                        200,
                        json={
                            "id": CONTAINER.lower(),
                            "properties": {"registrationStatus": "Registered", "sourceResourceId": ACCOUNT.lower()},
                        },
                    )
                owner = owners.get(resource_id, WORKSPACE)
                resource = {"tags": {"tre_workspace_id": owner}} if owner else {}
                if resource_id == ACCOUNT:
                    resource["location"] = "westeurope"
                return Response(200, json=resource)
            if statuses.get(resource_id):
                return Response(statuses[resource_id].pop(0))
            if resource_id in errors:
                body = errors[resource_id]
                return Response(400) if body is None else Response(400, json=body)
            if resource_id in refused or (resource_id == CONFIG and soft_delete == "Enabled"):
                return Response(400, json={"error": {"code": REFUSALS[resource_id], "message": ERROR_TEXT}})
            if resource_id == ITEM:
                return Response(
                    202, headers={"Azure-AsyncOperation": f"{backup.ARM}{OPERATION}?api-version={backup.BACKUP_API}"}
                )
            return Response(204)

        client = AsyncClient(transport=MockTransport(handle))
        self.addAsyncCleanup(client.aclose)
        credential = SimpleNamespace(get_token=lambda scope: SimpleNamespace(token="token"))
        return calls, ArmClient(client, credential)

    async def test_the_retained_vault_is_removed_with_soft_delete_off_first(self):
        group = "/subscriptions/sub/resourceGroups/rg-tre-ws-abcd"
        calls, arm = self.retained_backup_requests(group, "Disabled")

        await backup.remove_retained_backup(arm, WORKSPACE, group, VAULT, ACCOUNT)
        deletes = [resource for method, resource in calls if method == "DELETE"]
        # Verify resource and container ownership before the first change.
        self.assertEqual(calls[:4], [("GET", group), ("GET", VAULT), ("GET", ACCOUNT), ("GET", CONTAINER)])
        change = self.requests[calls.index(("PATCH", CONFIG))]
        self.assertEqual(change.url.params["api-version"], backup.BACKUP_API)
        self.assertEqual(json.loads(change.content), {"properties": {"softDeleteFeatureState": "Disabled"}})
        self.assertEqual(
            deletes,
            [
                ITEM,
                CONTAINER,
                VAULT,
                BACKUP_LOCK,
                group,
            ],
        )

    async def test_a_vault_with_soft_delete_is_removed_when_azure_allows_it(self):
        # The workspace delete removed such a vault after it unregistered the container.
        group = "/subscriptions/sub/resourceGroups/rg-tre-ws-abcd"
        calls, arm = self.retained_backup_requests(group, "Enabled")

        await backup.remove_retained_backup(arm, WORKSPACE, group, VAULT, ACCOUNT)
        deletes = [resource for method, resource in calls if method == "DELETE"]
        self.assertEqual(
            deletes,
            [
                ITEM,
                CONTAINER,
                VAULT,
                BACKUP_LOCK,
                group,
            ],
        )

    async def test_a_failed_install_can_leave_a_registration_without_a_protected_share(self):
        group = "/subscriptions/sub/resourceGroups/rg-tre-ws-abcd"
        for soft_delete in ("Enabled", "Disabled"):
            with self.subTest(soft_delete=soft_delete):
                replies = {("GET", f"{VAULT}/backupProtectedItems"): [Response(200, json={"value": []})]}
                calls, arm = self.retained_backup_requests(group, soft_delete, replies=replies)
                await backup.remove_retained_backup(arm, WORKSPACE, group, VAULT, ACCOUNT)
                self.assertEqual(
                    [r for method, r in calls if method == "DELETE"], [CONTAINER, VAULT, BACKUP_LOCK, group]
                )
                self.assertEqual(calls[calls.index(("DELETE", CONTAINER)) + 1], ("GET", CONTAINER))

    async def test_a_missing_registration_without_items_needs_no_unregister(self):
        group = "/subscriptions/sub/resourceGroups/rg-tre-ws-abcd"
        replies = {
            ("GET", CONTAINER): [Response(404)],
            ("GET", f"{VAULT}/backupProtectedItems"): [Response(200, json={"value": []})],
        }
        calls, arm = self.retained_backup_requests(group, "Enabled", replies=replies)
        await backup.remove_retained_backup(arm, WORKSPACE, group, VAULT, ACCOUNT)
        self.assertLess(calls.index(("POST", BACKUP_STATUS)), calls.index(("PATCH", CONFIG)))
        self.assertNotIn(("DELETE", CONTAINER), calls)
        self.assertIn(("DELETE", group), calls)

    async def test_a_missing_vault_requires_an_independent_registration_check_before_unlocking(self):
        group = "/subscriptions/sub/resourceGroups/rg-tre-ws-abcd"
        replies = {("GET", VAULT): [Response(404)]}
        calls, arm = self.retained_backup_requests(group, "Enabled", replies=replies)
        await backup.remove_retained_backup(arm, WORKSPACE, group, VAULT, ACCOUNT)
        check = calls.index(("POST", BACKUP_STATUS))
        self.assertEqual(self.requests[check].url.params["api-version"], backup.BACKUP_API)
        self.assertEqual(
            json.loads(self.requests[check].content),
            {"resourceType": "AzureFileShare", "resourceId": ACCOUNT, "poLogicalName": "vm-shared-storage"},
        )
        self.assertEqual(
            [call for call in calls[check:] if call[0] == "DELETE"], [("DELETE", BACKUP_LOCK), ("DELETE", group)]
        )

    async def test_another_vault_stops_cleanup_even_without_a_lock(self):
        group = "/subscriptions/sub/resourceGroups/rg-tre-ws-abcd"
        other = UNREGISTERED | {"registrationStatus": "Registered", "vaultId": f"{VAULT}-other"}
        for missing in (VAULT, CONTAINER):
            for locked in (True, False):
                with self.subTest(missing=missing, locked=locked):
                    replies = {
                        ("GET", missing): [Response(404)],
                        ("GET", f"{VAULT}/backupProtectedItems"): [Response(200, json={"value": []})],
                        ("POST", BACKUP_STATUS): [Response(200, json=other)],
                    }
                    if not locked:
                        replies["GET", BACKUP_LOCK] = [Response(404)]
                    calls, arm = self.retained_backup_requests(group, "Enabled", replies=replies)
                    with self.assertRaisesRegex(RuntimeError, "unregistered"):
                        await backup.remove_retained_backup(arm, WORKSPACE, group, VAULT, ACCOUNT)
                    self.assertEqual([call for call in calls if call[0] != "GET"], [("POST", BACKUP_STATUS)])

    async def test_unknown_or_conflicting_regional_status_stops_cleanup(self):
        group = "/subscriptions/sub/resourceGroups/rg-tre-ws-abcd"
        for response in (
            Response(403),
            Response(200, json=[]),
            Response(200, json={key: value for key, value in UNREGISTERED.items() if key != "protectedItemsCount"}),
            Response(200, json=UNREGISTERED | {"protectedItemsCount": False}),
            Response(200, json=UNREGISTERED | {"protectedItemsCount": 1}),
            Response(200, json=UNREGISTERED | {"containerName": "storagecontainer;Storage;other;stgwsabcd"}),
            Response(200, json=UNREGISTERED | {"vaultId": f"{VAULT}-other"}),
            Response(200, json=UNREGISTERED | {"registrationStatus": "Registered"}),
            Response(200, json=UNREGISTERED | {"protectionStatus": "Protected"}),
            Response(200, json=UNREGISTERED | {"errorCode": "ServiceUnavailable"}),
            Response(200, json=UNREGISTERED | {"acquireStorageAccountLock": "Acquire"}),
        ):
            with self.subTest(code=response.status_code, body=response.content):
                replies = {("GET", VAULT): [Response(404)], ("POST", BACKUP_STATUS): [response]}
                calls, arm = self.retained_backup_requests(group, "Enabled", replies=replies)
                with self.assertRaises(RuntimeError):
                    await backup.remove_retained_backup(arm, WORKSPACE, group, VAULT, ACCOUNT)
                self.assertEqual([call for call in calls if call[0] != "GET"], [("POST", BACKUP_STATUS)])

    async def test_a_missing_account_region_stops_cleanup_when_the_vault_is_gone(self):
        group = "/subscriptions/sub/resourceGroups/rg-tre-ws-abcd"
        account = {"tags": {"tre_workspace_id": WORKSPACE}}
        replies = {("GET", VAULT): [Response(404)], ("GET", ACCOUNT): [Response(200, json=account)]}
        calls, arm = self.retained_backup_requests(group, "Enabled", replies=replies)
        with self.assertRaisesRegex(RuntimeError, "account region"):
            await backup.remove_retained_backup(arm, WORKSPACE, group, VAULT, ACCOUNT)
        self.assertEqual({method for method, _ in calls}, {"GET"})

    async def test_an_already_unregistered_account_can_have_a_deferred_item(self):
        group = "/subscriptions/sub/resourceGroups/rg-tre-ws-abcd"
        item = {"id": ITEM, "properties": {"isScheduledForDeferredDelete": True}}
        replies = {
            ("GET", CONTAINER): [Response(404)],
            ("GET", f"{VAULT}/backupProtectedItems"): [Response(200, json={"value": [item]})],
        }
        calls, arm = self.retained_backup_requests(group, "Enabled", refused=(VAULT,), replies=replies)
        await backup.remove_retained_backup(arm, WORKSPACE, group, VAULT, ACCOUNT)
        self.assertNotIn(("DELETE", ITEM), calls)
        self.assertNotIn(("DELETE", CONTAINER), calls)
        self.assertEqual(json.loads(self.requests[-1].content)["properties"]["tags"]["e2e_delete_after"], "2030-04-13")

    async def test_an_unverified_registration_stops_before_any_change(self):
        group = "/subscriptions/sub/resourceGroups/rg-tre-ws-abcd"

        def registration(identifier=CONTAINER, status="Registered", source=ACCOUNT):
            properties = {"registrationStatus": status, "sourceResourceId": source}
            return Response(200, json={"id": identifier, "properties": properties})

        for response in (
            Response(403),
            Response(404),  # The vault still lists an active protected share.
            registration(source=None),
            registration(status="Registering"),
            registration(source=f"{ACCOUNT}-other"),
            registration(identifier=f"{CONTAINER}-other"),
        ):
            with self.subTest(registration=response.content):
                replies = {("GET", CONTAINER): [response]}
                calls, arm = self.retained_backup_requests(group, "Enabled", replies=replies)
                with self.assertRaises(RuntimeError):
                    await backup.remove_retained_backup(arm, WORKSPACE, group, VAULT, ACCOUNT)
                self.assertEqual({method for method, _ in calls}, {"GET"})

    async def test_a_vault_that_keeps_soft_delete_stays_with_a_delete_date(self):
        # Azure can refuse to delete a vault with soft-deleted data.
        # Azure refuses each of the three changes with HTTP 400 and the error code of that change.
        group = "/subscriptions/sub/resourceGroups/rg-tre-ws-abcd"
        calls, arm = self.retained_backup_requests(group, "Enabled", refused=(CONTAINER, VAULT))

        with self.assertLogs(backup.LOGGER, "WARNING") as logs:
            await backup.remove_retained_backup(arm, WORKSPACE, group, VAULT, ACCOUNT)
        deletes = [resource for method, resource in calls if method == "DELETE"]
        self.assertEqual(deletes, [ITEM, CONTAINER, VAULT, BACKUP_LOCK, ACCOUNT])
        self.assertEqual(calls[-1], ("PATCH", f"{group}/providers/Microsoft.Resources/tags/default"))
        tags = json.loads(self.requests[-1].content)["properties"]["tags"]
        self.assertEqual(tags["e2e_delete_after"], "2030-04-13")
        # The log shows the error code of each refusal, and not the message text of Azure.
        refusals = [message for message in logs.output if "Azure refused" in message]
        self.assertEqual(len(refusals), 3)
        for message, resource in zip(refusals, (CONFIG, CONTAINER, VAULT)):
            self.assertRegex(message, f"{re.escape(resource)} with HTTP 400 and the error code {REFUSALS[resource]}$")
        self.assertNotIn(ERROR_TEXT, "\n".join(logs.output))

    async def test_failed_item_deletion_stops_before_unregister_and_storage_cleanup(self):
        group = "/subscriptions/sub/resourceGroups/rg-tre-ws-abcd"
        for state in ("Failed", "Canceled"):
            with self.subTest(state=state):
                replies = {
                    ("GET", OPERATION): [
                        Response(200, json={"status": "InProgress"}),
                        Response(200, json={"status": state, "error": {"message": ERROR_TEXT}}),
                    ]
                }
                calls, arm = self.retained_backup_requests(
                    group, "Enabled", refused=(CONTAINER, VAULT), replies=replies
                )
                with self.assertRaisesRegex(RuntimeError, "operation did not succeed") as caught:
                    await backup.remove_retained_backup(arm, WORKSPACE, group, VAULT, ACCOUNT)
                self.assertNotIn(ERROR_TEXT, str(caught.exception))
                self.assertEqual(calls[-3:], [("DELETE", ITEM), ("GET", OPERATION), ("GET", OPERATION)])
                self.assert_the_kept_vault_steps_did_not_run(calls, group)

    async def test_confirm_all_item_expiries_and_storage_deletion_before_tagging(self):
        group = "/subscriptions/sub/resourceGroups/rg-tre-ws-abcd"
        other = f"{ITEM}-other"
        later = {"isScheduledForDeferredDelete": True, "deferredDeleteTimeInUTC": "2030-05-31T23:30:00-01:00"}
        stopped = {"protectionState": "ProtectionStopped", "isScheduledForDeferredDelete": False}
        replies = {
            ("GET", f"{VAULT}/backupProtectedItems"): [
                Response(200, json={"value": [{"id": other, "properties": later}, {"id": ITEM, "properties": stopped}]})
            ],
            ("GET", other): [Response(200, json={"properties": later})],
            ("DELETE", ITEM): [Response(202, headers={"Location": f"{backup.ARM}{OPERATION}"})],
            ("GET", OPERATION): [Response(202), Response(204)],
            ("GET", ITEM): [Response(200, json={"properties": stopped})],
            ("GET", ACCOUNT): [
                Response(200, json={"tags": {"tre_workspace_id": WORKSPACE}}),
                Response(200, json={"properties": {"provisioningState": "Deleting"}}),
            ],
        }
        calls, arm = self.retained_backup_requests(group, "Enabled", refused=(CONTAINER, VAULT), replies=replies)
        await backup.remove_retained_backup(arm, WORKSPACE, group, VAULT, ACCOUNT)
        self.assertNotIn(("DELETE", other), calls)
        self.assertEqual(calls.count(("DELETE", CONTAINER)), 1)
        self.assertEqual(
            calls[calls.index(("DELETE", ITEM)) + 1 : calls.index(("DELETE", CONTAINER))],
            [("GET", OPERATION), ("GET", OPERATION), ("GET", ITEM), ("GET", ITEM)],
        )
        self.assertEqual(calls[-4:-1], [("DELETE", ACCOUNT), ("GET", ACCOUNT), ("GET", ACCOUNT)])
        tags = json.loads(self.requests[-1].content)["properties"]["tags"]
        self.assertEqual(tags["e2e_delete_after"], "2030-06-02")

    async def test_a_vault_refusal_needs_a_verified_deferred_deletion_and_expiry(self):
        group = "/subscriptions/sub/resourceGroups/rg-tre-ws-abcd"
        for item in (Response(404), Response(200, json={"properties": {"isScheduledForDeferredDelete": True}})):
            with self.subTest(code=item.status_code):
                calls, arm = self.retained_backup_requests(
                    group, "Enabled", refused=(CONTAINER, VAULT), replies={("GET", ITEM): [item]}
                )
                with self.assertRaisesRegex(RuntimeError, "deferred deletion"):
                    await backup.remove_retained_backup(arm, WORKSPACE, group, VAULT, ACCOUNT)
                self.assertNotIn(("DELETE", BACKUP_LOCK), calls)
                self.assert_the_kept_vault_steps_did_not_run(calls, group)

    async def test_an_operator_lock_blocks_cleanup_and_is_not_removed(self):
        group = "/subscriptions/sub/resourceGroups/rg-tre-ws-abcd"
        for refused, target in (((), group), ((CONTAINER, VAULT), ACCOUNT)):
            with self.subTest(target=target):
                calls, arm = self.retained_backup_requests(
                    group, "Enabled", refused=refused, replies={("DELETE", target): [Response(409)]}
                )
                with self.assertRaisesRegex(RuntimeError, "HTTP 409"):
                    await backup.remove_retained_backup(arm, WORKSPACE, group, VAULT, ACCOUNT)
                self.assertEqual([r for method, r in calls if method == "DELETE" and "/locks/" in r], [BACKUP_LOCK])
                self.assertEqual(calls[-1], ("DELETE", target))

    async def test_a_different_lock_id_or_level_stops_cleanup(self):
        group = "/subscriptions/sub/resourceGroups/rg-tre-ws-abcd"
        for lock_id, level in ((BACKUP_LOCK, "ReadOnly"), (BACKUP_LOCK + "-operator", "CanNotDelete")):
            with self.subTest(lock_id=lock_id, level=level):
                lock = {"id": lock_id, "properties": {"level": level}}
                replies = {("GET", BACKUP_LOCK): [Response(200, json=lock)]}
                calls, arm = self.retained_backup_requests(
                    group, "Enabled", refused=(CONTAINER, VAULT), replies=replies
                )
                with self.assertRaisesRegex(RuntimeError, "Unexpected lock"):
                    await backup.remove_retained_backup(arm, WORKSPACE, group, VAULT, ACCOUNT)
                self.assertEqual(calls[-1], ("GET", BACKUP_LOCK))

    async def test_incomplete_or_unexpected_item_lists_stop_cleanup_before_deletion(self):
        group = "/subscriptions/sub/resourceGroups/rg-tre-ws-abcd"
        for items in (
            {"value": [], "nextLink": f"{backup.ARM}{VAULT}/backupProtectedItems?skip=2"},
            {"value": [{"id": ITEM.replace(VAULT, f"{VAULT}-other"), "properties": {}}]},
            {"value": [{"id": ITEM.replace(CONTAINER, f"{CONTAINER}-other"), "properties": {}}]},
        ):
            with self.subTest(items=items):
                replies = {("GET", f"{VAULT}/backupProtectedItems"): [Response(200, json=items)]}
                calls, arm = self.retained_backup_requests(group, "Enabled", replies=replies)
                with self.assertRaises(RuntimeError):
                    await backup.remove_retained_backup(arm, WORKSPACE, group, VAULT, ACCOUNT)
                self.assertFalse(any(method == "DELETE" for method, _ in calls))

    async def test_a_blocked_item_or_account_delete_cannot_report_cleanup(self):
        group = "/subscriptions/sub/resourceGroups/rg-tre-ws-abcd"
        for blocked, states in (
            (ITEM, [{"properties": {"protectionState": "ProtectionStopped"}}]),
            (ACCOUNT, [{"tags": {"tre_workspace_id": WORKSPACE}}, {"properties": {"provisioningState": "Deleting"}}]),
        ):
            with self.subTest(blocked=blocked):
                replies = {("GET", blocked): [Response(200, json=state) for state in states]}
                calls, arm = self.retained_backup_requests(
                    group, "Enabled", refused=(CONTAINER, VAULT), replies=replies
                )
                # The first sleep polls the operation. The next waits for the resource state to change.
                with (
                    patch.object(backup.asyncio, "sleep", AsyncMock(side_effect=[None, TimeoutError()])),
                    self.assertRaises(TimeoutError),
                ):
                    await backup.remove_retained_backup(arm, WORKSPACE, group, VAULT, ACCOUNT)
                self.assertEqual(calls[-1], ("GET", blocked))
                self.assertNotIn(("PATCH", f"{group}/providers/Microsoft.Resources/tags/default"), calls)

    def assert_the_kept_vault_steps_did_not_run(self, calls, group):
        self.assertNotIn(("DELETE", ACCOUNT), calls)
        self.assertNotIn(("PATCH", f"{group}/providers/Microsoft.Resources/tags/default"), calls)

    def assert_the_removal_stopped_at(self, calls, group, resource):
        """The change to the resource is the last call. So the lock delete and the kept vault steps did not run."""
        self.assertEqual(calls[-1], ("PATCH" if resource == CONFIG else "DELETE", resource))
        self.assertNotIn(("DELETE", BACKUP_LOCK), calls)
        self.assert_the_kept_vault_steps_did_not_run(calls, group)

    async def test_an_error_that_is_not_a_refusal_fails_the_removal(self):
        # Only HTTP 400 with the error code of a refusal shows that Azure refuses a change.
        # Another status must not look like a kept vault.
        group = "/subscriptions/sub/resourceGroups/rg-tre-ws-abcd"
        for resource in (CONFIG, CONTAINER, VAULT):
            for status in (401, 403, 409, 429, 500):
                with self.subTest(resource=resource, status=status):
                    calls, arm = self.retained_backup_requests(
                        group,
                        "Enabled",
                        refused=(CONTAINER, VAULT),
                        statuses={resource: [status] * backup.CHANGE_ATTEMPTS},
                    )
                    with self.assertRaisesRegex(RuntimeError, f"HTTP {status}"):
                        await backup.remove_retained_backup(arm, WORKSPACE, group, VAULT, ACCOUNT)
                    self.assert_the_kept_vault_steps_did_not_run(calls, group)

    async def test_an_http_400_with_another_error_code_fails_the_removal(self):
        # HTTP 400 is also the status of a request that Azure cannot read. That must not look like a kept vault.
        # The error code of one change is not a refusal of a different change.
        group = "/subscriptions/sub/resourceGroups/rg-tre-ws-abcd"
        for resource in (CONFIG, CONTAINER, VAULT):
            other_change = REFUSALS[CONTAINER if resource != CONTAINER else VAULT]
            for code in ("InvalidRequestContent", other_change):
                with self.subTest(resource=resource, code=code):
                    calls, arm = self.retained_backup_requests(
                        group,
                        "Enabled",
                        refused=(CONTAINER, VAULT),
                        errors={resource: {"error": {"code": code, "message": ERROR_TEXT}}},
                    )
                    with self.assertRaisesRegex(RuntimeError, f"HTTP 400 and the error code {code}\\.") as caught:
                        await backup.remove_retained_backup(arm, WORKSPACE, group, VAULT, ACCOUNT)
                    self.assertIn(f"Only {REFUSALS[resource]} is a refusal", str(caught.exception))
                    self.assertNotIn(ERROR_TEXT, str(caught.exception))
                    self.assert_the_removal_stopped_at(calls, group, resource)

    async def test_an_http_400_without_an_error_code_fails_the_removal(self):
        # None is a response without a body. The other bodies are JSON without an error code.
        group = "/subscriptions/sub/resourceGroups/rg-tre-ws-abcd"
        for resource in (CONFIG, CONTAINER, VAULT):
            for body in (None, {}, {"error": {"message": ERROR_TEXT}}, {"error": ERROR_TEXT}, [ERROR_TEXT]):
                with self.subTest(resource=resource, body=body):
                    calls, arm = self.retained_backup_requests(
                        group, "Enabled", refused=(CONTAINER, VAULT), errors={resource: body}
                    )
                    with self.assertRaisesRegex(RuntimeError, "HTTP 400 and no error code") as caught:
                        await backup.remove_retained_backup(arm, WORKSPACE, group, VAULT, ACCOUNT)
                    self.assertNotIn(ERROR_TEXT, str(caught.exception))
                    self.assert_the_removal_stopped_at(calls, group, resource)

    async def test_a_change_gets_new_attempts_after_throttling_or_a_server_error(self):
        group = "/subscriptions/sub/resourceGroups/rg-tre-ws-abcd"
        calls, arm = self.retained_backup_requests(group, "Enabled", statuses={VAULT: [429, 503]})

        await backup.remove_retained_backup(arm, WORKSPACE, group, VAULT, ACCOUNT)
        self.assertEqual(calls.count(("DELETE", VAULT)), 3)
        self.assertIn(("DELETE", group), calls)
        self.assert_the_kept_vault_steps_did_not_run(calls, group)

    async def test_a_vault_delete_that_does_not_end_fails_the_removal(self):
        # Azure accepted the delete, so a vault that stays is not a refusal.
        group = "/subscriptions/sub/resourceGroups/rg-tre-ws-abcd"
        calls, arm = self.retained_backup_requests(group, "Enabled")

        async def wait(arm, resource_id, api_version, minutes):
            if resource_id == VAULT:
                raise TimeoutError

        with patch.object(backup, "wait_until_gone", wait), self.assertRaises(TimeoutError):
            await backup.remove_retained_backup(arm, WORKSPACE, group, VAULT, ACCOUNT)
        self.assert_the_kept_vault_steps_did_not_run(calls, group)

    async def test_nothing_is_removed_when_the_resource_group_is_gone(self):
        arm = fake_arm(request=[None])
        group = "/subscriptions/sub/resourceGroups/rg-tre-ws-abcd"
        await backup.remove_retained_backup(arm, WORKSPACE, group, VAULT, ACCOUNT)
        self.assertEqual(arm.request.await_count, 1)

    async def test_a_resource_of_another_workspace_stops_the_removal_before_the_first_change(self):
        # A failed install can leave these names with the group of another workspace. Terraform gives the tag
        # to each resource that it creates, so a resource without the tag is not from the workspace of the case.
        group = "/subscriptions/sub/resourceGroups/rg-tre-ws-abcd"
        for resource in (group, VAULT, ACCOUNT):
            for owner in (OTHER_WORKSPACE, None):
                with self.subTest(resource=resource, owner=owner):
                    calls, arm = self.retained_backup_requests(group, "Disabled", owners={resource: owner})
                    with self.assertRaisesRegex(AssertionError, "tre_workspace_id"):
                        await backup.remove_retained_backup(arm, WORKSPACE, group, VAULT, ACCOUNT)
                    self.assertEqual({method for method, _ in calls}, {"GET"})


class KeptBackupCleanupTests(unittest.IsolatedAsyncioTestCase):
    @asynccontextmanager
    async def workspace_status(self, code):
        """Give the status of the workspace read to the clean-up, and yield the mock of the backup removal."""
        client = MagicMock()
        client.__aenter__ = AsyncMock(return_value=SimpleNamespace(get=AsyncMock(return_value=FakeResponse(code))))
        client.__aexit__ = AsyncMock(return_value=False)
        arm = MagicMock()
        arm.__aenter__ = AsyncMock(return_value="arm")
        arm.__aexit__ = AsyncMock(return_value=False)
        with (
            patch.object(case, "AsyncClient", return_value=client),
            patch.object(case, "get_admin_token", AsyncMock(return_value="token")),
            patch.object(case, "arm_client", return_value=arm),
            patch.object(case, "remove_retained_backup", AsyncMock()) as remove,
        ):
            yield remove

    async def test_the_kept_backup_is_removed_only_after_the_api_deleted_the_workspace(self):
        for code, removed in ((404, True), (200, False)):
            with self.subTest(code=code):
                async with self.workspace_status(code) as remove:
                    await case.remove_kept_backup("/workspaces/w", WORKSPACE, "/group", VAULT, ACCOUNT, True)
                if removed:
                    remove.assert_awaited_once_with("arm", WORKSPACE, "/group", VAULT, ACCOUNT)
                else:
                    remove.assert_not_awaited()

    async def test_a_failed_workspace_read_fails_the_cleanup_of_the_kept_backup(self):
        # Only HTTP 200 shows that the workspace exists. Another status must not hide a kept backup.
        for code in (401, 403, 429, 500, 503):
            with self.subTest(code=code):
                async with self.workspace_status(code) as remove:
                    with self.assertRaisesRegex(AssertionError, f"Actual: {code}"):
                        await case.remove_kept_backup("/workspaces/w", WORKSPACE, "/group", VAULT, ACCOUNT, True)
                remove.assert_not_awaited()


class BackupSetupTests(unittest.IsolatedAsyncioTestCase):
    async def test_a_case_with_workspace_settings_gets_its_own_automatic_workspace(self):
        resources = sql_lifecycle.SQLResources(False, 0)
        with (
            patch.object(sql_lifecycle.config, "TEST_WORKSPACE_APP_ID", "app"),
            patch.object(sql_lifecycle.config, "TEST_WORKSPACE_ID", "existing"),
            patch.object(
                sql_lifecycle, "create_or_get_test_workspace", AsyncMock(return_value=("/workspaces/w", "w"))
            ) as create,
            patch.object(sql_lifecycle, "get_workspace_owner_token", AsyncMock(return_value="token")),
            patch.object(sql_lifecycle, "create_or_get_test_workpace_service", AsyncMock(return_value=("/s", "s"))),
        ):
            await resources.setup(workspace_properties={"enable_backup": True})
        kwargs = create.await_args.kwargs
        self.assertEqual(kwargs["auth_type"], "Automatic")
        self.assertEqual(kwargs["pre_created_workspace_id"], "")
        self.assertEqual(kwargs["properties"], {"enable_backup": True})

    async def test_delete_now_runs_one_cleanup_and_removes_it(self):
        resources = sql_lifecycle.SQLResources(False, 0)
        first, second = AsyncMock(), AsyncMock()
        resources.own("/one", first)
        resources.own("/two", second)
        await resources.delete_now("/one")
        first.assert_awaited_once()
        second.assert_not_awaited()
        self.assertEqual([name for name, _ in resources.finalisers], ["/two"])

    async def test_a_failed_early_delete_is_not_sent_again(self):
        # The reserved cleanup reports the same failure without starting another delete.
        resources = sql_lifecycle.SQLResources(False, sql_lifecycle.asyncio.get_running_loop().time() + 60)
        failed = AsyncMock(side_effect=AssertionError("deleting_failed"))
        resources.own("/one", failed)
        with self.assertRaises(AssertionError) as caught:
            await resources.delete_now("/one")
        self.assertEqual(await resources.close(), [caught.exception])
        failed.assert_awaited_once()

    async def run_case_with_a_failed_setup(self, create, error, token_error=None):
        """Run the retain case until its set-up fails with the error, and return the clean-ups that it owns then."""
        resources = sql_lifecycle.SQLResources(False, 0)

        @asynccontextmanager
        async def lifecycle(verify, deadline_variable):
            yield resources

        with (
            patch.dict(case.os.environ, {"AZURE_ENVIRONMENT": "AzureCloud", "ARM_SUBSCRIPTION_ID": "sub"}),
            patch.object(case.config, "TRE_ID", "tre"),
            patch.object(case, "sql_lifecycle", lifecycle),
            patch.object(sql_lifecycle, "create_or_get_test_workspace", create),
            patch.object(sql_lifecycle, "get_workspace_owner_token", AsyncMock(side_effect=token_error)),
        ):
            with self.assertRaisesRegex(type(error), str(error)):
                await case.test_file_share_restore_and_workspace_delete(False, False)
        return resources.finalisers

    async def test_the_kept_backup_is_owned_before_a_failed_workspace_install(self):
        # The clean-up of a failed install deletes the workspace, and that delete keeps the backup resources.
        failed_install = AssertionError("deployment_failed")

        async def create(**kwargs):
            kwargs["accepted"]("/workspaces/w", "w-abcd")
            raise failed_install

        finalisers = await self.run_case_with_a_failed_setup(create, failed_install)
        self.assertEqual([name for name, _ in finalisers], ["retained backup"])
        group = "/subscriptions/sub/resourceGroups/rg-tre-ws-abcd"
        self.assertEqual(finalisers[0][1].args[:5], ("/workspaces/w", "w-abcd", group, VAULT, ACCOUNT))

    async def test_the_kept_backup_is_owned_before_the_owner_token_lookup(self):
        # A failed lookup after the workspace install must not leave the kept backup without its clean-up.
        async def create(**kwargs):
            kwargs["accepted"]("/workspaces/w", "w-abcd")
            return "/workspaces/w", "w-abcd"

        no_token = RuntimeError("no token")
        finalisers = await self.run_case_with_a_failed_setup(create, no_token, token_error=no_token)
        self.assertEqual([name for name, _ in finalisers], ["retained backup", "/workspaces/w"])
        group = "/subscriptions/sub/resourceGroups/rg-tre-ws-abcd"
        self.assertEqual(finalisers[0][1].args[:3], ("/workspaces/w", "w-abcd", group))

    async def test_a_last_cleanup_runs_after_the_cleanups_owned_before_it(self):
        resources = sql_lifecycle.SQLResources(False, sql_lifecycle.asyncio.get_running_loop().time() + 60)
        order = []

        def record(name):
            return AsyncMock(side_effect=lambda: order.append(name))

        resources.own("/workspace", record("/workspace"))
        resources.own_last("retained backup", record("retained backup"))
        resources.own("/vm", record("/vm"))
        self.assertEqual(await resources.close(), [])
        self.assertEqual(order, ["/vm", "/workspace", "retained backup"])


class WorkspacePayloadTests(unittest.IsolatedAsyncioTestCase):
    async def test_case_settings_replace_the_backup_default(self):
        from contextlib import asynccontextmanager

        from e2e_tests import conftest

        template = MagicMock(status_code=200)
        template.json.return_value = {"properties": {"enable_backup": {}}}

        @asynccontextmanager
        async def get_template(*args):
            yield template

        for properties, expected in ((None, False), ({"enable_backup": True}, True)):
            post = AsyncMock(return_value=("/workspaces/w", "w"))
            with (
                self.subTest(properties=properties),
                patch.object(conftest, "get_admin_token", AsyncMock(return_value="token")),
                patch.object(conftest, "get_template", get_template),
                patch.object(conftest, "post_resource", post),
                patch.object(conftest.asyncio, "sleep", AsyncMock()),
                patch.object(conftest.config, "TEST_WORKSPACE_APP_PLAN", ""),
            ):
                await conftest.create_or_get_test_workspace("Automatic", True, properties=properties)
            self.assertIs(post.await_args.args[0]["properties"]["enable_backup"], expected)
