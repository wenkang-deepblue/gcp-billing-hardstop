"""GCP Billing Hardstop.

A Cloud Run function that receives Cloud Billing budget notifications through
Pub/Sub and, once the budget's cost reaches the budget amount, unlinks either
one project (PROTECT_SCOPE=project, the default) or every project on the
billing account (PROTECT_SCOPE=billing_account) from its billing account.

Environment variables
---------------------
PROTECT_SCOPE             "project" (default): unlink one project.
                          "billing_account": unlink every project linked to the
                          billing account that sent the notification, except
                          EXCLUDED_PROJECTS and the project the function runs in.
TARGET_PROJECT_ID         Project mode only. Project to protect. Falls back to
                          GCP_PROJECT, GOOGLE_CLOUD_PROJECT, then the metadata
                          server (the project the function runs in).
ALLOWED_BILLING_ACCOUNTS  Billing account IDs, separated by spaces or commas.
                          Only act on notifications whose Pub/Sub attribute
                          "billingAccountId" is one of them. Required in
                          billing-account mode, optional in project mode.
EXCLUDED_PROJECTS         Billing-account mode only. Project IDs to keep linked,
                          separated by spaces or commas.
SIMULATE_DEACTIVATION     "true" (default): only log what would happen and check
                          whether the runtime service account has the permissions
                          it needs. "false" (or 0/no/off): really unlink billing.
                          Any other value keeps simulation on.
EXPECTED_BUDGET_ID        Optional, recommended. One or more budget IDs, separated
                          by spaces or commas. Only act on notifications whose
                          Pub/Sub attribute "budgetId" is one of them. Budget IDs
                          are stable and unique; display names are not.
EXPECTED_BUDGET_NAME      Optional. Only act on notifications whose
                          "budgetDisplayName" matches exactly.

Delivery semantics
------------------
Budget notifications arrive several times a day, at least once, possibly
duplicated and out of order. The function is idempotent: it checks whether
billing is still enabled before unlinking.

* Malformed notifications and invalid configuration are logged at ERROR and
  acknowledged, because retrying them can never succeed.
* Notifications for another budget or billing account are logged at WARNING
  and acknowledged.
* Everything else that fails (API errors, missing permissions) raises, so
  that the Pub/Sub trigger (deployed with --retry) redelivers the event. In
  billing-account mode every project is attempted before the error is raised;
  a retry only sees the projects that are still linked.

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
from google.cloud import billing_v1, resourcemanager_v3

# Stable log messages (see module docstring).
LOG_RECEIVED = "Received budget notification."
LOG_BELOW_BUDGET = "Current cost is still below budget. No action required."
LOG_THRESHOLD_REACHED = "Budget threshold reached. Starting billing shutdown flow."
LOG_ALREADY_DISABLED = "Billing is already disabled. Nothing to do."
LOG_SIMULATED = "Simulation mode enabled. Billing disable skipped."
LOG_DISABLED = "Billing disabled successfully."
LOG_IGNORED = "Ignoring budget notification for a different budget."
LOG_IGNORED_ACCOUNT = "Ignoring budget notification from a billing account that is not allowed."
LOG_MALFORMED = "Malformed budget notification. Acknowledged without retry."
LOG_CONFIG_ERROR = "Invalid configuration. Acknowledged without retry."
LOG_FAILED = "stop_billing failed. Raising so the event is retried."
LOG_PERMISSION_CHECK = "Permission check."
LOG_HOST_ON_ACCOUNT = "The function's own project is linked to the protected billing account."
LOG_UNLINK_FAILED = "Unlinking a project failed."
LOG_ACCOUNT_DONE = "Billing account shutdown finished."
LOG_NOTHING_TO_UNLINK = "No linked projects to unlink. Nothing to do."

SCOPE_PROJECT = "project"
SCOPE_BILLING_ACCOUNT = "billing_account"

# Either permission is enough to unlink a project from its billing account.
BILLING_ACCOUNT_PERMISSION = "billing.resourceAssociations.delete"
PROJECT_PERMISSION = "resourcemanager.projects.deleteBillingAssignment"
# Needed in billing-account mode to find the projects to unlink.
LIST_PERMISSION = "billing.resourceAssociations.list"

METADATA_PROJECT_URL = "http://metadata.google.internal/computeMetadata/v1/project/project-id"


class IgnoreEvent(Exception):
    """The notification is for another budget or billing account: acknowledge and ignore it."""


class MalformedEvent(Exception):
    """The notification can never be processed: acknowledge without retry."""


class ConfigError(Exception):
    """The environment variables are invalid: acknowledge without retry."""


@functools.lru_cache(maxsize=1)
def _billing_client() -> billing_v1.CloudBillingClient:
    return billing_v1.CloudBillingClient()


@functools.lru_cache(maxsize=1)
def _projects_client() -> resourcemanager_v3.ProjectsClient:
    return resourcemanager_v3.ProjectsClient()


def _log(message: str, severity: str = "INFO", **fields: Any) -> None:
    payload = {"severity": severity, "message": message, **fields}
    print(json.dumps(payload, ensure_ascii=False, default=str), flush=True)


def _env_list(name: str) -> set[str]:
    """A set of values from an environment variable separated by spaces or commas."""
    return set(re.split(r"[\s,]+", os.getenv(name) or "")) - {""}


def _simulation_enabled() -> bool:
    """Only an explicit false value ("false", "0", "no", "off") turns simulation off.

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


