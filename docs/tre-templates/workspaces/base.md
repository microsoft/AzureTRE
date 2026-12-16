# Azure TRE base workspace

The base workspace template is the foundation that all other workspaces and workspace services are built upon. Alternative workspace architectures could be used. However, the templates provided in this repository use the base workspace.

The base workspace template contains the following resources:

- Virtual Network
- Storage Account
- Key Vault
- VNet Peer to Core VNet
- Network Security Group
- App Service Plan

## Workspace Configuration

When deploying a workspace the following properties need to be configured.

### Required Properties

| Property | Options | Description |
| -------- | ------- | ----------- |
| `client_id` | Valid client ID of the Workspace App Registration. | The OpenID client ID which should be submitted to the OpenID service when necessary. This value is typically provided to you by the OpenID service when OpenID credentials are generated for your application. |
| `client_secret` | Valid client secret. | |

## Backup

When `enable_backup` is set (the default) the base workspace deploys a Recovery Services Vault into the workspace resource group and protects the workspace's shared storage (and any VMs configured for backup).

| `delete_backups_on_uninstall` | Behaviour on workspace deletion |
| ----------------------------- | ------------------------------- |
| `false` (default) | **Keep backups and live data.** If the vault exists, the script stops protection and removes the vault, backup resources, resource group and storage account from Terraform state. File share recovery points depend on snapshots in that account. The entire account stays, including the live share and the `datalake` container, even before the first recovery point. Azure Files backup does not protect the container. |
| `true` | **Delete backups and live data.** The script stops protection, deletes backup data, unregisters the containers and deletes the vault. Once Azure confirms the vault is gone, the script deletes the shares with their leased snapshots. This bypasses soft delete retention for those snapshots. Terraform then destroys the remaining resources it manages. |

Both flags are updateable, so the choice can be changed on an existing workspace before it is deleted.

### Retained resources

The script sets the retained account's default network action to `Deny` with the Azure services bypass for restores, even if local debugging allowed public access.
It leaves the Azure Backup lock in place. Terraform removes the workspace private endpoints.
If the vault is already absent, Terraform can still destroy storage it manages after the checks below.
The script leaves the lock in place on an account that Terraform no longer manages.

Before uninstalling, agree who will manage the retained data, access and costs. Record the full workspace ID, resource IDs and retention deadline.
After retention ends, verify ownership and any recovery requirements before removing the backup data, storage and resource group.

### Customer-managed keys

With `enable_cmk_encryption` and `enable_backup` enabled, the template supplies the key and user-assigned identity when it creates the Recovery Services vault.
A successful Terraform plan does not verify Azure's [requirements for customer-managed keys](https://learn.microsoft.com/azure/backup/encryption-at-rest-with-cmk).

- Check that the subscription is allowlisted for CMK encryption at vault creation.
- Use a key vault in the same region with soft delete and purge protection enabled. Verify the identity's access to the enabled RSA key.
- Azure Backup does not support network-restricted key vaults or Backup private endpoints with this user-assigned identity configuration. Keep the TRE's network controls in place.

Retaining the storage account also retains its key, identity and `Key Vault Crypto Service Encryption User` role assignment.
The key and role assignment belong to the key store identified by `key_store_id`, outside the workspace resource group.
Record the key ID, identity's principal ID and role assignment ID before removing the group, including in test environments.
Keep the key and access available while any retained data needs them. Once no resources rely on them, remove the specific role assignment and retire the key under the key store's retention policy.

### Ownership checks and retries

Resource names contain only the last four characters of the workspace ID. The script checks the full `tre_workspace_id` tag on the resource group, storage account and vault, including on retries.
It stops if a tag is missing or names another workspace. Older resources can lack tags because Terraform ignores subsequent tag changes.
Only after independently verifying ownership, add a missing tag with `az tag update --resource-id <resource ID> --operation Merge --tags tre_workspace_id=<full workspace ID>` and retry.
Do not overwrite a different workspace's tag.

