"""Unit tests for main.py and scripts/deploy.sh (dry run and a fake gcloud).

No GCP credentials or network needed.
"""

from __future__ import annotations

import base64
import json
import subprocess
from pathlib import Path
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
        "PROTECT_SCOPE",
        "ALLOWED_BILLING_ACCOUNTS",
        "EXCLUDED_PROJECTS",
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
    # "0.30" and "0.3" are equal as Decimals, whatever their spelling.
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


# --- Allow-list in project mode -------------------------------------------------


def test_project_mode_allow_list_ignores_other_accounts(billing, monkeypatch, capsys):
    monkeypatch.setenv("ALLOWED_BILLING_ACCOUNTS", "000000-000000-000000")
    main.stop_billing(event(notification(100), {"billingAccountId": "OTHER-BILLING-ACCOUNT"}))
    assert billing.updates == []
    assert main.LOG_IGNORED_ACCOUNT in messages(capsys)


def test_project_mode_allow_list_matches_case_and_prefix(billing, monkeypatch):
    monkeypatch.setenv("ALLOWED_BILLING_ACCOUNTS", "billingAccounts/TEST-ACCOUNT-A")
    main.stop_billing(event(notification(100), {"billingAccountId": "test-account-a"}))
    assert billing.updates == [(PROJECT, "")]


# --- Billing-account mode -------------------------------------------------------

OTHER_ACCOUNT = "billingAccounts/OTHER-BILLING-ACCOUNT"
ACCOUNT_ATTRS = {"billingAccountId": "000000-000000-000000", "budgetId": "budget-1"}


class FakeAccountBillingClient:
    """A billing account with linked projects; the host project is billed elsewhere."""

    def __init__(self, linked=("alpha", "beta", "gamma"), host_account=OTHER_ACCOUNT):
        self.linked = set(linked)
        self.host_account = host_account
        self.fail = set()
        self.list_error = None
        self.account_permissions = []
        self.updates = []

    def list_project_billing_info(self, name):
        assert name == ACCOUNT
        if self.list_error:
            raise self.list_error
        return [
            SimpleNamespace(project_id=p, billing_enabled=True, billing_account_name=ACCOUNT)
            for p in self.linked
        ]

    def get_project_billing_info(self, name):
        project_id = name.removeprefix("projects/")
        if project_id in self.linked:
            return SimpleNamespace(billing_enabled=True, billing_account_name=ACCOUNT)
        return SimpleNamespace(
            billing_enabled=bool(self.host_account), billing_account_name=self.host_account
        )

    def update_project_billing_info(self, name, project_billing_info):
        project_id = name.removeprefix("projects/")
        if project_id in self.fail:
            raise exceptions.PermissionDenied("denied")
        self.linked.discard(project_id)
        self.updates.append(name)
        return SimpleNamespace(billing_enabled=False)

    def test_iam_permissions(self, resource, permissions):
        assert resource == ACCOUNT
        return SimpleNamespace(permissions=[p for p in permissions if p in self.account_permissions])


@pytest.fixture
def account(monkeypatch):
    monkeypatch.setenv("PROTECT_SCOPE", "billing_account")
    monkeypatch.setenv("ALLOWED_BILLING_ACCOUNTS", "000000-000000-000000")
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "host")
    client = FakeAccountBillingClient()
    monkeypatch.setattr(main, "_billing_client", lambda: client)
    return client


def test_account_mode_unlinks_every_project(account, capsys):
    main.stop_billing(event(notification(100), ACCOUNT_ATTRS))
    assert account.updates == ["projects/alpha", "projects/beta", "projects/gamma"]
    entries = logs(capsys)
    assert [e["message"] for e in entries].count(main.LOG_DISABLED) == 3
    done = next(e for e in entries if e["message"] == main.LOG_ACCOUNT_DONE)
    assert done["unlinked"] == ["alpha", "beta", "gamma"] and done["failed"] == []


def test_account_mode_below_budget_does_nothing(account, capsys):
    main.stop_billing(event(notification(99), ACCOUNT_ATTRS))
    assert account.updates == []
    assert main.LOG_BELOW_BUDGET in messages(capsys)


