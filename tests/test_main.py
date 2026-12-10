"""Unit tests for main.py. No GCP credentials or network needed."""

from __future__ import annotations

import base64
import json
from types import SimpleNamespace

import pytest
from google.api_core import exceptions

import main

PROJECT = "projects/test-project"
ACCOUNT = "billingAccounts/000000-000000-000000"


class FakeBillingClient:
    def __init__(
        self, enabled=True, account=ACCOUNT, info_error=None, update_error=None, account_permissions=()
    ):
        self.enabled = enabled
        self.account = account
        self.info_error = info_error
        self.update_error = update_error
        self.account_permissions = list(account_permissions)
        self.updates = []

    def get_project_billing_info(self, name):
        if self.info_error:
            raise self.info_error
        return SimpleNamespace(billing_enabled=self.enabled, billing_account_name=self.account)

    def update_project_billing_info(self, name, project_billing_info):
        if self.update_error:
            raise self.update_error
        self.updates.append((name, project_billing_info.billing_account_name))
        return SimpleNamespace(billing_enabled=False)

    def test_iam_permissions(self, resource, permissions):
        return SimpleNamespace(permissions=[p for p in permissions if p in self.account_permissions])


class FakeProjectsClient:
    def __init__(self, permissions=(), error=None):
        self.permissions = list(permissions)
        self.error = error

    def test_iam_permissions(self, request):
        if self.error:
            raise self.error
        return SimpleNamespace(permissions=[p for p in request["permissions"] if p in self.permissions])


