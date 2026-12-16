"""Back up and restore the shared file share of a test-created workspace through Azure Resource Manager."""

import asyncio
from datetime import datetime, timedelta, timezone
import logging
import re

from e2e_tests.resources.sql_probe import ARM

BACKUP_API = "2023-04-01"
GROUP_API = "2021-04-01"
LOCK_API = "2020-05-01"
STORAGE_API = "2023-05-01"
FILE_DATA_PRIVILEGED_CONTRIBUTOR = "69566ab7-960f-475b-8e7c-b3118f30c6bd"
SHARE = "vm-shared-storage"
FINISHED_JOB_STATES = {"Completed", "CompletedWithWarnings", "Failed", "Cancelled"}
REFUSED = 400
# The error code of the HTTP 400 that Azure gives for each change while soft delete stays on.
# The codes are from the Azure activity log of live runs.
SOFT_DELETE_CHANGE_REFUSED = "BMSUserErrorDisablingSoftDeleteStateNotAllowed"
CONTAINER_UNREGISTER_REFUSED = "BMSUserErrorContainerHasDatasources"
VAULT_DELETE_REFUSED = "BMSUserErrorVaultDeletionNotAllowed"
TRANSIENT = (429, 500, 502, 503, 504)
CHANGE_ATTEMPTS = 5
LOGGER = logging.getLogger(__name__)


def names(workspace_id, tre_id):
    short_id = workspace_id[-4:]
    return {
        "group": f"rg-{tre_id}-ws-{short_id}",
        "vault": f"arsv-{tre_id}-ws-{short_id}",
        "account": f"stgws{short_id}",
    }


async def start_job(arm, path, body):
    """POST a backup or restore request and return the ID of the job that Azure Backup starts for it."""
    token = await asyncio.to_thread(arm.credential.get_token, f"{ARM}/.default")
    headers = {"Authorization": f"Bearer {token.token}"}
    response = await arm.client.post(f"{ARM}{path}", params={"api-version": BACKUP_API}, headers=headers, json=body)
    if response.status_code != 202:
        raise RuntimeError(f"ARM POST {path} failed with HTTP {response.status_code}")
    result = await wait_for_operation(arm, response)
    job_id = result.get("properties", {}).get("jobId")
    if result.get("status") != "Succeeded" or not job_id:
        raise AssertionError("Azure Backup did not start a job")
    return job_id


async def wait_for_operation(arm, response):
    """Wait for an Azure Backup operation. A Location result can be a resource or HTTP 204."""
    operation = response.headers.get("Azure-AsyncOperation")
    status_url = operation or response.headers.get("Location", "")
    if not status_url.lower().startswith(f"{ARM}/"):
        raise RuntimeError("Expected an Azure Resource Manager operation URL")
    async with asyncio.timeout(10 * 60):
        while True:
            await asyncio.sleep(10)
            token = await asyncio.to_thread(arm.credential.get_token, f"{ARM}/.default")
            status = await arm.client.get(status_url, headers={"Authorization": f"Bearer {token.token}"})
            if status.status_code == 202:
                continue
            if not operation and status.status_code == 204:
                return {}
            if status.status_code != 200:
                raise RuntimeError(f"Backup operation status failed with HTTP {status.status_code}")
            result = status.json()
            if result.get("status") == "InProgress":
                continue
            if (operation or "status" in result) and result.get("status") != "Succeeded":
                raise RuntimeError("Azure Backup operation did not succeed")
            return result


async def wait_for_job(arm, vault_id, job_id, minutes=45):
    async with asyncio.timeout(minutes * 60):
        while True:
            job = await arm.request("GET", f"{vault_id}/backupJobs/{job_id}", BACKUP_API)
            state = job.get("properties", {}).get("status")
            if state in FINISHED_JOB_STATES:
                if state != "Completed":
                    raise AssertionError(f"Azure Backup job {job_id} ended as {state}")
                return job
            await asyncio.sleep(30)


def arm_id(resource_id):
    """Azure Backup returns IDs that start with /Subscriptions/. The ARM client accepts /subscriptions/ only."""
    prefix = "/subscriptions/"
    return prefix + resource_id[len(prefix) :] if resource_id.lower().startswith(prefix) else resource_id