def test_account_mode_respects_excluded_projects(account, monkeypatch, capsys):
    monkeypatch.setenv("EXCLUDED_PROJECTS", "beta, gamma")
    main.stop_billing(event(notification(100), ACCOUNT_ATTRS))
    assert account.updates == ["projects/alpha"]
    done = next(e for e in logs(capsys) if e["message"] == main.LOG_ACCOUNT_DONE)
    assert done["kept_projects"] == ["beta", "gamma"]


def test_account_mode_never_unlinks_host_and_reports_it(monkeypatch, account, capsys):
    account.linked.add("host")
    main.stop_billing(event(notification(100), ACCOUNT_ATTRS))
    assert "projects/host" not in account.updates
    host_log = next(e for e in logs(capsys) if e["message"] == main.LOG_HOST_ON_ACCOUNT)
    assert host_log["severity"] == "ERROR"


def test_account_mode_host_check_runs_below_budget(account, capsys):
    account.linked.add("host")
    main.stop_billing(event(notification(1), ACCOUNT_ATTRS))
    assert main.LOG_HOST_ON_ACCOUNT in messages(capsys)


def test_account_mode_excluded_host_is_only_a_warning(account, monkeypatch, capsys):
    account.linked.add("host")
    monkeypatch.setenv("EXCLUDED_PROJECTS", "host")
    main.stop_billing(event(notification(1), ACCOUNT_ATTRS))
    host_log = next(e for e in logs(capsys) if e["message"] == main.LOG_HOST_ON_ACCOUNT)
    assert host_log["severity"] == "WARNING"


def test_account_mode_host_elsewhere_is_silent(account, capsys):
    main.stop_billing(event(notification(1), ACCOUNT_ATTRS))
    assert main.LOG_HOST_ON_ACCOUNT not in messages(capsys)


def test_account_mode_partial_failure_finishes_then_raises(account, capsys):
    account.fail = {"beta"}
    with pytest.raises(RuntimeError):
        main.stop_billing(event(notification(100), ACCOUNT_ATTRS))
    assert account.updates == ["projects/alpha", "projects/gamma"]
    entries = logs(capsys)
    assert main.LOG_UNLINK_FAILED in [e["message"] for e in entries]
    done = next(e for e in entries if e["message"] == main.LOG_ACCOUNT_DONE)
    assert done["failed"] == ["beta"] and done["severity"] == "ERROR"
    assert entries[-1]["message"] == main.LOG_FAILED


def test_account_mode_retry_only_touches_remaining_projects(account):
    account.fail = {"beta"}
    with pytest.raises(RuntimeError):
        main.stop_billing(event(notification(100), ACCOUNT_ATTRS))
    account.fail = set()
    main.stop_billing(event(notification(100), ACCOUNT_ATTRS))
    assert account.updates == ["projects/alpha", "projects/gamma", "projects/beta"]


def test_account_mode_nothing_linked(account, capsys):
    account.linked = set()
    main.stop_billing(event(notification(100), ACCOUNT_ATTRS))
    assert account.updates == []
    assert main.LOG_NOTHING_TO_UNLINK in messages(capsys)


def test_account_mode_list_error_raises_for_retry(account, capsys):
    account.list_error = exceptions.PermissionDenied("no list")
    with pytest.raises(exceptions.PermissionDenied):
        main.stop_billing(event(notification(100), ACCOUNT_ATTRS))
    assert messages(capsys)[-1] == main.LOG_FAILED


def test_account_mode_simulation_lists_targets_and_checks_permissions(account, monkeypatch, capsys):
    monkeypatch.setenv("SIMULATE_DEACTIVATION", "true")
    account.account_permissions = [main.LIST_PERMISSION, main.BILLING_ACCOUNT_PERMISSION]
    main.stop_billing(event(notification(100), ACCOUNT_ATTRS))
    assert account.updates == []
    entries = logs(capsys)
    check = next(e for e in entries if e["message"] == main.LOG_PERMISSION_CHECK)
    assert check["can_list"] is True and check["can_unlink"] is True
    simulated = next(e for e in entries if e["message"] == main.LOG_SIMULATED)
    assert simulated["would_unlink"] == ["alpha", "beta", "gamma"]
    assert simulated["can_unlink"] is True


