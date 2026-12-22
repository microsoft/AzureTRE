import asyncio
from datetime import datetime, timedelta, UTC
from services.logging import logger

from azure.core.exceptions import ResourceNotFoundError
from azure.storage.blob import generate_container_sas, ContainerSasPermissions, BlobServiceClient
from fastapi import HTTPException, status
from core import config, credentials
from models.domain.airlock_request import (
    AirlockRequest,
    AirlockRequestSortField,
    AirlockRequestStatus,
    AirlockRequestType,
    AirlockReviewUserResource,
    AirlockReviewDecision,
    AirlockActions,
    AirlockFile,
    AirlockReview,
)
from models.domain.authentication import User
from models.domain.workspace import Workspace
from models.domain.user_resource import UserResource
from models.domain.operation import Operation
from models.domain.resource import ResourceType
from models.domain.workspace_service import WorkspaceService
from models.schemas.airlock_request import AirlockReviewInCreate
from models.schemas.airlock_request import AirlockRequestWithAllowedUserActions
from models.schemas.resource import ResourcePatch
from typing import Tuple, List, Optional, Union
from models.schemas.user_resource import UserResourceInCreate
from services.azure_resource_status import get_azure_resource_status
from services.airlock_storage_helper import get_container_name_for_request
from services.authentication import get_aad_service

from resources import strings, constants

from api.routes.resource_helpers import save_and_deploy_resource, send_uninstall_message, update_user_resource

from db.repositories.user_resources import UserResourceRepository
from db.repositories.workspace_services import WorkspaceServiceRepository
from db.repositories.workspaces import WorkspaceRepository
from db.repositories.operations import OperationRepository
from db.repositories.airlock_requests import AirlockRequestRepository, _UNSET
from db.repositories.resource_templates import ResourceTemplateRepository
from db.repositories.resources_history import ResourceHistoryRepository

from collections import defaultdict
from event_grid.event_sender import send_status_changed_event, send_airlock_notification_event

STORAGE_ENDPOINT = config.STORAGE_ENDPOINT_SUFFIX


def can_modify_airlock_request(user: User, airlock_request: AirlockRequest) -> bool:
    return "WorkspaceOwner" in user.roles or (
        "WorkspaceResearcher" in user.roles and bool(user.id) and airlock_request.createdBy.get("id") == user.id
    )


def validate_user_can_modify_airlock_request(user: User, airlock_request: AirlockRequest):
    if not can_modify_airlock_request(user, airlock_request):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=strings.AIRLOCK_REQUEST_NOT_OWNED)


def validate_user_allowed_to_access_storage_account(user: User, airlock_request: AirlockRequest):
    allowed_roles = []

    if airlock_request.status == AirlockRequestStatus.InReview:
        allowed_roles = ["AirlockManager", "WorkspaceOwner"]
    else:
        allowed_roles = ["WorkspaceResearcher", "WorkspaceOwner"]

    if not _user_has_one_of_roles(user=user, roles=allowed_roles):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=strings.AIRLOCK_UNAUTHORIZED_TO_SA)

    if airlock_request.status == AirlockRequestStatus.Draft:
        validate_user_can_modify_airlock_request(user, airlock_request)

    return


def validate_request_status(airlock_request: AirlockRequest):
    if airlock_request.status in [
        AirlockRequestStatus.ApprovalInProgress,
        AirlockRequestStatus.RejectionInProgress,
        AirlockRequestStatus.BlockingInProgress,
    ]:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=strings.AIRLOCK_REQUEST_IN_PROGRESS)
    elif airlock_request.status in [AirlockRequestStatus.Cancelled, AirlockRequestStatus.Revoked]:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=strings.AIRLOCK_REQUEST_IS_CANCELED)
    elif airlock_request.status in [
        AirlockRequestStatus.Failed,
        AirlockRequestStatus.Rejected,
        AirlockRequestStatus.Blocked,
    ]:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=strings.AIRLOCK_REQUEST_UNACCESSIBLE)
    else:
        return


