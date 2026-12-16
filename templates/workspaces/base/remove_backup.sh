#!/bin/bash

set -o errexit
set -o pipefail
set -o nounset
# Uncomment this line to see each command for debugging (careful: this will show secrets!)
# set -o xtrace

# Runs during workspace 'uninstall', before Terraform destroys the workspace. Azure
# secure-by-default keeps soft delete enabled on Recovery Services Vaults, so Terraform
# cannot tear down a vault that still has (soft-)protected items.
#   delete_backups_on_uninstall=true  - stop protection with data deletion, unregister
#       the backup containers, delete the vault and delete the file shares with their
#       leased snapshots, then let Terraform destroy the workspace (including its
#       resource group).
#   delete_backups_on_uninstall=false - stop protection but keep the recovery points,
#       then remove the vault, its resource group, the backup resources and the entire
#       storage account from state. This keeps live data even before the first backup.

MGMT_RESOURCE_GROUP_NAME=$1
MGMT_STORAGE_ACCOUNT_NAME=$2
TF_STATE_CONTAINER_NAME=$3
TRE_ID=$4
WORKSPACE_ID=$5
ENABLE_BACKUP=$6
DELETE_BACKUPS=$7
WORKSPACE_SUBSCRIPTION_ID=${8:-}

ENABLE_BACKUP=$(echo "${ENABLE_BACKUP}" | tr '[:upper:]' '[:lower:]')
DELETE_BACKUPS=$(echo "${DELETE_BACKUPS}" | tr '[:upper:]' '[:lower:]')

if [ "${ENABLE_BACKUP}" != "true" ]; then
  echo "Backup is not enabled for this workspace - nothing to do."
  exit 0
fi

short_workspace_id="${WORKSPACE_ID: -4}"
vault_name="arsv-${TRE_ID}-ws-${short_workspace_id}"
# The vault lives in the workspace resource group.
vault_resource_group="rg-${TRE_ID}-ws-${short_workspace_id}"

echo "Authenticating using the managed identity..."
az login --identity --output none
# When the workspace is not deployed to a dedicated subscription it lives in the same
# subscription as the rest of the TRE (ARM_SUBSCRIPTION_ID). Select the subscription
# explicitly so the vault lookup below does not run against the managed identity's
# arbitrary default subscription.
target_subscription_id="${WORKSPACE_SUBSCRIPTION_ID:-${ARM_SUBSCRIPTION_ID:-}}"
if [ -n "${target_subscription_id}" ]; then
  az account set --subscription "${target_subscription_id}"
fi
subscription_id=$(az account show --query "id" --output tsv)
storage_account_id="/subscriptions/${subscription_id}/resourceGroups/${vault_resource_group}/providers/Microsoft.Storage/storageAccounts/stgws${short_workspace_id}"

# Azure CLI prefixes an ARM error with its code. A 404 or the words "could not be found"
# can also mean an unsupported API version. Do not match text inside the error message.
resource_is_missing() {
  local pattern='^(ERROR:[[:blank:]]*)?\((ResourceNotFound|ResourceGroupNotFound)\)([[:space:]]|$)'
  [[ "$1" =~ $pattern ]]
}

# The group, vault and account names use only the last four characters of the workspace ID.
# Return 1 only for confirmed absence. Abort on an unknown result or unverifiable ownership.
owned_resource_exists() {
  local resource=$1 owner
  shift
  if ! owner=$("$@" --query "tags.tre_workspace_id" --output tsv --only-show-errors 2>&1); then
    if resource_is_missing "${owner}"; then
      return 1
    fi
    echo "Error: failed to read the tags of ${resource}: ${owner}. Aborting so the uninstall can be retried." >&2
    exit 1
  fi
  if [ -z "${owner}" ]; then
    echo "Error: ${resource} has no tre_workspace_id tag, so its owner is not known. Aborting without a change to it. If it belongs to this workspace, add the tag tre_workspace_id=${WORKSPACE_ID} to it and run the delete again." >&2
    exit 1
  fi
  if [ "${owner,,}" != "${WORKSPACE_ID,,}" ]; then
    echo "Error: ${resource} has the tag tre_workspace_id=${owner}, so it belongs to another workspace. Aborting without a change to it." >&2
    exit 1
  fi
}