def test_account_mode_simulation_reports_missing_permissions(account, monkeypatch, capsys):
    monkeypatch.setenv("SIMULATE_DEACTIVATION", "true")
    account.account_permissions = [main.LIST_PERMISSION]
    main.stop_billing(event(notification(100), ACCOUNT_ATTRS))
    check = next(e for e in logs(capsys) if e["message"] == main.LOG_PERMISSION_CHECK)
    assert check["severity"] == "ERROR" and check["can_unlink"] is False


def test_account_mode_ignores_accounts_not_allowed(account, capsys):
    attrs = {**ACCOUNT_ATTRS, "billingAccountId": "OTHER-BILLING-ACCOUNT"}
    main.stop_billing(event(notification(100), attrs))
    assert account.updates == []
    assert main.LOG_IGNORED_ACCOUNT in messages(capsys)


def test_account_mode_missing_account_attribute_is_malformed(account, capsys):
    main.stop_billing(event(notification(100), {"budgetId": "budget-1"}))
    assert account.updates == []
    assert main.LOG_MALFORMED in messages(capsys)


def test_account_mode_requires_allow_list(account, monkeypatch, capsys):
    monkeypatch.delenv("ALLOWED_BILLING_ACCOUNTS")
    main.stop_billing(event(notification(100), ACCOUNT_ATTRS))
    assert account.updates == []
    entry = logs(capsys)[-1]
    assert entry["message"] == main.LOG_CONFIG_ERROR and entry["severity"] == "ERROR"


def test_account_mode_respects_expected_budget_id(account, monkeypatch):
    monkeypatch.setenv("EXPECTED_BUDGET_ID", "budget-2")
    main.stop_billing(event(notification(100), ACCOUNT_ATTRS))
    assert account.updates == []


def test_account_mode_ignores_target_project_id(account):
    # TARGET_PROJECT_ID is set by the autouse fixture; it must not narrow the scope.
    main.stop_billing(event(notification(100), ACCOUNT_ATTRS))
    assert len(account.updates) == 3


@pytest.mark.parametrize("value", ["billing-account", " Billing_Account "])
def test_protect_scope_spellings(account, monkeypatch, value):
    monkeypatch.setenv("PROTECT_SCOPE", value)
    main.stop_billing(event(notification(100), ACCOUNT_ATTRS))
    assert len(account.updates) == 3


def test_unknown_protect_scope_is_a_config_error(billing, monkeypatch, capsys):
    monkeypatch.setenv("PROTECT_SCOPE", "acount")
    main.stop_billing(event(notification(100)))
    assert billing.updates == []
    assert messages(capsys)[-1] == main.LOG_CONFIG_ERROR


def test_host_project_id_ignores_target_project_id(monkeypatch):
    monkeypatch.setenv("GCP_PROJECT", "host")
    assert main.host_project_id() == "host"
    assert main.get_project_id() == "test-project"


# --- scripts/deploy.sh ----------------------------------------------------------

DEPLOY = Path(__file__).resolve().parent.parent / "scripts" / "deploy.sh"


def dry_run(**settings):
    env = {"PATH": "/usr/bin:/bin", "DRY_RUN": "1", **settings}
    result = subprocess.run(["bash", str(DEPLOY)], env=env, capture_output=True, text=True)
    result.stdout = result.stdout.replace("\\", "")  # undo printf %q escaping
    return result


def test_deploy_dry_run_project_mode():
    result = dry_run(PROJECT_ID="demo", BILLING_ACCOUNT_ID="XXXXXX-XXXXXX-XXXXXX")
    assert result.returncode == 0, result.stderr
    assert "SIMULATE_DEACTIVATION=true" in result.stdout
    assert "TARGET_PROJECT_ID=demo" in result.stdout
    assert "ALLOWED_BILLING_ACCOUNTS" not in result.stdout
    assert "EXPECTED_BUDGET_ID is empty" in result.stderr


