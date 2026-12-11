# Changelog

## 2.0.0 (unreleased)

Backward compatible: without `PROTECT_SCOPE`, the function behaves exactly like 1.1.

### Added
- **Billing-account mode** (`PROTECT_SCOPE=billing_account`): unlinks every project on the billing account that sent the notification, except `EXCLUDED_PROJECTS` and the project that hosts the function. Every project is attempted before a failure is raised for retry. Simulation checks the list and unlink permissions on the account first, then logs `would_unlink`, `kept_projects` and `unmatched_excluded` (exclusions that match no linked project).
- `ALLOWED_BILLING_ACCOUNTS`: act only on notifications from the listed billing accounts. Required in billing-account mode, optional in project mode.
- Host-project check: in billing-account mode, an ERROR is logged on every notification while the function's own project is billed to the protected account (WARNING if that project is in `EXCLUDED_PROJECTS`).
- `EXCLUDED_PROJECTS` accepts IDs with or without a `projects/` prefix, in any case.
- `scripts/deploy.sh`: enables the APIs, creates the topic and service account, grants permissions and deploys in simulation mode. Idempotent, refuses to overwrite an existing function without `FORCE=1`, and `DRY_RUN=1` prints the commands.
- Deploy commands now set `--timeout=300s`, so billing-account mode has time to unlink many projects.
- `.gcloudignore`: deploys upload only `main.py` and `requirements.txt` (never `.venv` or `.private-denylist`).
- Step 4 and `scripts/deploy.sh` grant the service account the read-only Browser role on the project, so the function can read billing status.
- Invalid configuration (an unknown `PROTECT_SCOPE`, a missing allow-list) is logged at ERROR and acknowledged instead of retried.

### Fixed
- Simulation in project mode: when the project's billing info can't be read, the permission check now uses the billing account from the notification instead of reporting `can_unlink=False`.

### Changed (after code review)
- Billing-account mode: any error while unlinking one project, not only API errors (for example `RetryError` after the client's own retries), is recorded and the remaining projects are still attempted.
- The host-project check never raises and runs after the shutdown, so a flaky or slow read can't delay or block it. Reading billing status and checking permissions also treat any error as "unknown" instead of failing.
- Live billing-account mode logs `unmatched_excluded` too, at WARNING when nothing was unlinked.
- `LOG_IGNORED` keeps its 1.1 text. Notifications from a billing account that is not allowed use a new message: `Ignoring budget notification from a billing account that is not allowed.`
- `LOG_FAILED` includes `billing_account_id`.
- `scripts/deploy.sh` stops instead of redeploying an existing function, unless `FORCE=1`, and shows the environment variables that would be replaced. It also stops when it can't tell whether a resource exists (for example missing permissions), instead of treating that as "not found", and accepts `BILLING_ACCOUNT_ID` with a `billingAccounts/` prefix or in lowercase.

### Internal (code simplification, no behavior change)
- `main.py`: simulation and live billing-account mode now share `_plan_account_shutdown`, which works out the projects to unlink, the projects kept and the unmatched exclusions. Both paths used to compute the three lists separately. `_check_host` combines its two early returns into one condition.
- `scripts/deploy.sh`: the host-account check no longer converts `BILLING_ACCOUNT_ID` to uppercase a second time; the ID is already normalized at the top of the script.
- Comments and docstrings now match the code: every outcome of `_check_account`, the ERROR level of the host-project check, notifications that are ignored at WARNING, and what a failed permission check returns. The `scripts/deploy.sh` header names the role it grants (`roles/billing.admin`) and what `DRY_RUN=1` skips. `.gcloudignore` points out that `#!include:.gitignore` is a directive, not a comment.
- `scripts/check_private_ids.py` no longer suggests installing itself as the pre-commit hook, which conflicted with `scripts/check.sh`.

### Verified on a real project
- Project mode, live: a project was unlinked with only Billing Account Administrator on the billing account.
- Billing-account mode, simulation: the permission check, `would_unlink`, `kept_projects`, `unmatched_excluded`, the host-project ERROR and the allow-list all behaved as documented.

## 1.1.0 (unreleased)

Backward compatible: an existing deployment keeps working with the same environment variables.

### Added
- Simulation mode now runs a **permission self-check** and logs `Permission check.` with `can_unlink`, so a dry run shows whether the service account could really unlink the project.
- `EXPECTED_BUDGET_ID`: act only on the listed budget IDs (Pub/Sub attribute `budgetId`). Accepts several IDs, separated by spaces or commas.
- `monitoring/`: alert policies for "shutdown triggered", "function errors" and "no budget notifications for 6 hours".
- Unit tests (`tests/`), local checks (`scripts/check.sh`, usable as a pre-commit hook), Dependabot for pip.
- `scripts/check_private_ids.py`: blocks real billing account IDs, project numbers (in service accounts and `projects/...` names) and entries from a local `.private-denylist`.
- Documentation: the credit-protection setup (credit guard + paid guard), a recovery procedure (re-arm the budget before relinking), a dedicated service account, native spend caps as an extra layer, an FAQ, and a separate Chinese README (`README.zh-CN.md`).

### Changed
- `SIMULATE_DEACTIVATION` is now fail-safe: only `false`, `0`, `no` or `off` turn simulation off. Any other value (a typo such as `ture`) keeps simulation on and logs a warning. Before, any unrecognized value meant live mode.
- Malformed notifications are logged and acknowledged instead of being retried forever. API and permission errors still raise, so they are retried.
- Errors while looking up the project ID are now logged with the other failures.
- Billing API clients are created lazily.
- Dependencies are pinned: `functions-framework==3.10.3`, `google-cloud-billing==1.21.0`, and the new `google-cloud-resource-manager==1.19.0` (needed by the permission check). Deploy with `--runtime=python313`.
- Log message for ignored budgets: `Ignoring budget notification for a different budget.`

## 1.0.0

- First release: unlink one project from its billing account when a budget notification reports `costAmount >= budgetAmount`.