storage_account_exists() {
  owned_resource_exists "Storage account stgws${short_workspace_id}" az resource show --ids "${storage_account_id}"
}

# An absent workspace vault does not rule out another vault protecting the account.
# Check the account registration and item count as well as the workspace share.
confirm_unregistered_storage() {
  local region body url
  if ! region=$(az resource show --ids "${storage_account_id}" --query location --output tsv) ||
    [[ ! "${region}" =~ ^[a-zA-Z0-9-]+$ ]]; then
    echo "Error: could not determine the storage account region. Check its Azure Backup registration before retrying." >&2
    exit 1
  fi
  url="/subscriptions/${subscription_id}/providers/Microsoft.RecoveryServices/locations/${region}/backupStatus?api-version=2023-04-01"
  body=$(jq -cn --arg id "${storage_account_id}" '{resourceType: "AzureFileShare", resourceId: $id, poLogicalName: "vm-shared-storage"}')
  # Slurp the single status object so an empty response or a second document cannot pass.
  if ! az rest --method post --url "${url}" --body "${body}" --output json |
    jq -e --slurp --arg container "storagecontainer;storage;${vault_resource_group};${storage_account_id##*/}" '
      length == 1 and (.[0] |
        (.containerName | ascii_downcase) == ($container | ascii_downcase) and
        .registrationStatus == "NotRegistered" and .protectedItemsCount == 0 and
        .protectionStatus == "NotProtected" and .vaultId == null and
        .errorCode == null and .errorMessage == null and
        (.acquireStorageAccountLock == null or .acquireStorageAccountLock == "NotAcquire")
      )' > /dev/null; then
    echo "Error: Azure did not confirm that ${storage_account_id} is unregistered and unprotected. Check its backup registration and lock before retrying." >&2
    exit 1
  fi
}

# Azure can return locks at other scopes. Match the level and complete account-level backup lock ID.
# Leave operator locks in place and let Azure refuse any deletion they prevent.
remove_backup_lock() {
  local backup_lock_id="${storage_account_id}/providers/Microsoft.Authorization/locks/AzureBackupProtectionLock"
  local lock_ids lock_id
  if ! lock_ids=$(az lock list --resource "${storage_account_id}" --query "[?level=='CanNotDelete'].id" --output tsv); then
    echo "Error: failed to list resource locks on the workspace storage account. Aborting so the uninstall can be retried." >&2
    exit 1
  fi
  while IFS= read -r lock_id; do
    if [ "${lock_id,,}" == "${backup_lock_id,,}" ]; then
      echo "Deleting resource lock ${lock_id}..."
      if ! az lock delete --ids "${lock_id}" --output none; then
        echo "Error: could not delete lock ${lock_id}. Aborting so the uninstall can be retried." >&2
        exit 1
      fi
    fi
  done <<< "${lock_ids}"
}

# Soft delete keeps deleted file share backup data as share snapshots, and Azure Backup keeps
# its lease on them after the vault is gone. Terraform then cannot delete the share
# (DeleteShareWhenSnapshotLeased). The user asked to delete the backups, so delete each share
# of the workspace storage account together with its leased snapshots.
delete_leased_shares() {
  local shares_url share_names share
  # The management-plane CLI follows nextLink. Finish listing every page before deleting any share.
  if ! share_names=$(az storage share-rm list --storage-account "${storage_account_id}" --query "[].name" --output tsv); then
    echo "Error: failed to list the file shares of the workspace storage account. Aborting so the uninstall can be retried." >&2
    exit 1
  fi
  # A URL without a host uses the Resource Manager endpoint of the current cloud.
  shares_url="${storage_account_id}/fileServices/default/shares"
  while IFS= read -r share; do
    [ -n "${share}" ] || continue
    echo "Deleting file share ${share} with its leased snapshots..."
    if ! az rest --method delete --url "${shares_url}/${share}?api-version=2023-05-01&\$include=leased-snapshots" --output none; then
      echo "Error: could not delete file share ${share}. Aborting so the uninstall can be retried." >&2
      exit 1
    fi
  done <<< "${share_names}"
}