@pytest.fixture(autouse=True)
def env(monkeypatch):
    for name in (
        "SIMULATE_DEACTIVATION",
        "EXPECTED_BUDGET_ID",
        "EXPECTED_BUDGET_NAME",
        "GCP_PROJECT",
        "GOOGLE_CLOUD_PROJECT",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("TARGET_PROJECT_ID", "test-project")
    monkeypatch.setenv("SIMULATE_DEACTIVATION", "false")


@pytest.fixture
def billing(monkeypatch):
    client = FakeBillingClient()
    monkeypatch.setattr(main, "_billing_client", lambda: client)
    return client


@pytest.fixture
def projects(monkeypatch):
    client = FakeProjectsClient()
    monkeypatch.setattr(main, "_projects_client", lambda: client)
    return client


def event(payload=None, attributes=None, raw=None):
    if raw is None:
        raw = base64.b64encode(json.dumps(payload).encode()).decode()
    message = {"data": raw}
    if attributes is not None:
        message["attributes"] = attributes
    return SimpleNamespace(data={"message": message})


def notification(cost, budget=100, **extra):
    return {
        "budgetDisplayName": "Hard-Stop-Budget",
        "costAmount": cost,
        "budgetAmount": budget,
        "currencyCode": "USD",
        **extra,
    }


def logs(capsys):
    return [json.loads(line) for line in capsys.readouterr().out.splitlines() if line.strip()]


def messages(capsys):
    return [entry["message"] for entry in logs(capsys)]


def test_below_budget_does_nothing(billing, capsys):
    main.stop_billing(event(notification(99.99)))
    assert billing.updates == []
    assert main.LOG_BELOW_BUDGET in messages(capsys)


def test_reaching_budget_unlinks(billing, capsys):
    main.stop_billing(event(notification(100)))
    assert billing.updates == [(PROJECT, "")]
    assert main.LOG_DISABLED in messages(capsys)


def test_amounts_compared_as_decimals(billing):
    # 0.1 + 0.2 style float issues must not matter.
    main.stop_billing(event(notification("0.30", budget="0.3")))
    assert billing.updates == [(PROJECT, "")]


def test_already_disabled_is_idempotent(billing, capsys):
    billing.enabled = False
    main.stop_billing(event(notification(150)))
    assert billing.updates == []
    assert main.LOG_ALREADY_DISABLED in messages(capsys)


def test_unreadable_billing_status_still_unlinks(billing):
    billing.info_error = exceptions.PermissionDenied("no")
    main.stop_billing(event(notification(150)))
    assert billing.updates == [(PROJECT, "")]


def test_unlink_failure_raises_for_retry(billing, capsys):
    billing.update_error = exceptions.PermissionDenied("denied")
    with pytest.raises(exceptions.PermissionDenied):
        main.stop_billing(event(notification(150)))
    assert main.LOG_FAILED in messages(capsys)


def test_simulation_does_not_unlink_and_checks_permissions(billing, projects, monkeypatch, capsys):
    monkeypatch.setenv("SIMULATE_DEACTIVATION", "true")
    billing.account_permissions = [main.BILLING_ACCOUNT_PERMISSION]
    main.stop_billing(event(notification(150)))
    assert billing.updates == []
    entries = logs(capsys)
    check = next(e for e in entries if e["message"] == main.LOG_PERMISSION_CHECK)
    assert check["can_unlink"] is True
    assert check["billing_account_permission"] is True
    assert check["project_permission"] is False
    assert main.LOG_SIMULATED in [e["message"] for e in entries]


def test_simulation_reports_missing_permissions(billing, projects, monkeypatch, capsys):
    monkeypatch.setenv("SIMULATE_DEACTIVATION", "true")
    projects.error = exceptions.PermissionDenied("no")
    main.stop_billing(event(notification(150)))
    check = next(e for e in logs(capsys) if e["message"] == main.LOG_PERMISSION_CHECK)
    assert check["can_unlink"] is False
    assert check["severity"] == "ERROR"


def test_project_permission_alone_counts(billing, projects, monkeypatch, capsys):
    monkeypatch.setenv("SIMULATE_DEACTIVATION", "true")
    projects.permissions = [main.PROJECT_PERMISSION]
    main.stop_billing(event(notification(150)))
    check = next(e for e in logs(capsys) if e["message"] == main.LOG_PERMISSION_CHECK)
    assert check["can_unlink"] is True


@pytest.mark.parametrize("value", [None, "", "  "])
def test_simulation_is_the_default(billing, projects, monkeypatch, value):
    if value is None:
        monkeypatch.delenv("SIMULATE_DEACTIVATION")
    else:
        monkeypatch.setenv("SIMULATE_DEACTIVATION", value)
    main.stop_billing(event(notification(150)))
    assert billing.updates == []


@pytest.mark.parametrize("value", ["ture", "enabled", "flase", "Ture "])
def test_unrecognized_simulation_value_stays_safe(billing, projects, monkeypatch, capsys, value):
    monkeypatch.setenv("SIMULATE_DEACTIVATION", value)
    main.stop_billing(event(notification(150)))
    assert billing.updates == []
    assert "Unrecognized SIMULATE_DEACTIVATION value. Staying in simulation mode." in messages(capsys)


@pytest.mark.parametrize("value", ["false", "FALSE", " 0 ", "no", "off"])
def test_explicit_false_values_go_live(billing, monkeypatch, value):
    monkeypatch.setenv("SIMULATE_DEACTIVATION", value)
    main.stop_billing(event(notification(150)))
    assert billing.updates == [(PROJECT, "")]


def test_expected_budget_id_ignores_other_budgets(billing, monkeypatch, capsys):
    monkeypatch.setenv("EXPECTED_BUDGET_ID", "budget-a")
    main.stop_billing(event(notification(150), attributes={"budgetId": "budget-b"}))
    assert billing.updates == []
    assert main.LOG_IGNORED in messages(capsys)


def test_expected_budget_id_rejects_missing_attribute(billing, monkeypatch):
    monkeypatch.setenv("EXPECTED_BUDGET_ID", "budget-a")
    main.stop_billing(event(notification(150)))
    assert billing.updates == []


def test_expected_budget_id_matches(billing, monkeypatch):
    monkeypatch.setenv("EXPECTED_BUDGET_ID", "budget-a")
    main.stop_billing(event(notification(150), attributes={"budgetId": "budget-a"}))
    assert billing.updates == [(PROJECT, "")]


@pytest.mark.parametrize("value", ["budget-a budget-b", "budget-a,budget-b", " budget-b , budget-a "])
def test_expected_budget_id_accepts_several_ids(billing, monkeypatch, value):
    monkeypatch.setenv("EXPECTED_BUDGET_ID", value)
    main.stop_billing(event(notification(150), attributes={"budgetId": "budget-b"}))
    assert billing.updates == [(PROJECT, "")]


def test_expected_budget_name_ignores_other_budgets(billing, monkeypatch):
    monkeypatch.setenv("EXPECTED_BUDGET_NAME", "Other")
    main.stop_billing(event(notification(150)))
    assert billing.updates == []


@pytest.mark.parametrize(
    "bad_event",
    [
        SimpleNamespace(data={}),
        SimpleNamespace(data=None),
        event(raw="not base64 json!!"),
        event(raw=base64.b64encode(b"[1, 2]").decode()),
        event({"budgetAmount": 100}),
        event(notification("abc")),
        event(notification(True)),
        event(notification("NaN")),
        event(notification(150, budget="Infinity")),
    ],
)
def test_malformed_events_are_acknowledged(billing, bad_event, capsys):
    main.stop_billing(bad_event)  # must not raise: retrying can never succeed
    assert billing.updates == []
    assert main.LOG_MALFORMED in messages(capsys)


def test_project_id_lookup_order(monkeypatch):
    monkeypatch.delenv("TARGET_PROJECT_ID")
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "from-google-cloud-project")
    assert main.get_project_id() == "from-google-cloud-project"
    monkeypatch.setenv("GCP_PROJECT", "from-gcp-project")
    assert main.get_project_id() == "from-gcp-project"
    monkeypatch.setenv("TARGET_PROJECT_ID", "explicit")
    assert main.get_project_id() == "explicit"


def test_metadata_failure_raises_for_retry(billing, monkeypatch):
    monkeypatch.delenv("TARGET_PROJECT_ID")

    def unreachable(*args, **kwargs):
        raise OSError("metadata server unreachable")

    monkeypatch.setattr(main.urllib.request, "urlopen", unreachable)
    with pytest.raises(OSError):
        main.stop_billing(event(notification(150)))
    assert billing.updates == []