def test_deploy_dry_run_billing_account_mode():
    result = dry_run(
        PROJECT_ID="demo",
        BILLING_ACCOUNT_ID="XXXXXX-XXXXXX-XXXXXX",
        PROTECT_SCOPE="billing-account",
        EXCLUDED_PROJECTS="keep-a,keep-b",
        EXPECTED_BUDGET_ID="b1",
    )
    assert result.returncode == 0, result.stderr
    assert "PROTECT_SCOPE=billing_account" in result.stdout
    assert "ALLOWED_BILLING_ACCOUNTS=XXXXXX-XXXXXX-XXXXXX|EXCLUDED_PROJECTS=keep-a,keep-b" in result.stdout
    assert "TARGET_PROJECT_ID" not in result.stdout


@pytest.mark.parametrize(
    "settings",
    [
        {"BILLING_ACCOUNT_ID": "XXXXXX-XXXXXX-XXXXXX"},
        {"PROJECT_ID": "demo"},
        {"PROJECT_ID": "demo", "BILLING_ACCOUNT_ID": "X", "PROTECT_SCOPE": "acount"},
    ],
)
def test_deploy_rejects_bad_settings(settings):
    result = dry_run(**settings)
    assert result.returncode != 0
    assert "gcloud" not in result.stdout


# --- Billing-account mode: simulation and exclusions ----------------------------


def test_account_mode_simulation_without_list_permission(account, monkeypatch, capsys):
    monkeypatch.setenv("SIMULATE_DEACTIVATION", "true")
    account.list_error = exceptions.PermissionDenied("no list")
    account.account_permissions = [main.BILLING_ACCOUNT_PERMISSION]
    main.stop_billing(event(notification(100), ACCOUNT_ATTRS))  # acknowledged, not retried
    entries = logs(capsys)
    check = next(e for e in entries if e["message"] == main.LOG_PERMISSION_CHECK)
    assert check["can_list"] is False and check["severity"] == "ERROR"
    simulated = next(e for e in entries if e["message"] == main.LOG_SIMULATED)
    assert simulated["can_unlink"] is False and simulated["would_unlink"] is None


def test_account_mode_simulation_with_nothing_to_unlink(account, monkeypatch, capsys):
    monkeypatch.setenv("SIMULATE_DEACTIVATION", "true")
    monkeypatch.setenv("EXCLUDED_PROJECTS", "alpha beta gamma")
    account.account_permissions = [main.LIST_PERMISSION, main.BILLING_ACCOUNT_PERMISSION]
    main.stop_billing(event(notification(100), ACCOUNT_ATTRS))
    entries = logs(capsys)
    assert main.LOG_PERMISSION_CHECK in [e["message"] for e in entries]
    simulated = next(e for e in entries if e["message"] == main.LOG_SIMULATED)
    assert simulated["would_unlink"] == [] and simulated["kept_projects"] == ["alpha", "beta", "gamma"]


def test_account_mode_simulation_reports_unmatched_exclusions(account, monkeypatch, capsys):
    monkeypatch.setenv("SIMULATE_DEACTIVATION", "true")
    monkeypatch.setenv("EXCLUDED_PROJECTS", "alpha,typo-project")
    account.account_permissions = [main.LIST_PERMISSION, main.BILLING_ACCOUNT_PERMISSION]
    main.stop_billing(event(notification(100), ACCOUNT_ATTRS))
    simulated = next(e for e in logs(capsys) if e["message"] == main.LOG_SIMULATED)
    assert simulated["unmatched_excluded"] == ["typo-project"]


def test_excluded_projects_accept_prefix_case_and_mixed_separators(account, monkeypatch):
    monkeypatch.setenv("EXCLUDED_PROJECTS", "projects/Alpha ,\tbeta")
    main.stop_billing(event(notification(100), ACCOUNT_ATTRS))
    assert account.updates == ["projects/gamma"]