# Return 0 only if Azure answers that it does not find the vault. Return 1 if the vault exists,
# and also if the read fails for another reason, because such a failure does not show that the
# vault is gone. The error of the last read stays in vault_show_error.
vault_is_gone() {
  if vault_show_error="$(az backup vault show --name "${vault_name}" --resource-group "${vault_resource_group}" --output none --only-show-errors 2>&1)"; then
    vault_show_error=""
    return 1
  fi
  resource_is_missing "${vault_show_error}"
}

# Porter runs Terraform destroy after this script succeeds. Verify the group and account
# even if the vault is gone, as Terraform can still manage both resources after a failed delete.
account_present=false
vault_present=false
if owned_resource_exists "Resource group ${vault_resource_group}" az group show --name "${vault_resource_group}"; then
  if storage_account_exists; then
    account_present=true
  fi
  if owned_resource_exists "Recovery Services Vault ${vault_name}" az backup vault show --name "${vault_name}" --resource-group "${vault_resource_group}"; then
    vault_present=true
    echo "Recovery Services Vault ${vault_name} found in resource group ${vault_resource_group}."
  else
    echo "Recovery Services Vault ${vault_name} was not found - no backup items to stop."
  fi
else
  echo "Workspace resource group ${vault_resource_group} was not found. Checking for stale backup resources in Terraform state."
fi

backup_management_types=(AzureStorage AzureIaasVM)

# Only a successful list can confirm that items have gone or entered soft delete.
# Native item names are scoped to containers.
backup_items() {
  local bmt=$1
  # jq --slurp wraps the CLI array. Reject an empty response or multiple documents.
  if ! timeout 60 az backup item list --vault-name "${vault_name}" --resource-group "${vault_resource_group}" \
    --backup-management-type "${bmt}" --output json | jq -ce --slurp '
      if length == 1 and (.[0] | type) == "array" then .[0] else error("Expected a backup item list") end
      | map(
          .properties.isScheduledForDeferredDelete as $deferred
          | if $deferred != null and ($deferred | type) != "boolean" then error("Invalid deferred deletion flag") else . end
          | [.properties.containerName, .name] as $key
          | if any($key[]; type != "string" or length == 0) then error("Missing backup item identity") else . end
          | select($deferred != true)
          | if (.properties.protectionState | type) != "string" then error("Missing protection state") else . end
          | {key: $key, stopped: (.properties.protectionState == "ProtectionStopped")}
        )'; then
    echo "Error: failed to read ${bmt} backup items in vault ${vault_name}. Check the vault before retrying." >&2
    return 1
  fi
}