def get_required_permission(airlock_request: AirlockRequest) -> ContainerSasPermissions:
    if airlock_request.status == AirlockRequestStatus.Draft:
        return ContainerSasPermissions(read=True, write=True, list=True, delete=True)
    else:
        return ContainerSasPermissions(read=True, list=True)


def get_account_by_request(airlock_request: AirlockRequest, workspace: Workspace) -> str:
    """Resolve storage account name for v1 (legacy per-stage) airlock requests."""
    tre_id = config.TRE_ID
    short_workspace_id = workspace.id[-4:]
    if airlock_request.type == constants.IMPORT_TYPE:
        if airlock_request.status == AirlockRequestStatus.Draft:
            return constants.STORAGE_ACCOUNT_NAME_IMPORT_EXTERNAL.format(tre_id)
        elif airlock_request.status == AirlockRequestStatus.Submitted:
            return constants.STORAGE_ACCOUNT_NAME_IMPORT_INPROGRESS.format(tre_id)
        elif airlock_request.status == AirlockRequestStatus.InReview:
            return constants.STORAGE_ACCOUNT_NAME_IMPORT_INPROGRESS.format(tre_id)
        elif airlock_request.status == AirlockRequestStatus.Approved:
            return constants.STORAGE_ACCOUNT_NAME_IMPORT_APPROVED.format(short_workspace_id)
        elif airlock_request.status == AirlockRequestStatus.Rejected:
            return constants.STORAGE_ACCOUNT_NAME_IMPORT_REJECTED.format(tre_id)
        elif airlock_request.status == AirlockRequestStatus.Blocked:
            return constants.STORAGE_ACCOUNT_NAME_IMPORT_BLOCKED.format(tre_id)
    else:
        if airlock_request.status == AirlockRequestStatus.Draft:
            return constants.STORAGE_ACCOUNT_NAME_EXPORT_INTERNAL.format(short_workspace_id)
        elif airlock_request.status == AirlockRequestStatus.Submitted:
            return constants.STORAGE_ACCOUNT_NAME_EXPORT_INPROGRESS.format(short_workspace_id)
        elif airlock_request.status == AirlockRequestStatus.InReview:
            return constants.STORAGE_ACCOUNT_NAME_EXPORT_INPROGRESS.format(short_workspace_id)
        elif airlock_request.status == AirlockRequestStatus.Approved:
            return constants.STORAGE_ACCOUNT_NAME_EXPORT_APPROVED.format(tre_id)
        elif airlock_request.status == AirlockRequestStatus.Rejected:
            return constants.STORAGE_ACCOUNT_NAME_EXPORT_REJECTED.format(short_workspace_id)
        elif airlock_request.status == AirlockRequestStatus.Blocked:
            return constants.STORAGE_ACCOUNT_NAME_EXPORT_BLOCKED.format(short_workspace_id)


def get_airlock_request_container_sas_token(
    airlock_request: AirlockRequest, account_name: str, signer_client_id: str = ""
):
    # Workspace-global SAS tokens use the workspace signer for ABAC isolation.
    global_account_name = constants.STORAGE_ACCOUNT_NAME_AIRLOCK_WORKSPACE_GLOBAL.format(config.TRE_ID)
    if signer_client_id and account_name == global_account_name:
        credential = credentials.get_airlock_signer_credential(signer_client_id, config.AAD_TENANT_ID)
    else:
        credential = credentials.get_credential()

    blob_service_client = BlobServiceClient(account_url=get_account_url(account_name), credential=credential)

    start = datetime.now(UTC) - timedelta(minutes=15)
    expiry = datetime.now(UTC) + timedelta(hours=config.AIRLOCK_SAS_TOKEN_EXPIRY_PERIOD_IN_HOURS)

    try:
        udk = blob_service_client.get_user_delegation_key(key_start_time=start, key_expiry_time=expiry)
    except Exception:
        raise Exception(
            f"Failed getting user delegation key, has the signing identity been granted 'Storage Blob Data Contributor' access to the storage account {account_name}?"
        )

    required_permission = get_required_permission(airlock_request)
    container_name = (
        get_container_name_for_request(airlock_request.id, airlock_request.status)
        if airlock_request.airlock_version >= 2
        else airlock_request.id
    )

    token = generate_container_sas(
        container_name=container_name,
        account_name=account_name,
        user_delegation_key=udk,
        permission=required_permission,
        start=start,
        expiry=expiry,
    )

    return "https://{}.blob.{}/{}?{}".format(account_name, STORAGE_ENDPOINT, container_name, token)