def test_account_mode_host_check_read_failure_is_a_warning(account, monkeypatch, capsys):
    def boom(name):
        raise exceptions.ServiceUnavailable("down")

    monkeypatch.setattr(account, "get_project_billing_info", boom)
    main.stop_billing(event(notification(1), ACCOUNT_ATTRS))
    entries = logs(capsys)
    assert main.LOG_HOST_ON_ACCOUNT not in [e["message"] for e in entries]
    assert any(e["severity"] == "WARNING" and "own project" in e["message"] for e in entries)


def test_simulation_uses_notification_account_when_billing_info_unreadable(
    billing, projects, monkeypatch, capsys
):
    monkeypatch.setenv("SIMULATE_DEACTIVATION", "true")
    billing.info_error = exceptions.PermissionDenied("no project role")
    billing.account_permissions = [main.BILLING_ACCOUNT_PERMISSION]
    main.stop_billing(event(notification(100), {"billingAccountId": "000000-000000-000000"}))
    check = next(e for e in logs(capsys) if e["message"] == main.LOG_PERMISSION_CHECK)
    assert check["billing_account_name"] == ACCOUNT and check["can_unlink"] is True


# --- Error handling, live unmatched exclusions, stable log messages -------------


def test_account_mode_non_api_error_still_attempts_every_project(account, monkeypatch, capsys):
    real_update = account.update_project_billing_info

    def flaky(name, project_billing_info):
        if name == "projects/beta":
            raise exceptions.RetryError("deadline exceeded", cause=None)
        return real_update(name, project_billing_info)

    monkeypatch.setattr(account, "update_project_billing_info", flaky)
    with pytest.raises(RuntimeError):
        main.stop_billing(event(notification(100), ACCOUNT_ATTRS))
    assert account.updates == ["projects/alpha", "projects/gamma"]
    done = next(e for e in logs(capsys) if e["message"] == main.LOG_ACCOUNT_DONE)
    assert done["failed"] == ["beta"]


def test_host_check_failure_never_blocks_the_shutdown(account, monkeypatch, capsys):
    def broken(name):
        raise exceptions.RetryError("deadline exceeded", cause=None)

    monkeypatch.setattr(account, "get_project_billing_info", broken)
    main.stop_billing(event(notification(100), ACCOUNT_ATTRS))
    assert account.updates == ["projects/alpha", "projects/beta", "projects/gamma"]
    entries = logs(capsys)
    messages_in_order = [e["message"] for e in entries]
    assert messages_in_order.index(main.LOG_ACCOUNT_DONE) < len(messages_in_order) - 1
    assert entries[-1]["severity"] == "WARNING"


def test_host_check_runs_after_the_shutdown(account, capsys):
    account.linked.add("host")
    main.stop_billing(event(notification(100), ACCOUNT_ATTRS))
    order = [e["message"] for e in logs(capsys)]
    assert order.index(main.LOG_ACCOUNT_DONE) < order.index(main.LOG_HOST_ON_ACCOUNT)


def test_unreadable_billing_info_of_any_kind_still_unlinks(billing):
    billing.info_error = exceptions.RetryError("deadline exceeded", cause=None)
    main.stop_billing(event(notification(100)))
    assert billing.updates == [(PROJECT, "")]


def test_live_mode_reports_unmatched_exclusions(account, monkeypatch, capsys):
    monkeypatch.setenv("EXCLUDED_PROJECTS", "alpha typo-project")
    main.stop_billing(event(notification(100), ACCOUNT_ATTRS))
    done = next(e for e in logs(capsys) if e["message"] == main.LOG_ACCOUNT_DONE)
    assert done["unmatched_excluded"] == ["typo-project"]


def test_nothing_to_unlink_warns_about_unmatched_exclusions(account, monkeypatch, capsys):
    monkeypatch.setenv("EXCLUDED_PROJECTS", "alpha beta gamma typo-project")
    main.stop_billing(event(notification(100), ACCOUNT_ATTRS))
    entry = next(e for e in logs(capsys) if e["message"] == main.LOG_NOTHING_TO_UNLINK)
    assert entry["severity"] == "WARNING" and entry["unmatched_excluded"] == ["typo-project"]