stop_protection() {
  local bmt=$1 items requested targets container_name item_name attempt
  items=$(backup_items "${bmt}")
  # A stopped item still has data, so an explicit delete must also process it.
  requested=$(jq -c --argjson delete "${delete_backup_data}" \
    '[.[] | select($delete or (.stopped | not)) | .key] | unique' <<< "${items}")
  [ "${requested}" != "[]" ] || return 0
  targets=$(jq -r '.[] | @tsv' <<< "${requested}")
  while IFS=$'\t' read -r container_name item_name; do
    for attempt in $(seq 1 5); do
      echo "Disabling protection for '${item_name}' (delete-backup-data=${delete_backup_data}, attempt ${attempt})..."
      if timeout 600 az backup protection disable --vault-name "${vault_name}" --resource-group "${vault_resource_group}" \
        --backup-management-type "${bmt}" --container-name "${container_name}" --item-name "${item_name}" \
        --delete-backup-data "${delete_backup_data}" --yes --output none; then
        break
      elif [ "$?" -eq 124 ]; then
        echo "Error: disabling protection for '${item_name}' timed out. Check the job before retrying." >&2
        exit 1
      fi
      if [ "${attempt}" -eq 5 ]; then
        echo "Error: could not disable protection for '${item_name}' after ${attempt} attempts. Aborting so the uninstall can be retried." >&2
        exit 1
      fi
      sleep 15
    done
  done <<< "${targets}"

  # The CLI can return before the backup job finishes. Poll without repeating an
  # accepted request. Retention requires the same items to be present and stopped.
  for attempt in $(seq 1 20); do
    items=$(backup_items "${bmt}")
    if jq -e --argjson delete "${delete_backup_data}" --argjson requested "${requested}" '
      if $delete then length == 0
      else all(.[]; .stopped) and (($requested - map(.key)) == []) end' <<< "${items}" > /dev/null; then
      return 0
    fi
    if [ "${attempt}" -lt 20 ]; then
      sleep 15
    fi
  done
  echo "Error: Azure did not confirm the requested ${bmt} backup state. Check the backup jobs before retrying." >&2
  exit 1
}

if [ "${vault_present}" == "true" ]; then
  if [ "${DELETE_BACKUPS}" == "true" ]; then
    delete_backup_data="true"
    echo "Stopping protection and deleting the backup data and vault."
  else
    delete_backup_data="false"
    echo "Stopping protection and retaining the recovery points and vault."
  fi
  for bmt in "${backup_management_types[@]}"; do
    stop_protection "${bmt}"
  done
fi

pushd terraform > /dev/null

terraform init -input=false -backend=true -reconfigure \
  -backend-config="resource_group_name=${MGMT_RESOURCE_GROUP_NAME}" \
  -backend-config="storage_account_name=${MGMT_STORAGE_ACCOUNT_NAME}" \
  -backend-config="container_name=${TF_STATE_CONTAINER_NAME}" \
  -backend-config="key=${TRE_ID}-ws-${WORKSPACE_ID}"

# A file share recovery point is a snapshot of the share. Azure Backup leases the snapshot,
# so a delete of the share fails with DeleteShareWhenSnapshotLeased. A destroy of the
# network rules opens the account to all networks. With customer-managed keys the account
# also needs its key, the identity and the role of that identity on the key store.
lock_wait="terraform_data.wait_for_backup_cleanup[0]"
retained_storage=(
  "azurerm_storage_account.stg"
  "azapi_resource.shared_storage"
  "azurerm_storage_container.stgcontainer"
  "azurerm_storage_account_network_rules.stgrules"
  "${lock_wait}"
  "azurerm_user_assigned_identity.encryption_identity[0]"
  "azurerm_role_assignment.kv_encryption_key_user[0]"
  "azurerm_key_vault_key.encryption_key[0]"
)

backup_resources=(
  "azurerm_backup_protected_file_share.file_share[0]"
  "azurerm_backup_container_storage_account.storage_account[0]"
  "module.backup[0].azurerm_backup_policy_file_share.file_share_policy"
  "module.backup[0].azurerm_backup_policy_vm.vm_policy"
  "module.backup[0].azurerm_recovery_services_vault.vault"
)

remove_from_state() {
  local state resource
  state="$(terraform state list)"
  for resource in "$@"; do
    if grep -qxF "${resource}" <<< "${state}"; then
      echo "Removing ${resource} from the Terraform state..."
      terraform state rm "${resource}"
    fi
  done
}