def get_account_url(account_name: str) -> str:
    return f"https://{account_name}.blob.{STORAGE_ENDPOINT}/"


def _delete_container(account_name: str, container_name: str, credential) -> bool:
    blob_service_client = BlobServiceClient(account_url=get_account_url(account_name), credential=credential)
    try:
        blob_service_client.get_container_client(container_name).delete_container()
        return True
    except ResourceNotFoundError:
        return False


async def delete_workspace_airlock_containers(
    workspace: Workspace, airlock_request_repo: AirlockRequestRepository
) -> None:
    """Delete shared containers without blocking workspace deletion on failures."""
    # Version changes cannot leave v1 data attached to a v2 workspace.
    if workspace.properties.get("airlock_version", 1) < 2:
        return

    request_ids = await airlock_request_repo.get_data_retaining_airlock_request_ids_for_workspace(workspace.id)
    if not request_ids:
        return

    core_account = constants.STORAGE_ACCOUNT_NAME_AIRLOCK_CORE.format(config.TRE_ID)
    global_account = constants.STORAGE_ACCOUNT_NAME_AIRLOCK_WORKSPACE_GLOBAL.format(config.TRE_ID)
    signer_client_id = workspace.properties.get("airlock_signer_client_id", "")

    deleted = 0
    failed = []
    for request_id in request_ids:
        # A request may still be in draft, so both container names are candidates.
        for container_name in (request_id, f"{request_id}{constants.DRAFT_CONTAINER_SUFFIX}"):
            # Status does not identify which shared account holds the container.
            for account_name in (core_account, global_account):
                # Workspace-global access uses the workspace signer.
                credential = (
                    credentials.get_airlock_signer_credential(signer_client_id, config.AAD_TENANT_ID)
                    if signer_client_id and account_name == global_account
                    else credentials.get_credential()
                )
                try:
                    if await asyncio.to_thread(_delete_container, account_name, container_name, credential):
                        deleted += 1
                except Exception:
                    logger.exception(f"Failed deleting airlock container {container_name} from {account_name}")
                    failed.append(request_id)

    logger.info(f"Deleted {deleted} airlock container(s) for workspace {workspace.id}")
    if failed:
        logger.error(
            f"Could not delete airlock containers for workspace {workspace.id}, request ids: {sorted(set(failed))}"
        )


async def review_airlock_request(
    airlock_review_input: AirlockReviewInCreate,
    airlock_request: AirlockRequest,
    user: User,
    workspace: Workspace,
    airlock_request_repo: AirlockRequestRepository,
    user_resource_repo: UserResourceRepository,
    workspace_service_repo,
    operation_repo: WorkspaceServiceRepository,
    resource_template_repo: ResourceTemplateRepository,
    resource_history_repo: ResourceHistoryRepository,
) -> AirlockRequest:
    airlock_review = airlock_request_repo.create_airlock_review_item(airlock_review_input, user)
    # Store review with new status in cosmos, and send status_changed event
    if airlock_review.reviewDecision.value == AirlockReviewDecision.Approved:
        review_status = AirlockRequestStatus.ApprovalInProgress
    elif airlock_review.reviewDecision.value == AirlockReviewDecision.Rejected:
        review_status = AirlockRequestStatus.RejectionInProgress

    updated_airlock_request = await update_and_publish_event_airlock_request(
        airlock_request=airlock_request,
        airlock_request_repo=airlock_request_repo,
        updated_by=user,
        workspace=workspace,
        new_status=review_status,
        airlock_review=airlock_review,
    )

    # If there was a VM created for the request, clean it up as it will no longer be needed
    # In this request, we aren't returning the operations for clean up of VMs,
    # however the operations still will be saved in the DB and displayed on the UI as normal.
    _ = await delete_all_review_user_resources(
        airlock_request=airlock_request,
        user_resource_repo=user_resource_repo,
        workspace_service_repo=workspace_service_repo,
        resource_template_repo=resource_template_repo,
        operations_repo=operation_repo,
        resource_history_repo=resource_history_repo,
        user=user,
    )

    return updated_airlock_request