def _protect_scope() -> str:
    raw_value = (os.getenv("PROTECT_SCOPE") or SCOPE_PROJECT).strip().lower().replace("-", "_")
    if raw_value not in {SCOPE_PROJECT, SCOPE_BILLING_ACCOUNT}:
        raise ConfigError(
            f"PROTECT_SCOPE must be '{SCOPE_PROJECT}' or '{SCOPE_BILLING_ACCOUNT}', "
            f"got {os.getenv('PROTECT_SCOPE')!r}."
        )
    return raw_value


def _normalize_account_id(value: str) -> str:
    return value.strip().removeprefix("billingAccounts/").upper()


def host_project_id() -> str:
    """Return the project the function runs in.

    Lookup order: GCP_PROJECT, GOOGLE_CLOUD_PROJECT, then the metadata server.
    """
    for env_name in ("GCP_PROJECT", "GOOGLE_CLOUD_PROJECT"):
        project_id = (os.getenv(env_name) or "").strip()
        if project_id:
            return project_id

    request = urllib.request.Request(METADATA_PROJECT_URL, headers={"Metadata-Flavor": "Google"})
    with urllib.request.urlopen(request, timeout=5) as response:
        project_id = response.read().decode().strip()
    if not project_id:
        raise RuntimeError("Unable to determine the project the function runs in.")
    return project_id


def get_project_id() -> str:
    """Return the project to protect in project mode.

    Lookup order: TARGET_PROJECT_ID, then the project the function runs in.
    """
    project_id = (os.getenv("TARGET_PROJECT_ID") or "").strip()
    return project_id or host_project_id()


def _decode_event(cloud_event) -> tuple[dict[str, Any], dict[str, str]]:
    """Return (payload, attributes) of the Pub/Sub message in the CloudEvent."""
    try:
        message = cloud_event.data["message"]
        encoded_data = message["data"]
    except (KeyError, TypeError) as exc:
        raise MalformedEvent("CloudEvent does not contain Pub/Sub message data.") from exc

    attributes = message.get("attributes") or {}
    if not isinstance(attributes, dict):
        raise MalformedEvent("Pub/Sub message attributes are not a mapping.")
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
    """Raise IgnoreEvent unless the notification matches the expected budget.

    The expected budget is EXPECTED_BUDGET_ID and EXPECTED_BUDGET_NAME; this
    has nothing to do with PROTECT_SCOPE.
    """
    expected_ids = _env_list("EXPECTED_BUDGET_ID")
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


def _check_account(attributes: dict[str, str], scope: str) -> str | None:
    """Return the notification's normalized billing account ID, checked against the allow-list.

    Returns None when the notification has no "billingAccountId" attribute and
    no allow-list is set. Raises ConfigError when billing-account mode has no
    allow-list, MalformedEvent when an allow-list is set but the attribute is
    missing, and IgnoreEvent when the account is not on the list.
    """
    allowed = {_normalize_account_id(value) for value in _env_list("ALLOWED_BILLING_ACCOUNTS")}
    if scope == SCOPE_BILLING_ACCOUNT and not allowed:
        raise ConfigError("PROTECT_SCOPE=billing_account requires ALLOWED_BILLING_ACCOUNTS.")

    raw_account_id = attributes.get("billingAccountId")
    if not raw_account_id:
        if allowed:
            raise MalformedEvent("Budget notification has no 'billingAccountId' attribute.")
        return None

    account_id = _normalize_account_id(raw_account_id)
    if allowed and account_id not in allowed:
        _log(
            LOG_IGNORED_ACCOUNT,
            "WARNING",
            allowed_billing_accounts=sorted(allowed),
            actual_billing_account=account_id,
        )
        raise IgnoreEvent()
    return account_id


def _billing_info(project_name: str) -> billing_v1.ProjectBillingInfo | None:
    """Current billing info, or None if it can't be read (treated as enabled)."""
    try:
        return _billing_client().get_project_billing_info(name=project_name)
    except Exception as exc:  # broad on purpose: RetryError and auth errors are not GoogleAPICallError
        _log(
            "Unable to read billing status. Assuming billing is enabled.",
            "WARNING",
            project_name=project_name,
            error_type=type(exc).__name__,
            error=str(exc),
        )
        return None


