"""Run the base workspace backup removal script against a fake Azure CLI and Terraform."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

import yaml

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "templates/workspaces/base/remove_backup.sh"
BACKUP = [
    "azurerm_backup_protected_file_share.file_share[0]",
    "azurerm_backup_container_storage_account.storage_account[0]",
    "module.backup[0].azurerm_backup_policy_file_share.file_share_policy",
    "module.backup[0].azurerm_backup_policy_vm.vm_policy",
    "module.backup[0].azurerm_recovery_services_vault.vault",
]
STORAGE = [
    "azurerm_storage_account.stg",
    "azapi_resource.shared_storage",
    "azurerm_storage_container.stgcontainer",
    "azurerm_storage_account_network_rules.stgrules",
    "terraform_data.wait_for_backup_cleanup[0]",
    "azurerm_user_assigned_identity.encryption_identity[0]",
    "azurerm_role_assignment.kv_encryption_key_user[0]",
    "azurerm_key_vault_key.encryption_key[0]",
]
WORKSPACE = "workspace-1234"
GROUP = "azurerm_resource_group.ws"
LOCK_WAIT = "terraform_data.wait_for_backup_cleanup[0]"
# The names of the vault and the storage account have only the last four characters of the workspace ID.
OTHER_WORKSPACE = "another-workspace-1234"
OTHER = [
    "azurerm_private_endpoint.stgfilepe",
    "azurerm_key_vault.kv",
    "module.network.azurerm_virtual_network.ws",
    "terraform_data.backup_registration_warm_up[0]",
]
# Azure Backup puts a delete lock on the storage account. Azure writes parts of a lock ID in lower case.
LOCK = (
    "/subscriptions/sub/resourcegroups/rg-tre-ws-1234/providers/Microsoft.Storage/storageAccounts/stgws1234"
    "/providers/Microsoft.Authorization/locks/AzureBackupProtectionLock"
)
UNREGISTERED = {
    "containerName": "storagecontainer;Storage;rg-tre-ws-1234;stgws1234",
    "registrationStatus": "NotRegistered",
    "protectionStatus": "NotProtected",
    "protectedItemsCount": 0,
}
INVALID_TYPE = "ERROR: (InvalidResourceType) The resource type could not be found for this API version."

FAKE_AZ = """import json,os,sys
args=sys.argv[1:]
with open(os.environ['CALLS'],'a') as f:f.write(json.dumps(args)+'\\n')
state=json.load(open(os.environ['AZ_STATE']))
command=' '.join(args[:3])
for prefix, error in state['lookup_errors'].items():
    if command.startswith(prefix):
        print(error,file=sys.stderr);sys.exit(1)
if command.startswith('group show'):
    print(state['group_owner']);sys.exit(0)
if command.startswith('backup vault show'):
    if state['delete_sent'] and state['read_errors']>0:
        state['read_errors']-=1;json.dump(state,open(os.environ['AZ_STATE'],'w'))
        print(state['read_error'] or '(ServiceUnavailable) The service is temporarily unavailable.',file=sys.stderr);sys.exit(1)
    if not state['vault']:print('(ResourceNotFound) The Resource was not found.',file=sys.stderr);sys.exit(1)
    if '--query' in args:print(state['vault_owner'])
    sys.exit(0)
if command.startswith('backup item list'):
    if os.environ.get('ITEM_TYPE','AzureStorage') not in args or state['item'] is None:
        print('[]');sys.exit(0)
    name='AzureFileShare;share'
    if 'AzureIaasVM' in args:name='VM;vm'
    if 'requested' in state:
        reads=state.get('reads',0)+1
        state['reads']=reads
        json.dump(state,open(os.environ['AZ_STATE'],'w'))
        if reads>int(os.environ.get('STALE_READS',0)):
            result=os.environ.get('ITEM_RESULT')
            if result=='error':sys.exit(1)
            if result=='invalid':print('null');sys.exit(0)
            if result=='empty':sys.exit(0)
            if result=='multiple':print('[] []');sys.exit(0)
            if result=='gone':print('[]');sys.exit(0)
            if result=='other':name='different-item'
            state['item']='ProtectionStopped'
            state['deferred']=result=='deferred' or (state['requested']=='true' and result!='stopped')
    print(json.dumps([dict(name=name,properties=dict(containerName='container',protectionState=state['item'],
        isScheduledForDeferredDelete=state['deferred']))]))
    sys.exit(0)
if command.startswith('backup protection disable'):
    if os.environ.get('DISABLE_TIMEOUT'):sys.exit(124)
    if 'requested' in state:print('OperationInProgress',file=sys.stderr);sys.exit(1)
    state['requested']=args[args.index('--delete-backup-data')+1]
    json.dump(state,open(os.environ['AZ_STATE'],'w'));sys.exit(0)