def get_airlock_container_link(airlock_request: AirlockRequest, user, workspace):
    validate_user_allowed_to_access_storage_account(user, airlock_request)
    validate_request_status(airlock_request)

    if airlock_request.airlock_version >= 2:
        from services.airlock_storage_helper import get_storage_account_name_for_request

        tre_id = config.TRE_ID
        account_name = get_storage_account_name_for_request(
            request_type=airlock_request.type.value, status=airlock_request.status, tre_id=tre_id
        )
    else:
        account_name = get_account_by_request(airlock_request, workspace)

    signer_client_id = (
        workspace.properties.get("airlock_signer_client_id", "") if airlock_request.airlock_version >= 2 else ""
    )
    return get_airlock_request_container_sas_token(airlock_request, account_name, signer_client_id)


async def create_review_vm(
    airlock_request: AirlockRequest,
    user: User,
    workspace: Workspace,
    workspace_repo: WorkspaceRepository,
    user_resource_repo: UserResourceRepository,
    workspace_service_repo: WorkspaceServiceRepository,
    operation_repo: OperationRepository,
    airlock_request_repo: AirlockRequestRepository,
    resource_template_repo: ResourceTemplateRepository,
    resource_history_repo: ResourceHistoryRepository,
) -> Tuple[UserResource, Operation]:
    if airlock_request.type == AirlockRequestType.Import:
        config = workspace.properties["airlock_review_config"]["import"]
        review_workspace_id = config["import_vm_workspace_id"]
        review_workspace_service_id = config["import_vm_workspace_service_id"]
        user_resource_template_name = config["import_vm_user_resource_template_name"]
    else:
        assert airlock_request.type == AirlockRequestType.Export
        config = workspace.properties["airlock_review_config"]["export"]
        review_workspace_id = workspace.id
        review_workspace_service_id = config["export_vm_workspace_service_id"]
        user_resource_template_name = config["export_vm_user_resource_template_name"]

    # Check whether the user already has a healthy VM deployed for the request
    resource_already_exists = user.id in airlock_request.reviewUserResources
    if resource_already_exists:
        existing_resource = airlock_request.reviewUserResources[user.id]
        existing_resource = await user_resource_repo.get_user_resource_by_id(
            workspace_id=existing_resource.workspaceId,
            service_id=existing_resource.workspaceServiceId,
            resource_id=existing_resource.userResourceId,
        )
        logger.info("User already has an existing review resource")
        await _handle_existing_review_resource(
            existing_resource,
            user,
            user_resource_repo,
            workspace_service_repo,
            operation_repo,
            resource_template_repo,
            resource_history_repo,
        )

    # Create the VM
    user_resource, operation = await _deploy_vm(
        airlock_request,
        user,
        workspace,
        review_workspace_id,
        review_workspace_service_id,
        user_resource_template_name,
        workspace_repo,
        user_resource_repo,
        workspace_service_repo,
        operation_repo,
        resource_template_repo,
        resource_history_repo,
    )

    # Update the Airlock Request with the information on the VM
    updated_resource = await update_and_publish_event_airlock_request(
        airlock_request,
        airlock_request_repo,
        user,
        workspace,
        review_user_resource=AirlockReviewUserResource(
            workspaceId=review_workspace_id,
            workspaceServiceId=review_workspace_service_id,
            userResourceId=user_resource.id,
        ),
    )

    logger.info(f"Airlock Request {updated_resource.id} updated to include {updated_resource.reviewUserResources}")
    return updated_resource, operation


