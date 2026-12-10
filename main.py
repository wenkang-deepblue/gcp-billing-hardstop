"""GCP Billing Hardstop.

A Cloud Run function that receives Cloud Billing budget notifications through
Pub/Sub and unlinks the protected project from its billing account once the
budget's cost reaches the budget amount.

Environment variables
---------------------
TARGET_PROJECT_ID      Project to protect. Falls back to GCP_PROJECT,
                       GOOGLE_CLOUD_PROJECT, then the metadata server (the
                       project the function runs in).
SIMULATE_DEACTIVATION  "true" (default): only log what would happen and check
                       whether the runtime service account has the permissions
                       it needs. "false" (or 0/no/off): really unlink billing.
                       Any other value keeps simulation on.
EXPECTED_BUDGET_ID     Optional, recommended. One or more budget IDs, separated
                       by spaces or commas. Only act on notifications whose
                       Pub/Sub attribute "budgetId" is one of them. Budget IDs
                       are stable and unique; display names are not.
EXPECTED_BUDGET_NAME   Optional. Only act on notifications whose
                       "budgetDisplayName" matches exactly.

Delivery semantics
------------------
Budget notifications arrive several times a day, at least once, possibly
duplicated and out of order. The function is idempotent: it checks whether
billing is still enabled before unlinking.

* Malformed notifications are logged at ERROR and acknowledged, because
  retrying them can never succeed.
* Everything else that fails (API errors, missing permissions) raises, so
  that the Pub/Sub trigger (deployed with --retry) redelivers the event.

The log messages in the LOG_* constants are part of the public interface:
the alert policies in monitoring/ match on them. Change them only together.
"""

from __future__ import annotations

import base64
import binascii
import functools
import json
import os
import re
import urllib.request
from decimal import Decimal, InvalidOperation
from typing import Any

import functions_framework
from google.api_core import exceptions
from google.cloud import billing_v1, resourcemanager_v3

# Stable log messages (see module docstring).
LOG_RECEIVED = "Received budget notification."
LOG_BELOW_BUDGET = "Current cost is still below budget. No action required."
LOG_THRESHOLD_REACHED = "Budget threshold reached. Starting billing shutdown flow."
LOG_ALREADY_DISABLED = "Billing is already disabled. Nothing to do."
LOG_SIMULATED = "Simulation mode enabled. Billing disable skipped."
LOG_DISABLED = "Billing disabled successfully."
LOG_IGNORED = "Ignoring budget notification for a different budget."
LOG_MALFORMED = "Malformed budget notification. Acknowledged without retry."
LOG_FAILED = "stop_billing failed. Raising so the event is retried."
LOG_PERMISSION_CHECK = "Permission check."

# Either permission is enough to unlink a project from its billing account.
BILLING_ACCOUNT_PERMISSION = "billing.resourceAssociations.delete"
PROJECT_PERMISSION = "resourcemanager.projects.deleteBillingAssignment"

METADATA_PROJECT_URL = "http://metadata.google.internal/computeMetadata/v1/project/project-id"


class IgnoreEvent(Exception):
    """The notification belongs to another budget: acknowledge and ignore it."""


class MalformedEvent(Exception):
    """The notification can never be processed: acknowledge without retry."""


@functools.lru_cache(maxsize=1)
def _billing_client() -> billing_v1.CloudBillingClient:
    return billing_v1.CloudBillingClient()


@functools.lru_cache(maxsize=1)
def _projects_client() -> resourcemanager_v3.ProjectsClient:
    return resourcemanager_v3.ProjectsClient()


def _log(message: str, severity: str = "INFO", **fields: Any) -> None:
    payload = {"severity": severity, "message": message, **fields}
    print(json.dumps(payload, ensure_ascii=False, default=str), flush=True)


