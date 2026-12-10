# Changelog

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