async def _deploy_vm(
    airlock_request: AirlockRequest,
    user: User,
    workspace: Workspace,
    review_workspace_id: str,
    review_workspace_service_id: str,
    user_resource_template_name: str,
    workspace_repo: WorkspaceRepository,
    user_resource_repo: UserResourceRepository,
    workspace_service_repo: WorkspaceServiceRepository,
    operation_repo: OperationRepository,
    resource_template_repo: ResourceTemplateRepository,
    resource_history_repo: ResourceHistoryRepository,
):
    logger.info(
        f"Creating review VM in workspace:{review_workspace_id} service:{review_workspace_service_id} using template:{user_resource_template_name}"
    )
    workspace_service = await workspace_service_repo.get_workspace_service_by_id(
        workspace_id=review_workspace_id, service_id=review_workspace_service_id
    )
    airlock_request_sas_url = get_airlock_container_link(airlock_request, user, workspace)

    user_resource_create = UserResourceInCreate(
        templateName=user_resource_template_name,
        properties={
            "display_name": "Airlock Review VM",
            "description": f"{airlock_request.title} (ID {airlock_request.id})",
            "airlock_request_sas_url": airlock_request_sas_url,
        },
    )

    user_resource, resource_template = await user_resource_repo.create_user_resource_item(
        user_resource_create,
        review_workspace_id,
        review_workspace_service_id,
        workspace_service.templateName,
        user.id,
        user.roles,
    )

    # An import review VM is deployed in a different workspace from the request's
    review_workspace = workspace
    if review_workspace_id != workspace.id:
        review_workspace = await workspace_repo.get_workspace_by_id(review_workspace_id)
    review_subscription_id = review_workspace.properties.get("workspace_subscription_id")
    if review_subscription_id:
        user_resource.properties["workspace_subscription_id"] = review_subscription_id

    operation = await save_and_deploy_resource(
        resource=user_resource,
        resource_repo=user_resource_repo,
        operations_repo=operation_repo,
        resource_template_repo=resource_template_repo,
        resource_history_repo=resource_history_repo,
        user=user,
        resource_template=resource_template,
    )

    return user_resource, operation


async def _handle_existing_review_resource(
    existing_resource: AirlockReviewUserResource,
    user: User,
    user_resource_repo: UserResourceRepository,
    workspace_service_repo: WorkspaceServiceRepository,
    operation_repo: OperationRepository,
    resource_template_repo: ResourceTemplateRepository,
    resource_history_repo: ResourceHistoryRepository,
):
    # Is the existing resource enabled, deployed, and can we get its power state information
    if (
        existing_resource.isEnabled
        and existing_resource.deploymentStatus == "deployed"
        and "azure_resource_id" in existing_resource.properties
    ):
        resource_status = get_azure_resource_status(existing_resource.properties["azure_resource_id"])
        if "powerState" in resource_status and resource_status["powerState"] == "VM running":
            logger.info(
                "Existing review resource is enabled, in a succeeded state and running. Returning a conflict error."
            )
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="A healthy review resource is already deployed for the current user. "
                "You may only have a single review resource.",
            )

    # If it wasn't healthy or running, we'll delete the existing resource if not already deleted, and then create a new one
    logger.info("Existing review resource is in an unhealthy state.")
    if existing_resource.deploymentStatus != "deleted":
        logger.info("Deleting existing user resource...")
        _ = await delete_review_user_resource(
            user_resource=existing_resource,
            user_resource_repo=user_resource_repo,
            workspace_service_repo=workspace_service_repo,
            resource_template_repo=resource_template_repo,
            operations_repo=operation_repo,
            resource_history_repo=resource_history_repo,
            user=user,
        )


