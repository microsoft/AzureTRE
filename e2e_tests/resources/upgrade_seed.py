"""Bind an upgrade check to the workspace kept by its seed run."""

import base64
import json
import logging
import os
from uuid import UUID

from e2e_tests import config
from e2e_tests.resources import strings
from e2e_tests.token_provider import TokenProvider

LOGGER = logging.getLogger(__name__)


def report_seed(request, id_variable, workspace_id):
    """Expose the ID in the live log and in JUnit XML, including when xdist captures worker output."""
    request.node.user_properties.append((id_variable, workspace_id))
    LOGGER.info("%s=%s", id_variable, workspace_id)


def token_object_id(token):
    """Return the oid claim of a token, or None. The API stores this claim as the user ID of a new resource."""
    if isinstance(token, TokenProvider):
        token = token.get_token()
    try:
        encoded = token.split(".")[1]
        object_id = json.loads(base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4)))["oid"]
    except (ValueError, IndexError, KeyError, TypeError, AttributeError):
        return None
    return object_id if isinstance(object_id, str) and object_id else None


def require_own_seed(seed, admin_token, id_variable):
    """Verify the seed run's full workspace ID before registering destructive cleanup.

    The display name and application can change. The API records the last editor as the workspace user.
    """
    no_change = f"The case made no change to workspace {seed['id']}."
    expected_id = os.environ.get(id_variable, "")
    try:
        canonical_id = str(UUID(expected_id))
    except ValueError:
        raise ValueError(f"Set {id_variable} to the full workspace ID from the seed run. {no_change}") from None
    if expected_id != canonical_id or seed["id"] != expected_id:
        raise ValueError(f"The workspace ID does not match {id_variable} from the seed run. {no_change}")
    test_identity = token_object_id(admin_token)
    # Without this stop, a token without the claim is equal to a workspace without a user.
    if test_identity is None:
        raise ValueError(f"The admin token has no oid claim, so the case cannot check the seed's user. {no_change}")
    expected = {
        "templateName": (seed["templateName"], strings.BASE_WORKSPACE),
        "properties.client_id": (seed["properties"].get("client_id"), config.TEST_WORKSPACE_APP_ID),
        "user.id": ((seed.get("user") or {}).get("id"), test_identity),
    }
    different = [name for name, (found, wanted) in expected.items() if found != wanted]
    if different:
        raise ValueError(
            f"The following fields do not match the expected seed values: {', '.join(different)}. {no_change}"
        )