if command.startswith('account show'):print('sub');sys.exit(0)
if command.startswith('resource show'):
    if not state['account']:print('(ResourceNotFound) The Resource was not found.',file=sys.stderr);sys.exit(1)
    if 'location' in args:print('westeurope');sys.exit(0)
    if '--query' in args:print(state['account_owner'])
    sys.exit(0)
if command=='rest --method post' and '/backupStatus?' in args[4]:
    print(os.environ['BACKUP_STATUS']);sys.exit(0)
if command.startswith('lock list'):
    import jmespath
    if not state['account']:print('ERROR: (ResourceNotFound) No account',file=sys.stderr);sys.exit(1)
    locks=[dict(id=value,level=os.environ['LOCK_LEVEL']) for value in os.environ['LOCK'].splitlines()]
    print('\\n'.join(jmespath.search(args[args.index('--query')+1],locks)));sys.exit(0)
if command.startswith('storage account update') and state['update_fails']:
    print('(AuthorizationFailed) The client has no authorization.',file=sys.stderr);sys.exit(1)
if command=='storage share-rm list':
    pages=json.loads(os.environ.get('SHARE_PAGES','[["vm-shared-storage"]]'))
    for page in pages:
        if page is None:print('Failed to read next page',file=sys.stderr);sys.exit(1)
        for name in page:print(name)
    sys.exit(0)
if args[:3]==['rest','--method','delete'] and '/fileServices/default/shares/' in args[4] and state['share_locked']:
    print('ERROR: (ScopeLocked) A lock prevents this deletion.',file=sys.stderr);sys.exit(1)
if args[:3]==['rest','--method','delete'] and 'Microsoft.RecoveryServices/vaults' in args[4]:
    state['delete_sent']=True
    if not state['vault_delete_fails']:state['vault']=False
    json.dump(state,open(os.environ['AZ_STATE'],'w'))
    if state['vault_delete_fails']:
        print('(ServiceUnavailable) The service is temporarily unavailable.',file=sys.stderr);sys.exit(1)
sys.exit(0)
"""

FAKE_TERRAFORM = """import os,sys
path=os.environ['TF_STATE']
items=open(path).read().split()
if ' '.join(sys.argv[1:])==os.environ.get('TF_FAIL_COMMAND'):
    print('Terraform state operation failed',file=sys.stderr);sys.exit(1)