async def save_and_publish_event_airlock_request(
    airlock_request: AirlockRequest, airlock_request_repo: AirlockRequestRepository, user: User, workspace: Workspace
):

    try:
        access_service = get_aad_service()
        role_assignment_details = access_service.get_workspace_user_emails_by_role_assignment(workspace)
    except Exception:
        logger.exception("Failed to retrieve workspace role assignments from Microsoft Graph")
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=strings.GRAPH_ROLE_ASSIGNMENT_ERROR)

    if config.ENABLE_AIRLOCK_EMAIL_CHECK:
        check_email_exists(role_assignment_details)

    try:
        logger.debug(f"Saving airlock request item: {airlock_request.id}")
        airlock_request.updatedBy = user.model_dump()
        airlock_request.updatedWhen = get_timestamp()
        await airlock_request_repo.save_item(airlock_request)
    except Exception:
        logger.exception(f"Failed saving airlock request {airlock_request}")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=strings.STATE_STORE_ENDPOINT_NOT_RESPONDING
        )

    try:
        logger.debug(f"Sending status changed event for airlock request item: {airlock_request.id}")
        await send_status_changed_event(airlock_request=airlock_request, previous_status=None, workspace=workspace)
        await send_airlock_notification_event(airlock_request, workspace, role_assignment_details)
    except Exception as e:
        await airlock_request_repo.delete_item(airlock_request.id)
        logger.exception("Failed sending status_changed message")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=strings.EVENT_GRID_PUBLISH_FAILED.format(e)
        )


async def update_and_publish_event_airlock_request(
    airlock_request: AirlockRequest,
    airlock_request_repo: AirlockRequestRepository,
    updated_by: Union[User, dict],
    workspace: Workspace,
    new_status: Optional[AirlockRequestStatus] = None,
    request_files: Optional[List[AirlockFile]] = None,
    status_message: Optional[str] = None,
    airlock_review: Optional[AirlockReview] = None,
    review_user_resource: Optional[AirlockReviewUserResource] = None,
    scan_result=_UNSET,
) -> AirlockRequest:
    try:
        logger.debug(f"Updating airlock request item: {airlock_request.id}")
        updated_airlock_request = await airlock_request_repo.update_airlock_request(
            original_request=airlock_request,
            updated_by=updated_by,
            new_status=new_status,
            request_files=request_files,
            status_message=status_message,
            airlock_review=airlock_review,
            review_user_resource=review_user_resource,
            scan_result=scan_result,
        )
    except Exception as e:
        logger.exception(f"Failed updating airlock_request item {airlock_request}")
        # If the validation failed, the error was not related to the saving itself
        if hasattr(e, "status_code"):
            if e.status_code == 400:  # type: ignore
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST, detail=strings.AIRLOCK_REQUEST_ILLEGAL_STATUS_CHANGE
                )
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=strings.STATE_STORE_ENDPOINT_NOT_RESPONDING
        )

    if not new_status:
        logger.debug(
            f"Skipping sending 'status changed' event for airlock request item: {airlock_request.id} - there is no status change"
        )
        return updated_airlock_request

    try:
        access_service = get_aad_service()
        role_assignment_details = access_service.get_workspace_user_emails_by_role_assignment(workspace)
    except Exception:
        logger.exception("Failed to retrieve workspace role assignments from Microsoft Graph")
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=strings.GRAPH_ROLE_ASSIGNMENT_ERROR)

    try:
        logger.debug(f"Sending status changed event for airlock request item: {airlock_request.id}")
        await send_status_changed_event(
            airlock_request=updated_airlock_request, previous_status=airlock_request.status, workspace=workspace
        )
        await send_airlock_notification_event(updated_airlock_request, workspace, role_assignment_details)
        return updated_airlock_request
    except Exception as e:
        logger.exception("Failed sending status_changed message")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=strings.EVENT_GRID_PUBLISH_FAILED.format(e)
        )


def get_timestamp() -> float:
    return datetime.now(UTC).timestamp()