Only the Azure error codes `ResourceNotFound` and `ResourceGroupNotFound` confirm absence. After a vault deletion request, the script makes up to 20 attempts.
If Azure cannot confirm deletion, the script leaves the shares and Terraform state intact. Resolve the lookup or deletion error before retrying.
Once the vault is absent, the script checks the account's regional Azure Backup status before unlocking or deleting storage, even on retries without a lock.
Azure must confirm that the account is unregistered, has no protected items and the workspace share is unprotected.
If Azure cannot confirm this, check the account's registration and any other vault protecting it before retrying.
The script removes only `AzureBackupProtectionLock` on the verified account. If another lock blocks deletion, consult its owner.
The script lists all pages of file shares before deleting any share. If a delete fails after vault removal, retry with the same setting.
The script deletes any remaining shares before removing stale backup entries from Terraform state.
If the group or account has already gone, it also removes the Terraform step that would check locks on the missing account.

If the protection of an item is already stopped with its data kept, a delete with `true` also deletes that data. For example, an operator stopped the backups in the portal, or a delete with `false` failed.
After Azure accepts a request to stop protection, the script checks the items up to 20 times, waiting 15 seconds between checks.
For retention, each requested item must still exist with protection stopped. For deletion, items must be absent or scheduled for deferred deletion.
If confirmation fails or a request times out, check the backup jobs in the vault before retrying the uninstall.
An interrupted uninstall can leave some or all resources in Terraform state. Check the workspace's state and Azure inventory before retrying or changing the deletion option.
Terraform will not manage resources already removed from state. Check for remaining resources after the retry.

### Recovery from earlier bundle versions

Before version 2.12.6, the retained path deleted the storage account and its share. The share delete failed with `DeleteShareWhenSnapshotLeased`, so the workspace stayed in `deleting_failed`.
To delete such a workspace, upgrade it to 2.12.6 or later, then delete it again.
The templates that build on the base workspace have the same fix in `tre-workspace-unrestricted` 0.15.5 and `tre-workspace-airlock-import-review` 0.18.5.
If the failed delete removed the resource group and vault from Terraform state, the upgrade can end in `updating_failed` because the resource group already exists.
The API keeps the new template version after a failed upgrade, so the next delete uses the corrected script.

Before version 2.12.6 (`tre-workspace-unrestricted` 0.15.5, `tre-workspace-airlock-import-review` 0.18.5), the delete with `delete_backups_on_uninstall = true` failed with `DeleteShareWhenSnapshotLeased` after the vault delete, so the workspace stayed in `deleting_failed`.
Prefer upgrading and retrying the uninstall. If you must remove the share manually, **deleting the share with its leased snapshots permanently removes recovery data**.

1. Confirm the workspace's subscription, full workspace ID and explicit decision to delete backups. Check its Terraform state.
1. In that subscription, verify that `tre_workspace_id` on both the resource group and storage account matches the full ID. Stop if either tag is missing or differs.
1. Run `az backup vault show --subscription <subscription ID> --resource-group <verified group> --name arsv-<TRE ID>-ws-<short workspace ID>`.
   Proceed only if Azure returns `ResourceNotFound` for that vault. Stop if it exists, the group is missing or the lookup fails for any other reason.
1. Use the full storage account resource ID from the verified account in `az rest --method delete --url "<verified storage account resource ID>/fileServices/default/shares/vm-shared-storage?api-version=2023-05-01&\$include=leased-snapshots"`.
1. Retry workspace deletion and compare the remaining resources with the intended inventory.

> **Note:** If [vault immutability](https://learn.microsoft.com/azure/backup/backup-azure-immutable-vault-concept) is enabled on the Recovery Services Vault (for example, enforced by an Azure Policy in your environment), backups cannot be deleted before they expire. In this case `delete_backups_on_uninstall = true` will not be able to remove the backups or vault, and workspace deletion may fail.

## Azure Trusted Services
*Azure Trusted Services* are allowed to connect to both the key vault and storage account provisioned within the workspace. If this is undesirable additional resources without this setting configured could be deployed by a custom workspace.

Further details around which Azure services are allowed to connect can be found below:

- Key Vault: <https://docs.microsoft.com/en-us/azure/key-vault/general/overview-vnet-service-endpoints#trusted-services>
- Azure Storage: <https://docs.microsoft.com/en-us/azure/storage/common/storage-network-security?msclkid=ee4e79e4b97911eca46dae54da464d11&tabs=azure-portal#trusted-access-for-resources-registered-in-your-subscription>