def test_ignored_budget_message_is_unchanged_since_1_1():
    assert main.LOG_IGNORED == "Ignoring budget notification for a different budget."


def test_failure_log_names_the_billing_account(account, capsys):
    account.list_error = exceptions.ServiceUnavailable("down")
    with pytest.raises(exceptions.ServiceUnavailable):
        main.stop_billing(event(notification(100), ACCOUNT_ATTRS))
    assert logs(capsys)[-1]["billing_account_id"] == "000000-000000-000000"


# --- deploy.sh against a fake gcloud --------------------------------------------

FAKE_GCLOUD = """#!/bin/sh
echo "gcloud $*" >> "$FAKE_LOG"
case "$*" in
  "projects describe"*) echo 123456789012 ;;
  "functions describe"*)
    case "$FAKE_FUNCTION" in
      exists) echo "serviceConfig: {environmentVariables: {EXCLUDED_PROJECTS: keep-me}}" ;;
      denied) echo "ERROR: PERMISSION_DENIED: caller lacks permission" >&2; exit 1 ;;
      *) echo "ERROR: Resource 'functions/x' was not found" >&2; exit 1 ;;
    esac ;;
  "billing projects describe"*) echo "billingAccounts/XXXXXX-XXXXXX-XXXXXX" ;;
  *describe*) echo "ERROR: NOT_FOUND: Resource not found" >&2; exit 1 ;;
esac
exit 0
"""


def fake_deploy(tmp_path, function="absent", **settings):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    gcloud = bin_dir / "gcloud"
    gcloud.write_text(FAKE_GCLOUD)
    gcloud.chmod(0o755)
    log = tmp_path / "gcloud.log"
    log.write_text("")
    env = {
        "PATH": f"{bin_dir}:/usr/bin:/bin",
        "FAKE_LOG": str(log),
        "FAKE_FUNCTION": function,
        "PROJECT_ID": "demo",
        "BILLING_ACCOUNT_ID": "XXXXXX-XXXXXX-XXXXXX",
        "EXPECTED_BUDGET_ID": "b1",
        **settings,
    }
    result = subprocess.run(["bash", str(DEPLOY)], env=env, capture_output=True, text=True)
    return result, log.read_text()


def test_deploy_creates_a_new_function(tmp_path):
    result, calls = fake_deploy(tmp_path)
    assert result.returncode == 0, result.stderr
    assert "functions deploy" in calls


def test_deploy_refuses_to_overwrite_an_existing_function(tmp_path):
    result, calls = fake_deploy(tmp_path, function="exists")
    assert result.returncode != 0
    assert "FORCE=1" in result.stderr and "keep-me" in result.stderr
    assert "functions deploy" not in calls
    # Stops before granting any role (the APIs are already enabled by then).
    assert "add-iam-policy-binding" not in calls


def test_deploy_overwrites_with_force(tmp_path):
    result, calls = fake_deploy(tmp_path, function="exists", FORCE="1")
    assert result.returncode == 0, result.stderr
    assert "functions deploy" in calls


def test_deploy_stops_when_existence_is_unknown(tmp_path):
    result, calls = fake_deploy(tmp_path, function="denied")
    assert result.returncode != 0
    assert "PERMISSION_DENIED" in result.stderr
    assert "functions deploy" not in calls


def test_deploy_normalizes_the_billing_account_id(tmp_path):
    result, calls = fake_deploy(
        tmp_path,
        BILLING_ACCOUNT_ID="billingAccounts/xxxxxx-xxxxxx-xxxxxx",
        PROTECT_SCOPE="billing_account",
    )
    assert result.returncode == 0, result.stderr
    assert "billed to the account it protects" in result.stderr
    assert "ALLOWED_BILLING_ACCOUNTS=XXXXXX-XXXXXX-XXXXXX" in calls