def check_email_exists(role_assignment_details: defaultdict(list)):
    if not role_assignment_details.get("WorkspaceResearcher") and not role_assignment_details.get("WorkspaceOwner"):
        logger.error(strings.AIRLOCK_NO_EMAIL)
        raise HTTPException(status_code=status.HTTP_417_EXPECTATION_FAILED, detail=strings.AIRLOCK_NO_EMAIL)
    if not role_assignment_details.get("AirlockManager"):
        logger.error(strings.AIRLOCK_NO_AIRLOCK_MANAGER_EMAIL)
        raise HTTPException(
            status_code=status.HTTP_417_EXPECTATION_FAILED, detail=strings.AIRLOCK_NO_AIRLOCK_MANAGER_EMAIL
        )


async def get_airlock_requests_by_user_and_workspace(
    user: User,
    workspace: Workspace,
    airlock_request_repo: AirlockRequestRepository,
    creator_user_id: Optional[str] = None,
    type: Optional[AirlockRequestType] = None,
    status: Optional[AirlockRequestStatus] = None,
    order_by: Optional[AirlockRequestSortField] = None,
    order_ascending=True,
) -> List[AirlockRequest]:
    return await airlock_request_repo.get_airlock_requests(
        workspace_id=workspace.id,
        creator_user_id=creator_user_id,
        type=type,
        status=status,
        order_by=order_by,
        order_ascending=order_ascending,
    )


def get_allowed_actions(
    request: AirlockRequest, user: User, airlock_request_repo: AirlockRequestRepository
) -> AirlockRequestWithAllowedUserActions:
    allowed_actions = []

    can_review_request = airlock_request_repo.validate_status_update(
        request.status, AirlockRequestStatus.ApprovalInProgress
    )
    can_cancel_request = airlock_request_repo.validate_status_update(request.status, AirlockRequestStatus.Cancelled)
    can_submit_request = airlock_request_repo.validate_status_update(request.status, AirlockRequestStatus.Submitted)
    can_revoke_request = airlock_request_repo.validate_status_update(request.status, AirlockRequestStatus.Revoked)

    if can_review_request and "AirlockManager" in user.roles:
        allowed_actions.append(AirlockActions.Review)

    if can_cancel_request and can_modify_airlock_request(user, request):
        allowed_actions.append(AirlockActions.Cancel)

    if can_submit_request and can_modify_airlock_request(user, request):
        allowed_actions.append(AirlockActions.Submit)

    if can_revoke_request and "AirlockManager" in user.roles:
        allowed_actions.append(AirlockActions.Revoke)

    return allowed_actions


def enrich_requests_with_allowed_actions(
    requests: List[AirlockRequest], user: User, airlock_request_repo: AirlockRequestRepository
) -> List[AirlockRequestWithAllowedUserActions]:
    enriched_requests = []
    for request in requests:
        allowed_actions = get_allowed_actions(request, user, airlock_request_repo)
        enriched_requests.append(
            AirlockRequestWithAllowedUserActions(airlockRequest=request, allowedUserActions=allowed_actions)
        )
    return enriched_requests


async def delete_review_user_resource(
    user_resource: UserResource,
    user_resource_repo: UserResourceRepository,
    workspace_service_repo: WorkspaceServiceRepository,
    resource_template_repo: ResourceTemplateRepository,
    operations_repo: OperationRepository,
    resource_history_repo: ResourceHistoryRepository,
    user: User,
) -> Operation:
    workspace_service = await workspace_service_repo.get_workspace_service_by_id(
        workspace_id=user_resource.workspaceId, service_id=user_resource.parentWorkspaceServiceId
    )

    # disable might contain logic that we need to execute before the deletion of the resource
    _ = await disable_user_resource(
        user_resource,
        user,
        workspace_service,
        user_resource_repo,
        resource_template_repo,
        operations_repo,
        resource_history_repo,
    )

    logger.info(f"Deleting user resource {user_resource.id} in workspace service {workspace_service.id}")
    operation = await send_uninstall_message(
        resource=user_resource,
        resource_repo=user_resource_repo,
        operations_repo=operations_repo,
        resource_type=ResourceType.UserResource,
        resource_template_repo=resource_template_repo,
        resource_history_repo=resource_history_repo,
        user=user,
    )
    logger.info(f"Started operation {operation}")
    return operation