def _simulation_enabled() -> bool:
    """Only an explicit "false" turns simulation off.

    A typo such as SIMULATE_DEACTIVATION=ture must never switch to real
    unlinking, so unrecognized values keep simulation on and log a warning.
    """
    raw_value = (os.getenv("SIMULATE_DEACTIVATION") or "").strip().lower()
    if raw_value in {"0", "false", "no", "off"}:
        return False
    if raw_value not in {"", "1", "true", "yes", "on"}:
        _log(
            "Unrecognized SIMULATE_DEACTIVATION value. Staying in simulation mode.",
            "WARNING",
            value=os.getenv("SIMULATE_DEACTIVATION"),
        )
    return True


def get_project_id() -> str:
    """Return the project to protect.

    Lookup order: TARGET_PROJECT_ID, GCP_PROJECT, GOOGLE_CLOUD_PROJECT,
    then the metadata server.
    """
    for env_name in ("TARGET_PROJECT_ID", "GCP_PROJECT", "GOOGLE_CLOUD_PROJECT"):
        project_id = (os.getenv(env_name) or "").strip()
        if project_id:
            return project_id

    request = urllib.request.Request(METADATA_PROJECT_URL, headers={"Metadata-Flavor": "Google"})
    with urllib.request.urlopen(request, timeout=5) as response:
        project_id = response.read().decode().strip()
    if not project_id:
        raise RuntimeError("Unable to determine the project to protect.")
    return project_id


def _decode_event(cloud_event) -> tuple[dict[str, Any], dict[str, str]]:
    """Return (payload, attributes) of the Pub/Sub message in the CloudEvent."""
    try:
        message = cloud_event.data["message"]
        encoded_data = message["data"]
    except (KeyError, TypeError) as exc:
        raise MalformedEvent("CloudEvent does not contain Pub/Sub message data.") from exc

    attributes = message.get("attributes") or {}
    try:
        payload = json.loads(base64.b64decode(encoded_data).decode("utf-8"))
    except (binascii.Error, UnicodeDecodeError, ValueError, TypeError) as exc:
        raise MalformedEvent("Unable to decode budget notification payload.") from exc
    if not isinstance(payload, dict):
        raise MalformedEvent("Budget notification payload is not a JSON object.")
    return payload, attributes


def _to_decimal(payload: dict[str, Any], field_name: str) -> Decimal:
    if field_name not in payload:
        raise MalformedEvent(f"Budget notification missing required field '{field_name}'.")
    value = payload[field_name]
    if isinstance(value, bool):
        raise MalformedEvent(f"Invalid numeric value for '{field_name}': {value!r}")
    try:
        number = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise MalformedEvent(f"Invalid numeric value for '{field_name}': {value!r}") from exc
    if not number.is_finite():
        raise MalformedEvent(f"Invalid numeric value for '{field_name}': {value!r}")
    return number


def _check_scope(payload: dict[str, Any], attributes: dict[str, str]) -> None:
    """Raise IgnoreEvent when the notification comes from a budget we don't own."""
    expected_ids = set(re.split(r"[\s,]+", os.getenv("EXPECTED_BUDGET_ID") or "")) - {""}
    if expected_ids and attributes.get("budgetId") not in expected_ids:
        _log(
            LOG_IGNORED,
            "WARNING",
            expected_budget_ids=sorted(expected_ids),
            actual_budget_id=attributes.get("budgetId"),
        )
        raise IgnoreEvent()

    expected_name = os.getenv("EXPECTED_BUDGET_NAME")
    if expected_name and payload.get("budgetDisplayName") != expected_name:
        _log(
            LOG_IGNORED,
            "WARNING",
            expected_budget_name=expected_name,
            actual_budget_name=payload.get("budgetDisplayName"),
        )
        raise IgnoreEvent()


def _billing_info(project_name: str) -> billing_v1.ProjectBillingInfo | None:
    """Current billing info, or None if it can't be read (treated as enabled)."""
    try:
        return _billing_client().get_project_billing_info(name=project_name)
    except exceptions.GoogleAPICallError as exc:
        _log(
            "Unable to read billing status. Assuming billing is enabled.",
            "WARNING",
            project_name=project_name,
            error_type=type(exc).__name__,
            error=str(exc),
        )
        return None