async def file_share_items(arm, vault_id):
    items = await arm.request(
        "GET",
        f"{vault_id}/backupProtectedItems",
        BACKUP_API,
        query={"$filter": "backupManagementType eq 'AzureStorage'"},
    )
    if items.get("nextLink"):
        raise RuntimeError("The file share list is incomplete for this test vault")
    return [{**item, "id": arm_id(item["id"])} for item in items["value"]]


async def protected_share(arm, vault_id):
    shares = [item for item in await file_share_items(arm, vault_id) if item["properties"].get("friendlyName") == SHARE]
    if len(shares) != 1:
        raise AssertionError(f"Expected one protected file share in the vault, found {len(shares)}")
    return shares[0]


async def back_up_now(arm, vault_id, item_id):
    expiry = (datetime.now(timezone.utc) + timedelta(days=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
    body = {"properties": {"objectType": "AzureFileShareBackupRequest", "recoveryPointExpiryTimeInUTC": expiry}}
    await wait_for_job(arm, vault_id, await start_job(arm, f"{item_id}/backup", body))


async def recovery_points(arm, item_id):
    points = (await arm.request("GET", f"{item_id}/recoveryPoints", BACKUP_API)).get("value", [])
    return sorted(points, key=lambda point: point["properties"].get("recoveryPointTime", ""))


async def restore_file(arm, vault_id, item_id, point_name, account_id, path):
    body = {
        "properties": {
            "objectType": "AzureFileShareRestoreRequest",
            "recoveryType": "OriginalLocation",
            "sourceResourceId": account_id,
            "copyOptions": "Overwrite",
            "restoreRequestType": "ItemLevelRestore",
            "restoreFilePaths": [{"path": path, "fileSpecType": "File"}],
        }
    }
    job_id = await start_job(arm, f"{item_id}/recoveryPoints/{point_name}/restore", body)
    await wait_for_job(arm, vault_id, job_id)


async def wait_until_gone(arm, resource_id, api_version, minutes):
    async with asyncio.timeout(minutes * 60):
        while await arm.request("GET", resource_id, api_version, missing_ok=True) is not None:
            await asyncio.sleep(30)


def error_code(response):
    """Return the Azure error code of a response, or None. The message text of the error stays out of the log."""
    try:
        code = response.json()["error"]["code"]
    except (ValueError, KeyError, TypeError):
        return None
    return code if isinstance(code, str) and code else None


async def change_backup(arm, method, resource_id, refusal=None, body=None):
    """Return the ARM response or None for a recognised refusal.

    A refusal is HTTP 400 with the error code in refusal. HTTP 400 with another error code, or without an error
    code, is not a refusal. HTTP 429 and server errors get new attempts. Any other error stops the clean-up, so
    that it does not look like a refusal. The ARM client does not give the status or the error code of a failed
    request, so this uses the HTTP client.
    """
    if not resource_id.startswith("/subscriptions/") or any(char in resource_id for char in "?#"):
        raise ValueError("Expected an ARM resource ID")
    for attempt in range(1, CHANGE_ATTEMPTS + 1):
        token = await asyncio.to_thread(arm.credential.get_token, f"{ARM}/.default")
        response = await arm.client.request(
            method,
            f"{ARM}{resource_id}",
            params={"api-version": BACKUP_API},
            headers={"Authorization": f"Bearer {token.token}"},
            json=body,
        )
        if response.status_code not in TRANSIENT or attempt == CHANGE_ATTEMPTS:
            break
        LOGGER.warning(
            "ARM %s %s got HTTP %d, attempt %d. Trying again.", method, resource_id, response.status_code, attempt
        )
        await asyncio.sleep(30)
    if response.status_code == REFUSED and refusal:
        code = error_code(response)
        if code != refusal:
            found = f"the error code {code}" if code else "no error code"
            raise RuntimeError(
                f"ARM {method} {resource_id} failed with HTTP {REFUSED} and {found}. Only {refusal} is a refusal."
            )
        LOGGER.warning("Azure refused ARM %s %s with HTTP %d and the error code %s", method, resource_id, REFUSED, code)
        return None
    # A delete of a resource that is already gone gets HTTP 404.
    if response.status_code not in (200, 201, 202, 204) and (method, response.status_code) != ("DELETE", 404):
        raise RuntimeError(f"ARM {method} {resource_id} failed with HTTP {response.status_code}")
    return response


async def soft_delete_turned_off(arm, vault_id):
    """Try to turn off soft delete. Azure refuses this for some vaults, for example with enhanced security on."""
    config_id = f"{vault_id}/backupconfig/vaultconfig"
    body = {"properties": {"softDeleteFeatureState": "Disabled"}}
    await change_backup(arm, "PATCH", config_id, SOFT_DELETE_CHANGE_REFUSED, body)
    # The read shows the result, also after a refusal.
    config = await arm.request("GET", config_id, BACKUP_API)
    return config["properties"]["softDeleteFeatureState"] == "Disabled"


async def delete_if_azure_allows(arm, resource_id, minutes, refusal):
    """Delete a backup resource. Return False only if Azure refuses the delete with the error code in refusal.

    Any other error, and an accepted delete that does not end in time, stops the clean-up.
    """
    if await change_backup(arm, "DELETE", resource_id, refusal) is None:
        return False
    await wait_until_gone(arm, resource_id, BACKUP_API, minutes)
    return True


async def delete_file_share_item(arm, item, soft_delete):
    """Confirm deletion or return the UTC expiry of a verified soft-deleted item."""
    item_id = item["id"]
    async with asyncio.timeout(15 * 60):
        if item["properties"].get("isScheduledForDeferredDelete") is not True:
            response = await change_backup(arm, "DELETE", item_id)
            if response.status_code == 202:
                await wait_for_operation(arm, response)
        # A successful request can precede the actual state change. A stopped item still keeps its data.
        while True:
            current = await arm.request("GET", item_id, BACKUP_API, missing_ok=True)
            if current is None:
                return None
            properties = current.get("properties", {})
            if soft_delete and properties.get("isScheduledForDeferredDelete") is True:
                try:
                    expiry = datetime.fromisoformat(properties["deferredDeleteTimeInUTC"])
                except (KeyError, ValueError, TypeError):
                    raise RuntimeError("Azure Backup returned no valid deferred deletion time") from None
                if expiry.tzinfo is None:
                    raise RuntimeError("Azure Backup returned a deferred deletion time without a time zone")
                return expiry.astimezone(timezone.utc)
            await asyncio.sleep(30)


async def confirm_unregistered_storage(arm, account_id, location, container_name):
    """A missing workspace vault or container does not rule out protection by another vault."""
    if not isinstance(location, str) or not re.fullmatch(r"[A-Za-z0-9-]+", location):
        raise RuntimeError("Cannot check Azure Backup registration without the storage account region")
    subscription_id = account_id.split("/")[2]
    path = f"/subscriptions/{subscription_id}/providers/Microsoft.RecoveryServices/locations/{location}/backupStatus"
    body = {"resourceType": "AzureFileShare", "resourceId": account_id, "poLogicalName": SHARE}
    status = await arm.request("POST", path, BACKUP_API, body=body)
    if (
        not isinstance(status, dict)
        or not isinstance(status.get("containerName"), str)
        or status["containerName"].lower() != container_name.lower()
        or status.get("registrationStatus") != "NotRegistered"
        or status.get("protectionStatus") != "NotProtected"
        or type(status.get("protectedItemsCount")) is not int
        or status["protectedItemsCount"] != 0
        or status.get("vaultId") is not None
        or status.get("errorCode") is not None
        or status.get("errorMessage") is not None
        or status.get("acquireStorageAccountLock") not in (None, "NotAcquire")
    ):
        raise RuntimeError(f"Azure did not confirm that {account_id} is unregistered and unprotected")


async def remove_retained_backup(arm, workspace_id, group_id, vault_id, account_id):
    """Delete the vault and the resource group that a retained-backup uninstall keeps on purpose."""
    group = await arm.request("GET", group_id, GROUP_API, missing_ok=True)
    if group is None:
        return
    vault = await arm.request("GET", vault_id, BACKUP_API, missing_ok=True)
    account = await arm.request("GET", account_id, STORAGE_API, missing_ok=True)
    # The names have only the last four characters of the workspace ID, so another workspace can have them.
    # Terraform gives the tre_workspace_id tag to each of these resources when it creates them. So stop before
    # the first change if a resource does not have the tag of this workspace.
    for resource_id, resource in ((group_id, group), (vault_id, vault), (account_id, account)):
        if resource is not None and (resource.get("tags") or {}).get("tre_workspace_id") != workspace_id:
            raise AssertionError(f"{resource_id} does not have the tag tre_workspace_id={workspace_id}")
    # Use the same container name as the registration step in the base workspace's storage.tf.
    group_name = group_id.rsplit("/", 1)[-1]
    account_name = account_id.rsplit("/", 1)[-1]
    container_name = f"StorageContainer;storage;{group_name};{account_name}"
    container = f"{vault_id}/backupFabrics/Azure/protectionContainers/{container_name}"
    registration = None
    items = []
    if vault is not None:
        # A failed install can register the storage account before it protects a share.
        registration = await arm.request("GET", container, BACKUP_API, missing_ok=True)
        if registration is not None:
            properties = registration.get("properties") or {}
            if (
                (registration.get("id") or "").lower() != container.lower()
                or (properties.get("sourceResourceId") or "").lower() != account_id.lower()
                or properties.get("registrationStatus") != "Registered"
            ):
                raise RuntimeError("Expected a registered backup container for the workspace storage account")
        items = await file_share_items(arm, vault_id)
        for item in items:
            if item["id"].rsplit("/", 1)[0].lower() != f"{container}/protectedItems".lower():
                raise RuntimeError("Expected a protected item for the workspace storage account")
            if registration is None and item["properties"].get("isScheduledForDeferredDelete") is not True:
                raise RuntimeError("Missing backup container for a protected file share")
    if account is not None and registration is None:
        await confirm_unregistered_storage(arm, account_id, account.get("location"), container_name)

    vault_kept = False
    expiries = []
    if vault is not None:
        soft_delete = not await soft_delete_turned_off(arm, vault_id)
        for item in items:
            expiry = await delete_file_share_item(arm, item, soft_delete)
            if expiry is not None:
                expiries.append(expiry)
        if registration is not None:
            if soft_delete:
                # The workspace delete unregisters the container before the vault delete, also with soft delete on.
                await delete_if_azure_allows(arm, container, 10, CONTAINER_UNREGISTER_REFUSED)
            else:
                await arm.request("DELETE", container, BACKUP_API, missing_ok=True)
                await wait_until_gone(arm, container, BACKUP_API, 15)
        if soft_delete:
            vault_kept = not await delete_if_azure_allows(arm, vault_id, 10, VAULT_DELETE_REFUSED)
            if vault_kept and not expiries:
                raise RuntimeError("Azure refused vault deletion without a confirmed deferred deletion")
        else:
            await arm.request("DELETE", vault_id, BACKUP_API, missing_ok=True)
            await wait_until_gone(arm, vault_id, BACKUP_API, 15)
    # Leave operator locks in place even if they prevent the account or group deletion.
    if account is not None:
        lock_id = f"{account_id}/providers/Microsoft.Authorization/locks/AzureBackupProtectionLock"
        lock = await arm.request("GET", lock_id, LOCK_API, missing_ok=True)
        if lock is not None:
            if lock["id"].lower() != lock_id.lower() or lock["properties"]["level"] != "CanNotDelete":
                raise RuntimeError("Unexpected lock on the retained storage account")
            await arm.request("DELETE", lock_id, LOCK_API, missing_ok=True)
    if vault_kept:
        if account is not None:
            await arm.request("DELETE", account_id, STORAGE_API, missing_ok=True)
            await wait_until_gone(arm, account_id, STORAGE_API, 15)
        delete_after = (max(expiries) + timedelta(days=1)).date().isoformat()
        await arm.request(
            "PATCH",
            f"{group_id}/providers/Microsoft.Resources/tags/default",
            GROUP_API,
            body={"operation": "Merge", "properties": {"tags": {"e2e_delete_after": delete_after}}},
        )
        LOGGER.warning("Soft delete keeps vault %s. Delete %s after %s.", vault_id, group_id, delete_after)
        return
    await arm.request("DELETE", group_id, GROUP_API, missing_ok=True)
    await wait_until_gone(arm, group_id, GROUP_API, 30)