async def disable_user_resource(
    user_resource: UserResource,
    user: User,
    workspace_service: WorkspaceService,
    user_resource_repo: UserResourceRepository,
    resource_template_repo: ResourceTemplateRepository,
    operations_repo: OperationRepository,
    resource_history_repo: ResourceHistoryRepository,
) -> Operation:

    resource_patch = ResourcePatch(isEnabled=False)
    operation = await update_user_resource(
        user_resource=user_resource,
        resource_patch=resource_patch,
        force_version_update=False,
        user=user,
        etag=user_resource.etag,
        workspace_service=workspace_service,
        user_resource_repo=user_resource_repo,
        resource_template_repo=resource_template_repo,
        operations_repo=operations_repo,
        resource_history_repo=resource_history_repo,
    )

    return operation


async def delete_all_review_user_resources(
    airlock_request: AirlockRequest,
    user_resource_repo: UserResourceRepository,
    workspace_service_repo: WorkspaceServiceRepository,
    resource_template_repo: ResourceTemplateRepository,
    operations_repo: OperationRepository,
    resource_history_repo: ResourceHistoryRepository,
    user: User,
) -> List[Operation]:
    operations: List[Operation] = []
    for review_ur in airlock_request.reviewUserResources.values():
        user_resource = await user_resource_repo.get_user_resource_by_id(
            workspace_id=review_ur.workspaceId,
            service_id=review_ur.workspaceServiceId,
            resource_id=review_ur.userResourceId,
        )

        operation = await delete_review_user_resource(
            user_resource=user_resource,
            user_resource_repo=user_resource_repo,
            workspace_service_repo=workspace_service_repo,
            resource_template_repo=resource_template_repo,
            operations_repo=operations_repo,
            resource_history_repo=resource_history_repo,
            user=user,
        )
        operations.append(operation)

    logger.info(f"Started {len(operations)} operations on deleting user resources")
    return operations


async def cancel_request(
    airlock_request: AirlockRequest,
    user: User,
    workspace: Workspace,
    airlock_request_repo: AirlockRequestRepository,
    user_resource_repo: UserResourceRepository,
    workspace_service_repo: WorkspaceServiceRepository,
    resource_template_repo: ResourceTemplateRepository,
    operations_repo: OperationRepository,
    resource_history_repo: ResourceHistoryRepository,
) -> AirlockRequest:
    updated_request = await update_and_publish_event_airlock_request(
        airlock_request=airlock_request,
        airlock_request_repo=airlock_request_repo,
        updated_by=user,
        workspace=workspace,
        new_status=AirlockRequestStatus.Cancelled,
    )
    await delete_all_review_user_resources(
        airlock_request,
        user_resource_repo,
        workspace_service_repo,
        resource_template_repo,
        operations_repo,
        resource_history_repo,
        user,
    )
    return updated_request


async def revoke_request(
    airlock_request: AirlockRequest,
    user: User,
    workspace: Workspace,
    airlock_request_repo: AirlockRequestRepository,
    revocation_reason: str,
) -> AirlockRequest:
    """
    Revoke an approved airlock request. This prevents new download links from being generated.
    """
    # Create a review entry for the revocation
    revoke_review = airlock_request_repo.create_airlock_revoke_review_item(revocation_reason, user)

    updated_request = await update_and_publish_event_airlock_request(
        airlock_request=airlock_request,
        airlock_request_repo=airlock_request_repo,
        updated_by=user,
        workspace=workspace,
        new_status=AirlockRequestStatus.Revoked,
        airlock_review=revoke_review,
    )
    return updated_request


def _user_has_one_of_roles(user: User, roles) -> bool:
    return any(role in roles for role in user.roles)