def _granted_on_billing_account(resource: str, permissions: list[str]) -> list[str]:
    response = _billing_client().test_iam_permissions(resource=resource, permissions=permissions)
    return list(response.permissions)


def _granted_on_project(resource: str, permissions: list[str]) -> list[str]:
    response = _projects_client().test_iam_permissions(
        request={"resource": resource, "permissions": permissions}
    )
    return list(response.permissions)


def _granted(check, resource: str, permissions: list[str]) -> set[str]:
    """The subset of permissions the runtime service account holds on resource.

    A failed check is logged at WARNING and counts as no permissions granted.
    """
    try:
        return set(check(resource, permissions))
    except Exception as exc:  # broad on purpose: RetryError and auth errors are not GoogleAPICallError
        _log(
            "Permission check failed.",
            "WARNING",
            resource=resource,
            permissions=permissions,
            error_type=type(exc).__name__,
            error=str(exc),
        )
        return set()


def check_permissions(project_name: str, billing_account_name: str) -> bool:
    """Project mode: log and return whether the service account could really unlink the project."""
    account_ok = bool(billing_account_name) and BILLING_ACCOUNT_PERMISSION in _granted(
        _granted_on_billing_account, billing_account_name, [BILLING_ACCOUNT_PERMISSION]
    )
    project_ok = PROJECT_PERMISSION in _granted(_granted_on_project, project_name, [PROJECT_PERMISSION])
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


def check_account_permissions(billing_account_name: str) -> tuple[bool, bool]:
    """Billing-account mode: log and return (can_list, can_unlink) on the account."""
    granted = _granted(
        _granted_on_billing_account,
        billing_account_name,
        [LIST_PERMISSION, BILLING_ACCOUNT_PERMISSION],
    )
    can_list = LIST_PERMISSION in granted
    can_unlink = BILLING_ACCOUNT_PERMISSION in granted
    _log(
        LOG_PERMISSION_CHECK,
        "INFO" if can_list and can_unlink else "ERROR",
        billing_account_name=billing_account_name,
        can_list=can_list,
        can_unlink=can_unlink,
    )
    return can_list, can_unlink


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


def _check_host(host_project: str, billing_account_name: str, excluded: set[str]) -> None:
    """Log an ERROR when the function's own project is billed to the account it protects.

    That project is never unlinked (the function would cut off its own
    billing). Its costs are therefore unprotected, and if the account is ever
    disabled, the function stops working too. Listing the project in
    EXCLUDED_PROJECTS acknowledges this and lowers the log to WARNING.
    Never raises: a failed read is logged at WARNING and skipped.
    """
    try:
        info = _billing_client().get_project_billing_info(name=f"projects/{host_project}")
    except Exception as exc:  # advisory only: never block the shutdown
        _log(
            "Unable to check the billing account of the function's own project.",
            "WARNING",
            host_project=host_project,
            error_type=type(exc).__name__,
            error=str(exc),
        )
        return
    if not info.billing_enabled or info.billing_account_name != billing_account_name:
        return
    _log(
        LOG_HOST_ON_ACCOUNT,
        "WARNING" if host_project in excluded else "ERROR",
        host_project=host_project,
        billing_account_name=billing_account_name,
    )


def _linked_projects(billing_account_name: str) -> list[str]:
    """IDs of the projects whose billing is enabled on the billing account."""
    pager = _billing_client().list_project_billing_info(name=billing_account_name)
    return sorted(info.project_id for info in pager if info.billing_enabled)


def _excluded_projects() -> set[str]:
    """EXCLUDED_PROJECTS as bare, lowercase project IDs ("projects/" prefix allowed)."""
    return {p.removeprefix("projects/").lower() for p in _env_list("EXCLUDED_PROJECTS")}


def _plan_account_shutdown(
    billing_account_name: str, host_project: str
) -> tuple[list[str], list[str], list[str]]:
    """Return (targets, kept, unmatched_excluded) for billing-account mode.

    targets are the linked projects to unlink; kept are the linked projects
    that stay (the host project and EXCLUDED_PROJECTS); unmatched_excluded are
    EXCLUDED_PROJECTS entries that match no linked project, usually typos.
    """
    excluded = _excluded_projects()
    linked = _linked_projects(billing_account_name)
    targets = [p for p in linked if p != host_project and p not in excluded]
    kept = [p for p in linked if p not in targets]
    unmatched = sorted(excluded - set(linked))
    return targets, kept, unmatched