if sys.argv[1:3]==['state','list']:print('\\n'.join(items))
elif sys.argv[1:3]==['state','rm']:open(path,'w').write('\\n'.join(i for i in items if i!=sys.argv[3]))
elif sys.argv[1:]==['destroy']:open('destroy.txt','w').write('\\n'.join(items))
"""


class RemoveBackupTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.folder = Path(self.tmp.name)
        bin_folder = self.folder / "bin"
        bin_folder.mkdir()
        for name, body in (("az", FAKE_AZ), ("terraform", FAKE_TERRAFORM), ("sleep", "")):
            path = bin_folder / name
            path.write_text("#!" + sys.executable + "\n" + body)
            path.chmod(0o755)
        (self.folder / "terraform").mkdir()
        shutil.copy(SCRIPT, self.folder / "remove_backup.sh")
        self.env = os.environ | {
            "PATH": str(bin_folder) + os.pathsep + os.environ["PATH"],
            "CALLS": str(self.folder / "calls.jsonl"),
            "AZ_STATE": str(self.folder / "az.json"),
            "TF_STATE": str(self.folder / "state.txt"),
            "LOCK": LOCK,
            "LOCK_LEVEL": "CanNotDelete",
            "BACKUP_STATUS": json.dumps(UNREGISTERED),
        }

    def run_script(
        self,
        delete_backups,
        vault=True,
        account=True,
        item="Protected",
        deferred=False,
        update_fails=False,
        group_owner=WORKSPACE,
        vault_owner=WORKSPACE,
        account_owner=WORKSPACE,
        vault_delete_fails=False,
        vault_read_errors=0,
        vault_read_error=None,
        lookup_errors=None,
        share_locked=False,
        tracked=None,
    ):
        # After the first vault DELETE, the fake Azure CLI fails vault_read_errors reads of the vault with an
        # error that is not "not found".
        state = {
            "vault": vault,
            "account": account,
            "item": item,
            "deferred": deferred,
            "update_fails": update_fails,
            "group_owner": group_owner,
            "vault_owner": vault_owner,
            "account_owner": account_owner,
            "vault_delete_fails": vault_delete_fails,
            "read_errors": vault_read_errors,
            "read_error": vault_read_error,
            "lookup_errors": lookup_errors or {},
            "share_locked": share_locked,
            "delete_sent": False,
        }
        (self.folder / "az.json").write_text(json.dumps(state))
        (self.folder / "calls.jsonl").unlink(missing_ok=True)
        (self.folder / "destroy.txt").unlink(missing_ok=True)
        if tracked is None:
            tracked = BACKUP + STORAGE + OTHER + [GROUP]
        (self.folder / "state.txt").write_text("\n".join(tracked))
        arguments = ["rg-mgmt", "stmgmt", "tfstate", "tre", WORKSPACE, "true", delete_backups, ""]
        result = subprocess.run(
            # Model Porter's next step with the fake binary only. Record which addresses it would destroy.
            ["bash", "-c", 'bash ./remove_backup.sh "$@" && ./bin/terraform destroy', "uninstall", *arguments],
            cwd=self.folder,
            env=self.env,
            capture_output=True,
            text=True,
            timeout=60,
        )
        calls = [json.loads(line) for line in (self.folder / "calls.jsonl").read_text().splitlines()]
        return result, set((self.folder / "state.txt").read_text().split()), calls

    def test_workspace_uninstall_checks_backups_before_terraform_destroy(self):
        for bundle in ("base", "unrestricted", "airlock-import-review"):
            with self.subTest(bundle=bundle):
                manifest = yaml.safe_load((ROOT / "templates/workspaces" / bundle / "porter.yaml").read_text())
                check, destroy = manifest["uninstall"]
                self.assertEqual(check["exec"]["command"], "./remove_backup.sh")
                self.assertIn("terraform", destroy)

    def test_workspace_forms_and_bundles_explain_live_data_retention_by_default(self):
        option = "delete_backups_on_uninstall"
        for bundle in ("base", "unrestricted", "airlock-import-review"):
            with self.subTest(bundle=bundle):
                directory = ROOT / "templates/workspaces" / bundle
                manifest = yaml.safe_load((directory / "porter.yaml").read_text())
                schema = json.loads((directory / "template_schema.json").read_text())
                [parameter] = [p for p in manifest["parameters"] if p["name"] == option]
                [field] = [
                    rule["then"]["properties"][option]
                    for rule in schema["allOf"]
                    if option in rule.get("then", {}).get("properties", {})
                ]
                self.assertIs(field["default"], False)
                self.assertIs(parameter["default"], False)
                self.assertIn("live", field["title"].lower())
                self.assertEqual(field["description"], parameter["description"])
                for detail in ("live file share", "unbacked datalake container", "before the first recovery point"):
                    self.assertIn(detail, field["description"])

    @staticmethod
    def deletes(calls, part):
        return [
            index for index, call in enumerate(calls) if call[:3] == ["rest", "--method", "delete"] and part in call[4]
        ]

    def test_retained_backups_keep_the_storage_that_the_recovery_points_need(self):
        result, state, calls = self.run_script("false")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(state, set(OTHER))
        disable = [call for call in calls if call[:3] == ["backup", "protection", "disable"]]
        self.assertTrue(disable)
        self.assertTrue(all(call[call.index("--delete-backup-data") + 1] == "false" for call in disable))

    @staticmethod
    def network_updates(calls):
        return [call for call in calls if call[:3] == ["storage", "account", "update"]]

    def test_retained_backups_set_the_retained_account_to_deny(self):
        # With local debugging on, the network rules of the workspace allow all networks.
        result, _, calls = self.run_script("false")
        self.assertEqual(result.returncode, 0, result.stderr)
        [update] = self.network_updates(calls)
        self.assertTrue(update[update.index("--ids") + 1].endswith("/storageAccounts/stgws1234"))
        self.assertEqual(update[update.index("--default-action") + 1], "Deny")
        self.assertEqual(update[update.index("--bypass") + 1], "AzureServices")

    def test_a_failed_change_to_deny_keeps_the_terraform_state(self):
        # The account must have Deny before Terraform stops the management of its network rules.
        result, state, _ = self.run_script("false", update_fails=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Deny", result.stderr)
        self.assertEqual(state, set(BACKUP + STORAGE + OTHER + ["azurerm_resource_group.ws"]))

    def test_deleted_backups_do_not_change_the_network_rules(self):
        result, _, calls = self.run_script("true")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.network_updates(calls), [])

    def test_deleted_backups_leave_the_storage_to_terraform(self):
        result, state, calls = self.run_script("true")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(state, set(STORAGE + OTHER + ["azurerm_resource_group.ws"]))
        disable = [call for call in calls if call[:3] == ["backup", "protection", "disable"]]
        self.assertTrue(all(call[call.index("--delete-backup-data") + 1] == "true" for call in disable))

    def test_deleted_backups_delete_the_shares_with_their_leased_snapshots(self):
        # Azure Backup keeps its lease on the share snapshots after the vault delete.
        result, _, calls = self.run_script("true")
        self.assertEqual(result.returncode, 0, result.stderr)
        [vault] = self.deletes(calls, "Microsoft.RecoveryServices/vaults")
        [share] = self.deletes(calls, "/fileServices/default/shares/")
        self.assertTrue(
            calls[share][4].endswith("/shares/vm-shared-storage?api-version=2023-05-01&$include=leased-snapshots")
        )
        [check] = [i for i, call in enumerate(calls) if call[:3] == ["rest", "--method", "post"]]
        [unlock] = [i for i, call in enumerate(calls) if call[:2] == ["lock", "delete"]]
        self.assertLess(vault, check)
        self.assertLess(check, unlock)
        self.assertLess(unlock, share)

    def test_paginated_share_listing_uses_the_owned_account_and_deletes_every_share(self):
        self.env["SHARE_PAGES"] = json.dumps([["first-share"], ["vm-shared-storage", "other-share"]])
        result, _, calls = self.run_script("true", vault=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        account = (
            "/subscriptions/sub/resourceGroups/rg-tre-ws-1234/providers/Microsoft.Storage/storageAccounts/stgws1234"
        )
        [listing] = [call for call in calls if call[:3] == ["storage", "share-rm", "list"]]
        self.assertEqual(listing[listing.index("--storage-account") + 1], account)
        self.assertEqual(listing[listing.index("--query") + 1], "[].name")
        self.assertNotIn("--max-items", listing)
        # Hostless delete URLs use the Resource Manager endpoint of the current cloud.
        self.assertEqual(
            [calls[i][4] for i in self.deletes(calls, "/fileServices/default/shares/")],
            [
                f"{account}/fileServices/default/shares/{share}?api-version=2023-05-01&$include=leased-snapshots"
                for share in ("first-share", "vm-shared-storage", "other-share")
            ],
        )

    def test_failed_later_page_stops_before_share_deletion_or_state_removal(self):
        self.env["SHARE_PAGES"] = json.dumps([["first-share"], None])
        result, state, calls = self.run_script("true", vault=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Failed to read next page", result.stderr)
        self.assertEqual(self.deletes(calls, "/fileServices/default/shares/"), [])
        self.assertEqual(state, set(BACKUP + STORAGE + OTHER + [GROUP]))
        self.assertFalse((self.folder / "destroy.txt").exists())

    @staticmethod
    def disables(calls):
        return [
            call[call.index("--delete-backup-data") + 1]
            for call in calls
            if call[:3] == ["backup", "protection", "disable"]
        ]

    def test_each_item_is_stopped_one_time(self):
        for delete_backups in ("false", "true"):
            with self.subTest(delete_backups=delete_backups):
                result, _, calls = self.run_script(delete_backups)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(self.disables(calls), [delete_backups])

    def test_delayed_item_confirmation_does_not_repeat_the_disable(self):
        self.env["STALE_READS"] = "2"
        for delete, kind, outcome in (
            ("false", "AzureStorage", "stopped"),
            ("true", "AzureStorage", "deferred"),
            ("true", "AzureIaasVM", "gone"),
        ):
            with self.subTest(delete=delete, outcome=outcome):
                self.env.update(ITEM_TYPE=kind, ITEM_RESULT=outcome)
                result, _, calls = self.run_script(delete)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(self.disables(calls), [delete])
                reads = [i for i, call in enumerate(calls) if call[:3] == ["backup", "item", "list"] and kind in call]
                self.assertEqual(len(reads), 4)
                if delete == "true":
                    unlock = next(i for i, call in enumerate(calls) if call[:2] == ["lock", "delete"])
                    self.assertGreater(unlock, reads[-1])

    def test_unconfirmed_item_stops_before_unlock_or_state_changes(self):
        for delete, outcome in (
            ("true", "stopped"),
            ("true", "error"),
            ("true", "invalid"),
            ("true", "empty"),
            ("true", "multiple"),
            ("false", "gone"),
            ("false", "other"),
            ("false", "deferred"),
        ):
            with self.subTest(delete=delete, outcome=outcome):
                self.env["ITEM_RESULT"] = outcome
                result, state, calls = self.run_script(delete)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(self.disables(calls), [delete])
                self.assertEqual(len(self.changes(calls)), 1)
                self.assertEqual(state, set(BACKUP + STORAGE + OTHER + [GROUP]))
                self.assertFalse((self.folder / "destroy.txt").exists())

    def test_timeout_does_not_resubmit_a_possibly_accepted_disable(self):
        self.env["DISABLE_TIMEOUT"] = "1"
        result, state, calls = self.run_script("true")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("timed out", result.stderr)
        self.assertEqual(self.disables(calls), ["true"])
        self.assertEqual(len(self.changes(calls)), 1)
        self.assertEqual(state, set(BACKUP + STORAGE + OTHER + [GROUP]))
        self.assertFalse((self.folder / "destroy.txt").exists())

    def test_deleted_backups_delete_the_data_of_an_item_that_an_earlier_retain_stopped(self):
        # An earlier delete with retained backups, or an operator, can have stopped the item and kept its data.
        result, _, calls = self.run_script("true", item="ProtectionStopped")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.disables(calls), ["true"])

    def test_retained_backups_do_not_change_a_stopped_item(self):
        result, _, calls = self.run_script("false", item="ProtectionStopped")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.disables(calls), [])

    def test_an_item_in_soft_delete_is_not_changed(self):
        result, _, calls = self.run_script("true", item="ProtectionStopped", deferred=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.disables(calls), [])

    def test_retained_backups_keep_the_shares(self):
        result, _, calls = self.run_script("false")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.deletes(calls, "/fileServices/default/shares/"), [])

    def test_retention_keeps_live_data_even_before_the_first_item_exists(self):
        result, state, calls = self.run_script("false", item=None)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.disables(calls), [])
        self.assertEqual(self.deletes(calls, "/fileServices/default/shares/"), [])
        self.assertEqual(state, set(OTHER))
        self.assertEqual(set((self.folder / "destroy.txt").read_text().split()), set(OTHER))

    def test_a_repeated_delete_without_a_vault_finishes_share_and_state_cleanup(self):
        # The first attempt deletes the vault, but the leased share cannot be deleted.
        result, tracked, _ = self.run_script("true", share_locked=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(json.loads((self.folder / "az.json").read_text())["vault"])
        self.assertEqual(tracked, set(BACKUP + STORAGE + OTHER + [GROUP]))
        self.assertFalse((self.folder / "destroy.txt").exists())

        result, state, calls = self.run_script("true", vault=False, tracked=tracked)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(self.deletes(calls, "/fileServices/default/shares/")), 1)
        self.assertIn(["lock", "list"], [call[:2] for call in calls])
        self.assertEqual(self.deletes(calls, "Microsoft.RecoveryServices/vaults"), [])
        self.assertEqual(state, set(STORAGE + OTHER + [GROUP]))
        self.assertEqual(set((self.folder / "destroy.txt").read_text().split()), state)

    def test_partial_state_cleanup_can_resume_after_a_failed_state_command(self):
        self.env["TF_FAIL_COMMAND"] = f"state rm {BACKUP[2]}"
        result, tracked, _ = self.run_script("true", vault=False, account=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Terraform state operation failed", result.stderr)
        self.assertFalse((self.folder / "destroy.txt").exists())
        self.assertEqual(tracked, set(BACKUP[2:] + STORAGE + OTHER + [GROUP]))

        del self.env["TF_FAIL_COMMAND"]
        result, state, _ = self.run_script("true", vault=False, account=False, tracked=tracked)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(state, set(STORAGE + OTHER + [GROUP]) - {LOCK_WAIT})
        self.assertEqual(set((self.folder / "destroy.txt").read_text().split()), state)

    @staticmethod
    def changes(calls):
        """Return the calls that change a backup item, a lock, a share, the vault or the network rules."""
        return [
            call
            for call in calls
            if call[:3] in (["backup", "protection", "disable"], ["backup", "container", "unregister"])
            or call[:2] == ["lock", "delete"]
            or call[:3] == ["rest", "--method", "delete"]
            or call[:3] == ["storage", "account", "update"]
        ]

    def test_a_vault_of_another_workspace_is_not_changed(self):
        for delete_backups in ("false", "true"):
            with self.subTest(delete_backups=delete_backups):
                result, state, calls = self.run_script(delete_backups, vault_owner=OTHER_WORKSPACE)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(f"tre_workspace_id={OTHER_WORKSPACE}", result.stderr)
                self.assertEqual(self.changes(calls), [])
                self.assertNotIn(["lock", "list"], [call[:2] for call in calls])
                self.assertEqual(state, set(BACKUP + STORAGE + OTHER + ["azurerm_resource_group.ws"]))

    def test_a_storage_account_of_another_workspace_keeps_its_locks_and_shares(self):
        # An earlier delete removed the vault, so only the storage account shows the owner.
        result, _, calls = self.run_script("true", vault=False, account_owner=OTHER_WORKSPACE)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(f"tre_workspace_id={OTHER_WORKSPACE}", result.stderr)
        self.assertEqual(self.changes(calls), [])
        self.assertNotIn(["lock", "list"], [call[:2] for call in calls])

    def test_a_storage_account_of_another_workspace_is_not_changed_when_the_vault_exists(self):
        # The vault passes its check. The script must read the owner of the account before the first change,
        # because the steps after the vault check delete the locks of the account.
        for delete_backups in ("false", "true"):
            with self.subTest(delete_backups=delete_backups):
                result, state, calls = self.run_script(delete_backups, account_owner=OTHER_WORKSPACE)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(f"tre_workspace_id={OTHER_WORKSPACE}", result.stderr)
                self.assertEqual(self.changes(calls), [])
                self.assertEqual(state, set(BACKUP + STORAGE + OTHER + ["azurerm_resource_group.ws"]))

    def test_retention_preserves_all_locks(self):
        self.env["LOCK"] = LOCK + "\n" + LOCK.rsplit("/", 1)[0] + "/OperationsHold"
        result, _, calls = self.run_script("false")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(any(call[0] == "lock" for call in calls))
        self.assertEqual(set((self.folder / "destroy.txt").read_text().split()), set(OTHER))

    def test_deletion_only_removes_the_backup_lock_at_the_exact_account_scope(self):
        account, lock_name = LOCK.split("/providers/Microsoft.Authorization/")
        self.env["LOCK"] = "\n".join(
            [
                LOCK.rsplit("/", 1)[0] + "/OperationsHold",
                LOCK + "-manual",
                account + "/fileServices/default/shares/share/providers/Microsoft.Authorization/" + lock_name,
                account.split("/providers/")[0] + "/providers/Microsoft.Authorization/" + lock_name,
                LOCK,
            ]
        )
        for vault in (True, False):
            with self.subTest(vault=vault):
                result, state, calls = self.run_script("true", vault=vault, share_locked=True)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("ScopeLocked", result.stderr)
                self.assertEqual(state, set(BACKUP + STORAGE + OTHER + [GROUP]))
                self.assertEqual([call[3] for call in calls if call[:2] == ["lock", "delete"]], [LOCK])
                self.assertFalse((self.folder / "destroy.txt").exists())

    def test_a_read_only_lock_with_the_backup_lock_name_is_preserved(self):
        self.env["LOCK_LEVEL"] = "ReadOnly"
        result, _, calls = self.run_script("true", vault=False, share_locked=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("ScopeLocked", result.stderr)
        self.assertNotIn(["lock", "delete"], [call[:2] for call in calls])
        self.assertFalse((self.folder / "destroy.txt").exists())

    def test_the_workspace_tag_match_ignores_the_case(self):
        owner = WORKSPACE.upper()
        result, _, calls = self.run_script("true", vault_owner=owner, account_owner=owner)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(self.deletes(calls, "/fileServices/default/shares/")), 1)

    def assert_stopped_for_a_missing_tag(self, result, state, calls):
        """Make sure that the script stopped before its first change and told the operator which tag to add."""
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("has no tre_workspace_id tag", result.stderr)
        self.assertIn(f"add the tag tre_workspace_id={WORKSPACE}", result.stderr)
        self.assertEqual(self.changes(calls), [])
        self.assertNotIn(["lock", "list"], [call[:2] for call in calls])
        self.assertEqual(state, set(BACKUP + STORAGE + OTHER + ["azurerm_resource_group.ws"]))

    def test_a_vault_without_the_workspace_tag_is_not_changed(self):
        # Without the tag, the owner of the vault is not known. The name has only four characters of the workspace ID.
        for delete_backups in ("false", "true"):
            with self.subTest(delete_backups=delete_backups):
                result, state, calls = self.run_script(delete_backups, vault_owner="")
                self.assert_stopped_for_a_missing_tag(result, state, calls)
                self.assertIn("Recovery Services Vault arsv-tre-ws-1234", result.stderr)

    def test_a_storage_account_without_the_workspace_tag_is_not_changed_when_the_vault_exists(self):
        # Terraform does not update the tags, so a storage account from an earlier version can have no tag.
        for delete_backups in ("false", "true"):
            with self.subTest(delete_backups=delete_backups):
                result, state, calls = self.run_script(delete_backups, account_owner="")
                self.assert_stopped_for_a_missing_tag(result, state, calls)
                self.assertIn("Storage account stgws1234", result.stderr)

    def test_a_storage_account_without_the_workspace_tag_keeps_its_locks_and_shares(self):
        # There is no vault, so only the name connects the storage account to the workspace.
        result, state, calls = self.run_script("true", vault=False, account_owner="")
        self.assert_stopped_for_a_missing_tag(result, state, calls)
        self.assertIn("Storage account stgws1234", result.stderr)

    def test_retention_without_a_vault_checks_storage_before_terraform_destroy(self):
        for owner in ("", OTHER_WORKSPACE):
            with self.subTest(owner=owner):
                result, state, calls = self.run_script("false", vault=False, account_owner=owner)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("Storage account stgws1234", result.stderr)
                self.assertEqual(self.changes(calls), [])
                self.assertEqual(state, set(BACKUP + STORAGE + OTHER + [GROUP]))
                self.assertFalse((self.folder / "destroy.txt").exists())

    def test_missing_vault_and_tracked_account_remove_only_a_confirmed_stale_backup_lock(self):
        self.env["LOCK"] = LOCK + "\n" + LOCK.rsplit("/", 1)[0] + "/OperationsHold"
        result, state, calls = self.run_script("false", vault=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        [check] = [call for call in calls if call[:3] == ["rest", "--method", "post"]]
        self.assertEqual(
            check[check.index("--url") + 1],
            "/subscriptions/sub/providers/Microsoft.RecoveryServices/locations/westeurope/backupStatus?api-version=2023-04-01",
        )
        account = next(call for call in calls if call[:2] == ["resource", "show"])
        self.assertEqual(
            json.loads(check[check.index("--body") + 1]),
            {
                "resourceType": "AzureFileShare",
                "resourceId": account[account.index("--ids") + 1],
                "poLogicalName": "vm-shared-storage",
            },
        )
        [change] = self.changes(calls)
        self.assertEqual(change[:4], ["lock", "delete", "--ids", LOCK])
        self.assertLess(calls.index(check), calls.index(change))
        self.assertEqual(state, set(STORAGE + OTHER + [GROUP]))
        self.assertEqual(set((self.folder / "destroy.txt").read_text().split()), state)

    def test_missing_vault_preserves_detached_storage_and_its_locks(self):
        for tracked in ([], [*BACKUP, *OTHER, "azurerm_storage_account.stg_other"]):
            with self.subTest(tracked=tracked):
                result, _, calls = self.run_script("false", vault=False, tracked=tracked)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(self.changes(calls), [])
                self.assertFalse(any(call[0] in ("lock", "rest") for call in calls))
                self.assertEqual(set((self.folder / "destroy.txt").read_text().split()), set(tracked) - set(BACKUP))

    def test_missing_vault_checks_registration_even_without_a_backup_lock(self):
        for lock, level in (("", "CanNotDelete"), (LOCK + "-manual", "CanNotDelete"), (LOCK, "ReadOnly")):
            with self.subTest(lock=lock, level=level):
                self.env.update(LOCK=lock, LOCK_LEVEL=level)
                result, _, calls = self.run_script("false", vault=False)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn(["rest", "--method", "post"], [call[:3] for call in calls])
                self.assertEqual(self.changes(calls), [])

    def test_another_vault_blocks_storage_deletion_with_or_without_a_lock(self):
        self.env["BACKUP_STATUS"] = json.dumps(
            UNREGISTERED | {"registrationStatus": "Registered", "protectedItemsCount": 1, "vaultId": "/another/vault"}
        )
        for delete, vault in (("true", True), ("true", False), ("false", False)):
            for lock in (LOCK, ""):
                with self.subTest(delete=delete, vault=vault, lock=lock):
                    self.env["LOCK"] = lock
                    result, state, calls = self.run_script(delete, vault=vault, item=None)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn("unregistered and unprotected", result.stderr)
                    self.assertNotIn(["lock", "delete"], [call[:2] for call in calls])
                    self.assertEqual(self.deletes(calls, "/fileServices/default/shares/"), [])
                    self.assertEqual(state, set(BACKUP + STORAGE + OTHER + [GROUP]))
                    self.assertFalse((self.folder / "destroy.txt").exists())

    def test_partial_state_cannot_bypass_registration_before_group_or_share_destroy(self):
        for address in (GROUP, "azapi_resource.shared_storage"):
            with self.subTest(address=address):
                result, state, calls = self.run_script(
                    "false",
                    vault=False,
                    tracked=[*BACKUP, address],
                    lookup_errors={"rest --method post": "(Forbidden)"},
                )
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(self.changes(calls), [])
                self.assertEqual(state, set(BACKUP + [address]))
                self.assertFalse((self.folder / "destroy.txt").exists())

    def assert_missing_vault_preserves_lock_and_state(self, **options):
        result, state, calls = self.run_script("false", vault=False, **options)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.changes(calls), [])
        self.assertEqual(state, set(BACKUP + STORAGE + OTHER + [GROUP]))
        self.assertFalse((self.folder / "destroy.txt").exists())

    def test_missing_vault_cannot_unlock_active_or_unverified_storage(self):
        for response in (
            [UNREGISTERED],
            UNREGISTERED | {"registrationStatus": "Registered"},
            UNREGISTERED | {"protectionStatus": "Protected"},
            UNREGISTERED | {"protectedItemsCount": 1},
            {key: value for key, value in UNREGISTERED.items() if key != "protectedItemsCount"},
            UNREGISTERED | {"containerName": "storagecontainer;Storage;other;stgws1234"},
            UNREGISTERED | {"vaultId": "/another/vault"},
            UNREGISTERED | {"errorCode": "ServiceUnavailable"},
            UNREGISTERED | {"acquireStorageAccountLock": "Acquire"},
            {},
            None,
        ):
            with self.subTest(response=response):
                self.env["BACKUP_STATUS"] = json.dumps(response) if response is not None else ""
                self.assert_missing_vault_preserves_lock_and_state()

    def test_multiple_backup_status_responses_cannot_authorise_deletion(self):
        self.env["BACKUP_STATUS"] = json.dumps({"registrationStatus": "Registered"}) + "\n" + json.dumps(UNREGISTERED)
        self.assert_missing_vault_preserves_lock_and_state()

    def test_missing_vault_stops_before_unlock_on_failed_registration_or_state_read(self):
        self.assert_missing_vault_preserves_lock_and_state(lookup_errors={"rest --method post": "(Forbidden)"})
        self.env["TF_FAIL_COMMAND"] = "state list"
        self.assert_missing_vault_preserves_lock_and_state()

    def test_an_unverified_group_stops_uninstall_even_when_the_vault_and_storage_are_gone(self):
        for owner in ("", OTHER_WORKSPACE):
            for delete_backups in ("false", "true"):
                with self.subTest(owner=owner, delete_backups=delete_backups):
                    result, state, calls = self.run_script(
                        delete_backups, vault=False, account=False, group_owner=owner
                    )
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn("Resource group rg-tre-ws-1234", result.stderr)
                    self.assertEqual(self.changes(calls), [])
                    self.assertIn(GROUP, state)
                    self.assertFalse((self.folder / "destroy.txt").exists())

    def test_confirmed_group_absence_removes_only_stale_backup_and_lock_wait_addresses(self):
        error = "ERROR: (ResourceGroupNotFound) Resource group 'rg-tre-ws-1234' could not be found.\nCode: ResourceGroupNotFound"
        for tracked in ([], [LOCK_WAIT], BACKUP + STORAGE + OTHER + [GROUP]):
            for delete in ("true", "false"):
                with self.subTest(delete=delete, tracked=tracked):
                    result, state, calls = self.run_script(delete, tracked=tracked, lookup_errors={"group show": error})
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(state, set(tracked) - set(BACKUP) - {LOCK_WAIT})
                    self.assertEqual(self.changes(calls), [])
                    self.assertNotIn(["lock", "list"], [call[:2] for call in calls])
                    self.assertEqual(set((self.folder / "destroy.txt").read_text().split()), state)

    def test_missing_group_and_unreadable_state_stop_before_destroy(self):
        self.env["TF_FAIL_COMMAND"] = "state list"
        error = "ERROR: (ResourceGroupNotFound) Resource group 'rg-tre-ws-1234' could not be found."
        result, state, calls = self.run_script("true", lookup_errors={"group show": error})
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Terraform state operation failed", result.stderr)
        self.assertEqual(state, set(BACKUP + STORAGE + OTHER + [GROUP]))
        self.assertEqual(self.changes(calls), [])
        self.assertFalse((self.folder / "destroy.txt").exists())

    def test_unknown_initial_reads_do_not_prove_absence(self):
        for command, error in (
            ("backup vault show", INVALID_TYPE),
            ("resource show", INVALID_TYPE),
            ("group show", INVALID_TYPE),
            ("backup vault show", "ERROR: (Forbidden) Access denied. Details: (ResourceNotFound)"),
            ("resource show", "ERROR: (ParentResourceNotFound) The parent does not exist."),
            ("group show", "ERROR: HTTP 404. The resource group was not found."),
        ):
            with self.subTest(command=command, error=error):
                delete = "false" if command == "resource show" else "true"
                result, state, calls = self.run_script(delete, lookup_errors={command: error})
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(error, result.stderr)
                self.assertEqual(self.changes(calls), [])
                self.assertEqual(state, set(BACKUP + STORAGE + OTHER + [GROUP]))
                self.assertFalse((self.folder / "destroy.txt").exists())

    def test_a_vault_delete_that_azure_does_not_confirm_keeps_the_shares_and_the_state(self):
        # The vault DELETE fails, and then each read of the vault fails with an error that is not "not found".
        # Such a read does not show that the vault is gone.
        for error in (None, INVALID_TYPE):
            with self.subTest(error=error):
                result, state, calls = self.run_script(
                    "true", vault_delete_fails=True, vault_read_errors=99, vault_read_error=error
                )
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("could not be deleted", result.stderr)
                self.assertIn(error or "ServiceUnavailable", result.stderr)
                self.assertEqual(len(self.deletes(calls, "Microsoft.RecoveryServices/vaults")), 20)
                self.assertNotIn(["lock", "delete"], [call[:2] for call in calls])
                self.assertEqual(self.deletes(calls, "/fileServices/default/shares/"), [])
                self.assertEqual(state, set(BACKUP + STORAGE + OTHER + [GROUP]))
                self.assertFalse((self.folder / "destroy.txt").exists())

    def test_one_failed_read_of_the_vault_does_not_stop_the_delete(self):
        # The vault DELETE passes. The first read of the vault after it fails, and the next read gets "not found".
        result, state, calls = self.run_script("true", vault_read_errors=1)
        self.assertEqual(result.returncode, 0, result.stderr)
        vault = self.deletes(calls, "Microsoft.RecoveryServices/vaults")
        self.assertEqual(len(vault), 2)
        [share] = self.deletes(calls, "/fileServices/default/shares/")
        self.assertGreater(share, vault[-1])
        self.assertEqual(state, set(STORAGE + OTHER + ["azurerm_resource_group.ws"]))

    def test_missing_account_skips_lock_lookup_in_the_script_and_terraform_destroy(self):
        for vault in (True, False):
            for delete_backups in ("false", "true"):
                with self.subTest(vault=vault, delete_backups=delete_backups):
                    result, state, calls = self.run_script(delete_backups, vault=vault, account=False)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(self.deletes(calls, "/fileServices/default/shares/"), [])
                    self.assertNotIn(["lock", "list"], [call[:2] for call in calls])
                    self.assertTrue(set(BACKUP).isdisjoint(state))
                    self.assertNotIn(LOCK_WAIT, (self.folder / "destroy.txt").read_text().split())
                    self.assertEqual(
                        len(self.deletes(calls, "Microsoft.RecoveryServices/vaults")),
                        int(vault and delete_backups == "true"),
                    )