def _granted_on_billing_account(resource: str, permission: str) -> list[str]:
    response = _billing_client().test_iam_permissions(resource=resource, permissions=[permission])
    return list(response.permissions)


def _granted_on_project(resource: str, permission: str) -> list[str]:
    response = _projects_client().test_iam_permissions(
        request={"resource": resource, "permissions": [permission]}
    )
    return list(response.permissions)


def _has_permission(check, resource: str, permission: str) -> bool:
    try:
        return permission in check(resource, permission)
    except exceptions.GoogleAPICallError as exc:
        _log(
            "Permission check failed.",
            "WARNING",
            resource=resource,
            permission=permission,
            error_type=type(exc).__name__,
            error=str(exc),
        )
        return False


def check_permissions(project_name: str, billing_account_name: str) -> bool:
    """Log whether the runtime service account could really unlink the project."""
    account_ok = bool(billing_account_name) and _has_permission(
        _granted_on_billing_account, billing_account_name, BILLING_ACCOUNT_PERMISSION
    )
    project_ok = _has_permission(_granted_on_project, project_name, PROJECT_PERMISSION)
    can_unlink = account_ok or project_ok
    _log(
        LOG_PERMISSION_CHECK,
        "INFO" if can_unlink else "ERROR",
        project_name=project_name,
        billing_account_name=billing_account_name,
        billing_account_permission=account_ok,
        project_permission=project_ok,
        can_unlink=can_unlink,
    )
    return can_unlink


def _unlink(project_name: str) -> None:
    response = _billing_client().update_project_billing_info(
        name=project_name,
        project_billing_info=billing_v1.ProjectBillingInfo(billing_account_name=""),
    )
    _log(
        LOG_DISABLED,
        "CRITICAL",
        project_name=project_name,
        billing_enabled=bool(response.billing_enabled),
    )


@functions_framework.cloud_event
def stop_billing(cloud_event) -> None:
    simulate = _simulation_enabled()
    project_name = None
    try:
        payload, attributes = _decode_event(cloud_event)
        _check_scope(payload, attributes)
        cost = _to_decimal(payload, "costAmount")
        budget = _to_decimal(payload, "budgetAmount")
        project_name = f"projects/{get_project_id()}"

        _log(
            LOG_RECEIVED,
            project_name=project_name,
            billing_account_id=attributes.get("billingAccountId"),
            budget_id=attributes.get("budgetId"),
            budget_name=payload.get("budgetDisplayName"),
            cost_amount=str(cost),
            budget_amount=str(budget),
            currency=payload.get("currencyCode"),
            alert_threshold_exceeded=payload.get("alertThresholdExceeded"),
            cost_interval_start=payload.get("costIntervalStart"),
            simulation_mode=simulate,
        )

        if cost < budget:
            _log(LOG_BELOW_BUDGET, project_name=project_name)
            return

        _log(
            LOG_THRESHOLD_REACHED,
            "WARNING",
            project_name=project_name,
            cost_amount=str(cost),
            budget_amount=str(budget),
        )

        info = _billing_info(project_name)
        if info is not None and not info.billing_enabled:
            _log(LOG_ALREADY_DISABLED, project_name=project_name)
            return

        if simulate:
            account_name = info.billing_account_name if info is not None else ""
            can_unlink = check_permissions(project_name, account_name)
            _log(LOG_SIMULATED, "CRITICAL", project_name=project_name, can_unlink=can_unlink)
            return

        _unlink(project_name)
    except IgnoreEvent:
        return
    except MalformedEvent as exc:
        _log(LOG_MALFORMED, "ERROR", project_name=project_name, error=str(exc))
        return
    except Exception as exc:
        _log(
            LOG_FAILED,
            "ERROR",
            project_name=project_name,
            error_type=type(exc).__name__,
            error=str(exc),
        )
        raise