if [ "${vault_present}" == "true" ] && [ "${DELETE_BACKUPS}" == "true" ]; then
  # Unregister the backup containers and delete the vault (retried because the
  # unregister can briefly return CloudInternalError), then let Terraform destroy the
  # rest of the workspace including its resource group.
  vault_url="https://management.azure.com/subscriptions/${subscription_id}/resourceGroups/${vault_resource_group}/providers/Microsoft.RecoveryServices/vaults/${vault_name}?api-version=2025-08-01"
  for _ in $(seq 1 20); do
    for bmt in "${backup_management_types[@]}"; do
      for container in $(az backup container list --vault-name "${vault_name}" --resource-group "${vault_resource_group}" \
        --backup-management-type "${bmt}" --query "[?properties.registrationStatus=='Registered'].name" --output tsv 2>/dev/null || true); do
        echo "Unregistering backup container '${container}'..."
        az backup container unregister --vault-name "${vault_name}" --resource-group "${vault_resource_group}" \
          --backup-management-type "${bmt}" --container-name "${container}" --yes --output none 2>/dev/null || true
      done
    done
    az rest --method delete --url "${vault_url}" --output none 2>/dev/null || true
    # A read that fails for a reason other than 'not found' does not show that the vault is
    # gone. The loop then continues, so the shares and the Terraform state stay as they are.
    if vault_is_gone; then
      vault_present=false
      echo "Recovery Services Vault ${vault_name} deleted."
      break
    fi
    sleep 15
  done
  if [ "${vault_present}" == "true" ]; then
    echo "Error: Recovery Services Vault ${vault_name} could not be deleted." >&2
    if [ -n "${vault_show_error}" ]; then
      echo "The last read of the vault failed, so Azure did not confirm the delete: ${vault_show_error}" >&2
    fi
    exit 1
  fi
  # Recheck ownership after waiting for Azure to delete the vault.
  account_present=true
  storage_account_exists || account_present=false
fi

if [ "${vault_present}" != "true" ]; then
  # A retry can start after vault deletion but before share or state cleanup. Only forget
  # the backup resources once any requested share deletion has succeeded.
  if [ "${account_present}" != "true" ]; then
    # The destroy provisioner would list locks on the missing account, even if its group is gone.
    backup_resources+=("${lock_wait}")
  elif [ "${DELETE_BACKUPS}" == "true" ]; then
    # Check after vault deletion and on retries, even if there is no lock.
    confirm_unregistered_storage
    remove_backup_lock
    delete_leased_shares
  else
    # A previous retain can have detached the account. Never unlock detached storage.
    tracked=$(terraform state list)
    if grep -qxF "azurerm_storage_account.stg" <<< "${tracked}"; then
      confirm_unregistered_storage
      remove_backup_lock
    elif grep -qxF -e "azurerm_resource_group.ws" -e "azapi_resource.shared_storage" <<< "${tracked}"; then
      # Terraform can still delete the whole group or the share.
      confirm_unregistered_storage
    fi
  fi
  remove_from_state "${backup_resources[@]}"
  popd > /dev/null
  echo "Vault absent. Terraform will destroy the remaining workspace resources it manages."
else
  # The network rules keep their values when Terraform stops their management. With local
  # debugging on, the default action is Allow. So set Deny before the removal from the state.
  # Azure Backup restores through the Azure services bypass.
  if storage_account_exists; then
    echo "Setting the default network action of the retained storage account to Deny..."
    if ! az storage account update --ids "${storage_account_id}" --default-action Deny --bypass AzureServices --output none; then
      echo "Error: could not set the default network action of the retained storage account to Deny. Aborting so the uninstall can be retried." >&2
      exit 1
    fi
  fi
  remove_from_state "${backup_resources[@]}" "azurerm_resource_group.ws" "${retained_storage[@]}"
  popd > /dev/null
  echo "Backup resources retained. Terraform will delete the other workspace resources and leave the vault, the storage account and their resource group in place."
fi