def _simulate_billing_account(billing_account_name: str, host_project: str) -> None:
    """Log what billing-account mode would do, starting with the permission check."""
    can_list, can_unlink = check_account_permissions(billing_account_name)
    if not can_list:
        _log(
            LOG_SIMULATED,
            "CRITICAL",
            billing_account_name=billing_account_name,
            would_unlink=None,
            can_unlink=False,
        )
        return

    targets, kept, unmatched = _plan_account_shutdown(billing_account_name, host_project)
    _log(
        LOG_SIMULATED,
        "CRITICAL",
        billing_account_name=billing_account_name,
        would_unlink=targets,
        kept_projects=kept,
        unmatched_excluded=unmatched,
        can_unlink=can_unlink,
    )


def _stop_billing_account(billing_account_name: str, host_project: str, simulate: bool) -> None:
    if simulate:
        _simulate_billing_account(billing_account_name, host_project)
        return

    targets, kept, unmatched = _plan_account_shutdown(billing_account_name, host_project)
    if not targets:
        _log(
            LOG_NOTHING_TO_UNLINK,
            "WARNING" if unmatched else "INFO",
            billing_account_name=billing_account_name,
            kept_projects=kept,
            unmatched_excluded=unmatched,
        )
        return

    failed = {}
    for project_id in targets:
        try:
            _unlink(f"projects/{project_id}")
        except Exception as exc:  # e.g. RetryError: keep going with the other projects
            failed[project_id] = f"{type(exc).__name__}: {exc}"
            _log(
                LOG_UNLINK_FAILED,
                "ERROR",
                project_name=f"projects/{project_id}",
                error_type=type(exc).__name__,
                error=str(exc),
            )

    _log(
        LOG_ACCOUNT_DONE,
        "ERROR" if failed else "CRITICAL",
        billing_account_name=billing_account_name,
        unlinked=[p for p in targets if p not in failed],
        failed=sorted(failed),
        kept_projects=kept,
        unmatched_excluded=unmatched,
    )
    if failed:
        raise RuntimeError(f"Failed to unlink {len(failed)} of {len(targets)} projects.")


def _stop_project(project_name: str, account_id: str | None, simulate: bool) -> None:
    info = _billing_info(project_name)
    if info is not None and not info.billing_enabled:
        _log(LOG_ALREADY_DISABLED, project_name=project_name)
        return

    if simulate:
        if info is not None:
            account_name = info.billing_account_name
        else:
            # Billing info is unreadable without a project-level role; the
            # notification still says which billing account sent it.
            account_name = f"billingAccounts/{account_id}" if account_id else ""
        can_unlink = check_permissions(project_name, account_name)
        _log(LOG_SIMULATED, "CRITICAL", project_name=project_name, can_unlink=can_unlink)
        return

    _unlink(project_name)


@functions_framework.cloud_event
def stop_billing(cloud_event) -> None:
    simulate = _simulation_enabled()
    project_name = None
    account_id = None
    try:
        scope = _protect_scope()
        payload, attributes = _decode_event(cloud_event)
        _check_scope(payload, attributes)
        account_id = _check_account(attributes, scope)
        cost = _to_decimal(payload, "costAmount")
        budget = _to_decimal(payload, "budgetAmount")

        if scope == SCOPE_BILLING_ACCOUNT:
            billing_account_name = f"billingAccounts/{account_id}"
            host_project = host_project_id()
        else:
            project_name = f"projects/{get_project_id()}"

        _log(
            LOG_RECEIVED,
            protect_scope=scope,
            project_name=project_name,
            billing_account_id=account_id,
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
            if scope == SCOPE_BILLING_ACCOUNT:
                _check_host(host_project, billing_account_name, _excluded_projects())
            _log(LOG_BELOW_BUDGET, project_name=project_name, billing_account_id=account_id)
            return

        _log(
            LOG_THRESHOLD_REACHED,
            "WARNING",
            protect_scope=scope,
            project_name=project_name,
            billing_account_id=account_id,
            cost_amount=str(cost),
            budget_amount=str(budget),
        )

        if scope == SCOPE_BILLING_ACCOUNT:
            try:
                _stop_billing_account(billing_account_name, host_project, simulate)
            finally:
                # Advisory only, so it runs after the shutdown and never raises.
                _check_host(host_project, billing_account_name, _excluded_projects())
        else:
            _stop_project(project_name, account_id, simulate)
    except IgnoreEvent:
        return
    except MalformedEvent as exc:
        _log(LOG_MALFORMED, "ERROR", project_name=project_name, error=str(exc))
        return
    except ConfigError as exc:
        _log(LOG_CONFIG_ERROR, "ERROR", error=str(exc))
        return
    except Exception as exc:
        _log(
            LOG_FAILED,
            "ERROR",
            project_name=project_name,
            billing_account_id=account_id,
            error_type=type(exc).__name__,
            error=str(exc),
        )
        raise
