# GCP Billing Hardstop

**English** | [简体中文](README.zh-CN.md)

An automatic circuit breaker for Google Cloud: when a budget is reached, a Cloud Run function **unlinks your project from its billing account**, so a leaked API key or a runaway AI agent cannot keep spending.

It builds on Google's official [Disable billing usage with notifications](https://docs.cloud.google.com/billing/docs/how-to/disable-billing-with-notifications) tutorial and hardens it for real use: simulation mode with a permission self-check, budget-ID scoping, idempotent handling of duplicate notifications, a credit-protection setup, alert policies that tell you when the breaker trips or breaks, and a tested recovery procedure.

## Why

Budget alerts only send email. If a key leaks while you sleep, or an autonomous agent (OpenClaw, AutoGPT and the like) loops on an LLM API, the bill can grow by thousands before you read the message. Solo developers and small teams need something that **acts**.

Since October 2026, Google Cloud also offers native **spend caps** for a few services (see [Defense in depth](#defense-in-depth)). They are the fastest layer for AI APIs, but each cap covers a single service in a single project. This project remains the **project-wide backstop**: it stops everything, including Compute Engine, Cloud SQL, storage and any service that spend caps don't cover.

## How it works

```text
Cloud Billing budget ──(several times a day)──▶ Pub/Sub topic ──▶ Cloud Run function ──▶ Cloud Billing API
                                                                    stop_billing()          unlink project
```

1. A **budget** publishes its status to a Pub/Sub topic several times a day, even when nothing is spent.
2. The **function** `stop_billing()` decodes each notification. When `costAmount >= budgetAmount`, it unlinks the project from its billing account, or, in [billing-account mode](#protect-one-project-or-a-whole-billing-account), every project on the billing account.
3. Without a billing account, Google stops the project's paid services, including this function.

What `main.py` adds on top of the official sample:

| Feature | Why it matters |
|---|---|
| `SIMULATE_DEACTIVATION=true` by default, with a **permission self-check** | A dry run tells you whether the service account could really unlink the project, instead of finding out during a real incident. |
| `EXPECTED_BUDGET_ID` | Acts only on the budgets you name. IDs are unique; display names can be duplicated or renamed. |
| `PROTECT_SCOPE=billing_account` | Protects credits shared by many projects: unlinks every project on the billing account, except the ones you exclude. |
| Idempotent | Notifications are delivered at least once and can arrive twice or out of order. Billing status is checked before every unlink. |
| Retry only what can succeed | Malformed messages are logged and dropped; API and permission errors raise so that Pub/Sub retries them. |
| Structured logs with stable messages | The [alert policies](#step-9-set-up-alerts) in `monitoring/` match on them. |
| `scripts/deploy.sh` | Sets up the service account, topic, permissions and function in one command, always in simulation mode. |
| Unit tests | Every branch of the shutdown logic is tested without touching GCP. |

## Important limitations

1. **It is not real-time.** Notifications arrive several times a day, but the cost data behind them can lag by several hours. A burst of usage is often reported 3 to 6 hours after it happened. Set the budget **below** the most you can afford to lose.
2. **It is destructive.** Unlinking stops every service in the project (in billing-account mode, in every project on the account), free-tier services included. Google warns that resources "might be irretrievably deleted". Back up anything you cannot lose.
3. **Recovery is manual and can be slow.** After relinking, Google says resources can take up to 24 hours to come back, and some services need a manual restart. See [Recovery](#recovery-after-a-shutdown).
4. **It is not a replacement for key hygiene, quotas and least privilege.** See [Defense in depth](#defense-in-depth).

## Choose your budget setup

Decide what "too much" means before you create anything.

| Your situation | Setup | What it stops |
|---|---|---|
| You pay with real money and want a monthly ceiling | **A. Monthly cap**: one monthly budget, credits *not* subtracted | Usage worth more than X this month, whether credits or cash pay for it |
| You have promotional credits on an **upgraded (paid)** billing account and never want to spend real money | **B. Credit protection**: two budgets, both connected to the function | 1. Credits are about to run out (keeps a buffer). 2. Any real-money spend appears. |

Why setup B uses two budgets:

- **Credit guard.** A custom period that starts today and has no end date, so it never resets. It subtracts every credit type except promotional credits, so its cost equals "what is being paid with promotional credits". Set the amount to **remaining credits − buffer**. When it fires, only the buffer is left.
- **Paid guard.** A monthly budget that subtracts all credits, so its cost is real money only. Set it to a token amount such as 1 USD. It catches what the credit guard misses: credits that expire early, SKUs that credits don't cover, or a balance you read wrong.

> A billing account that is still a **free trial** (not upgraded) is never charged real money: it stops when the trial credits run out. You need this project once you upgrade.

### Protect one project or a whole billing account

| `PROTECT_SCOPE` | What is unlinked | Use it when |
|---|---|---|
| `project` (default) | `TARGET_PROJECT_ID` only | The budget is about one project. |
| `billing_account` | **Every** project linked to the billing account, except `EXCLUDED_PROJECTS` and the project that hosts the function | Credits or money are shared by many projects, including ones you forget about. |

Billing-account mode exists because credits belong to the billing account, not to a project. A budget filtered to one project doesn't see the others draining the same credits, and projects that Firebase or AI Studio create for you can end up on the same account without you noticing. In billing-account mode:

- Create the budgets **without** `--filter-projects`, so they count the whole account. **Switching an existing deployment?** Every budget already connected to the topic, including ones filtered to a single project, will now unlink the whole account when it fires.
- `ALLOWED_BILLING_ACCOUNTS` is required. Notifications from any other billing account are ignored.
- **Host the function in a project on a different billing account.** The function never unlinks its own project, so that project's costs are not protected; and if the protected account is ever disabled, the function goes down with it. The function logs an ERROR on every notification while its project is on the protected account. To accept this on purpose, add the host project to `EXCLUDED_PROJECTS`, and the log becomes a WARNING.
- Unlinking is attempted for every project. If some fail, the rest are still unlinked, then the error is raised and the retry handles only the projects that are still linked. A project that can never be unlinked, for example one [locked to its billing account](#prerequisites), makes every notification retry: add it to `EXCLUDED_PROJECTS`.
- The service account needs `billing.resourceAssociations.list` **and** `billing.resourceAssociations.delete` on the billing account. Billing Account Administrator has both; the project-level role is not enough here.

## Prerequisites

- **The project must not be locked to its billing account.** Google: "You can't disable billing on a project that's locked to a billing account." Check in the console under `Billing` → `Account management`, then the three dots next to your project. If `Lock billing` is not greyed out, the project is not locked.

  ![billing_unlocking](/snapshots/billing_unlocking.png)

- **You need** Owner (or equivalent) on the project, and **Billing Account Administrator** on the billing account, to grant the permissions below.
- Run all commands in **Cloud Shell** (the `>_` icon at the top right of the console) unless noted otherwise.

  ![cloud_shell](/snapshots/cloud_shell.png)

## Deployment

### Quick deploy

`scripts/deploy.sh` runs steps 1, 3, 4 and 6 below in one go. It reuses resources that already exist and **always deploys in simulation mode**, so running it again is safe. You still create the budgets (step 5), test (step 7), go live (step 8) and set up alerts (step 9) yourself.

```bash
git clone https://github.com/wenkang-deepblue/gcp-billing-hardstop.git
cd gcp-billing-hardstop

# Project mode
PROJECT_ID=YOUR_PROJECT_ID BILLING_ACCOUNT_ID=XXXXXX-XXXXXX-XXXXXX \
EXPECTED_BUDGET_ID=YOUR_BUDGET_ID scripts/deploy.sh

# Billing-account mode
PROJECT_ID=YOUR_HOST_PROJECT_ID BILLING_ACCOUNT_ID=XXXXXX-XXXXXX-XXXXXX \
PROTECT_SCOPE=billing_account EXCLUDED_PROJECTS="keep-this-project" \
EXPECTED_BUDGET_ID=YOUR_BUDGET_ID scripts/deploy.sh
```

Add `DRY_RUN=1` to print the commands without running them. The other settings are listed at the top of the script.

If the function already exists, the script stops and shows its current environment variables. Redeploying replaces **all** of them, for example `EXCLUDED_PROJECTS`, and turns simulation back on. Pass every setting you want to keep and add `FORCE=1`, or change a single variable with `--update-env-vars` (see [Configuration](#configuration-reference)).

### Step by step

Set these once per Cloud Shell session. Every command below uses them.

```bash
PROJECT_ID=YOUR_PROJECT_ID
BILLING_ACCOUNT_ID=XXXXXX-XXXXXX-XXXXXX   # Billing > Account management
REGION=us-central1
gcloud config set project "$PROJECT_ID"
PROJECT_NUMBER=$(gcloud projects describe "$PROJECT_ID" --format='value(projectNumber)')
SA="billing-killer@${PROJECT_ID}.iam.gserviceaccount.com"
```

### Step 1: Enable the APIs

```bash
gcloud services enable billingbudgets.googleapis.com cloudbilling.googleapis.com \
    cloudresourcemanager.googleapis.com pubsub.googleapis.com cloudfunctions.googleapis.com \
    cloudbuild.googleapis.com run.googleapis.com eventarc.googleapis.com \
    logging.googleapis.com monitoring.googleapis.com
```

### Step 2: Get the code

```bash
git clone https://github.com/wenkang-deepblue/gcp-billing-hardstop.git
cd gcp-billing-hardstop
```

Only `main.py` and `requirements.txt` are needed at runtime, and `.gcloudignore` makes sure only these two files are uploaded.

### Step 3: Create the Pub/Sub topic

Use one dedicated topic per protected project, so that no other budget can reach the function by accident.

```bash
gcloud pubsub topics create billing-alerts
```

### Step 4: Create a dedicated service account and grant permissions

Don't run the function as the default Compute Engine service account. Anything else in the project that runs as that account would then hold billing-account permissions too.

```bash
gcloud iam service-accounts create billing-killer --display-name="Billing Hardstop"

# Unlink permission. This is the role Google's tutorial grants.
gcloud billing accounts add-iam-policy-binding "$BILLING_ACCOUNT_ID" \
    --member="serviceAccount:$SA" --role=roles/billing.admin

# Read-only access to the project, so the function can read its billing status.
gcloud projects add-iam-policy-binding "$PROJECT_ID" \
    --member="serviceAccount:$SA" --role=roles/browser --condition=None

# Cloud Build builds the function as the default compute service account.
gcloud projects add-iam-policy-binding "$PROJECT_ID" \
    --member="serviceAccount:${PROJECT_NUMBER}-compute@developer.gserviceaccount.com" \
    --role=roles/cloudbuild.builds.builder --condition=None
```

Billing Account Administrator alone is enough to unlink; this was verified on a real project. The Browser role is needed for something else: reading the project's billing status needs `resourcemanager.projects.get` on the project. Without it, unlinking still works, but every notification logs `Unable to read billing status.`, the "already disabled" check is skipped, and in billing-account mode the host-project check can't run. If `TARGET_PROJECT_ID` is a different project, grant Browser there too.

You can also grant the billing role in the console: `Billing` → `Account management` → `Add principal`, enter the service account, choose `Billing Account Administrator`, then `Save`.

![billing_management](/snapshots/billing_management.png)

Billing Account Administrator is broad: it lets the account change budgets and permissions on the whole billing account. Unlinking only needs **one** of these permissions:

- `billing.resourceAssociations.delete` on the billing account, or
- `resourcemanager.projects.deleteBillingAssignment` on the project (Project Billing Manager).

Google's role table lists either one for unlinking, but its summary asks for roles on both sides. If you try a narrower setup, verify it with the [simulation test](#step-7-test-in-simulation-mode): the `Permission check.` log line reports what the account really has. Billing-account mode needs the account-level permissions, plus `billing.resourceAssociations.list`.

> Only if Pub/Sub was enabled in your project **on or before April 8, 2021**, also run:
> `gcloud projects add-iam-policy-binding "$PROJECT_ID" --member="serviceAccount:service-${PROJECT_NUMBER}@gcp-sa-pubsub.iam.gserviceaccount.com" --role=roles/iam.serviceAccountTokenCreator`

### Step 5: Create the budget(s)

Amounts must be in the **billing account's currency** (check `gcloud billing accounts describe "$BILLING_ACCOUNT_ID"`), and should be **whole numbers**: we have seen gcloud store `171.89` as 171 units plus 89 nanos.

**Setup A: monthly cap**

```bash
gcloud billing budgets create --billing-account="$BILLING_ACCOUNT_ID" \
    --display-name="Hard-Stop-Budget" \
    --budget-amount=100USD \
    --filter-projects="projects/$PROJECT_ID" \
    --calendar-period=month \
    --credit-types-treatment=exclude-all-credits \
    --threshold-rule=percent=0.5 --threshold-rule=percent=0.9 --threshold-rule=percent=1.0 \
    --notifications-rule-pubsub-topic="projects/$PROJECT_ID/topics/billing-alerts"
```

`exclude-all-credits` means credits are **not** subtracted. A 100 USD budget then fires after 100 USD of usage, even if credits paid for all of it. If you choose `include-all-credits` instead, the budget fires only after credits are gone **and** 100 USD of real money has been spent.

**Setup B: credit protection** (replace the amounts and the date)

```bash
# Credit guard: remaining promotional credits minus your buffer, counted from today.
gcloud billing budgets create --billing-account="$BILLING_ACCOUNT_ID" \
    --display-name="Credit-Guard" \
    --budget-amount=280USD \
    --filter-projects="projects/$PROJECT_ID" \
    --start-date=2026-12-10 \
    --credit-types-treatment=include-specified-credits \
    --filter-credit-types=SUSTAINED_USAGE_DISCOUNT,COMMITTED_USAGE_DISCOUNT,COMMITTED_USAGE_DISCOUNT_DOLLAR_BASE,DISCOUNT,FREE_TIER,SUBSCRIPTION_BENEFIT \
    --threshold-rule=percent=0.5 --threshold-rule=percent=0.9 --threshold-rule=percent=1.0 \
    --notifications-rule-pubsub-topic="projects/$PROJECT_ID/topics/billing-alerts"

# Paid guard: any real-money spend this month.
gcloud billing budgets create --billing-account="$BILLING_ACCOUNT_ID" \
    --display-name="Paid-Guard" \
    --budget-amount=1USD \
    --filter-projects="projects/$PROJECT_ID" \
    --calendar-period=month \
    --credit-types-treatment=include-all-credits \
    --threshold-rule=percent=1.0 \
    --notifications-rule-pubsub-topic="projects/$PROJECT_ID/topics/billing-alerts"
```

Read the remaining credits under `Billing` → `Credits`. That page shows amounts in the billing account's currency. Choose a buffer that covers a few hours of your worst-case usage, because cost data lags. Every time you add credits, raise the credit guard's amount.

> **Credits are shared across the billing account.** If other projects use the same account, their usage is not counted by a budget that is filtered to this project. You can drop `--filter-projects` so the credit guard counts the whole account, but in project mode the function still unlinks only `TARGET_PROJECT_ID`. To stop every project on the account, use [billing-account mode](#protect-one-project-or-a-whole-billing-account). Projects that Firebase or AI Studio create for you can sit on the same account and are easy to miss.

Write down the budget IDs for step 6:

```bash
gcloud billing budgets list --billing-account="$BILLING_ACCOUNT_ID" \
    --format="table(displayName, name.basename())"
```

You can also create budgets in the console (`Billing` → `Budgets & alerts` → `Create budget`). Under `Actions`, tick `Connect a Pub/Sub topic to this budget` and choose `billing-alerts`.

### Step 6: Deploy in simulation mode

From the `gcp-billing-hardstop` directory, put your budget ID(s) in `EXPECTED_BUDGET_ID`, separated by spaces:

```bash
gcloud functions deploy billing-killer \
    --gen2 \
    --runtime=python313 \
    --region="$REGION" \
    --source=. \
    --entry-point=stop_billing \
    --trigger-topic=billing-alerts \
    --retry \
    --service-account="$SA" \
    --trigger-service-account="$SA" \
    --max-instances=1 \
    --timeout=300s \
    --set-env-vars="TARGET_PROJECT_ID=$PROJECT_ID,SIMULATE_DEACTIVATION=true,EXPECTED_BUDGET_ID=YOUR_BUDGET_ID"

# Let the trigger invoke the function.
gcloud functions add-invoker-policy-binding billing-killer \
    --region="$REGION" --member="serviceAccount:$SA"
```

`--retry` matters: without it, a single transient failure drops the event.

If the first deploy fails with `Caller does not have required permission to use project` (Eventarc trigger validation), the newly enabled APIs are still propagating. Wait a few minutes and run the same command again.

For **billing-account mode**, replace the `--set-env-vars` line with:

```bash
    --set-env-vars="^|^PROTECT_SCOPE=billing_account|ALLOWED_BILLING_ACCOUNTS=$BILLING_ACCOUNT_ID|EXCLUDED_PROJECTS=|SIMULATE_DEACTIVATION=true|EXPECTED_BUDGET_ID=YOUR_BUDGET_ID"
```

`^|^` makes `|` the separator, so a list such as `EXCLUDED_PROJECTS=a,b` keeps its commas.

### Step 7: Test in simulation mode

Publish a fake over-budget notification. The attributes mimic what Cloud Billing sends:

```bash
gcloud pubsub topics publish billing-alerts \
    --message='{"budgetDisplayName":"Hard-Stop-Budget","costAmount":100.5,"budgetAmount":100,"budgetAmountType":"SPECIFIED_AMOUNT","costIntervalStart":"2026-12-01T00:00:00Z","currencyCode":"USD"}' \
    --attribute="budgetId=YOUR_BUDGET_ID,billingAccountId=$BILLING_ACCOUNT_ID,schemaVersion=1.0"
```

Then read the logs (wait about a minute):

```bash
gcloud logging read 'resource.type="cloud_run_revision" AND resource.labels.service_name="billing-killer"' \
    --freshness=10m --format="table(timestamp, severity, jsonPayload.message, jsonPayload.can_list, jsonPayload.can_unlink, jsonPayload.would_unlink.list())"
```

You should see, in order:

1. `Received budget notification.`
2. `Budget threshold reached. Starting billing shutdown flow.`
3. `Permission check.` with **`can_unlink` = `True`**. If it is `False`, fix the permissions from step 4 before going further.
4. `Simulation mode enabled. Billing disable skipped.`

In billing-account mode, `Permission check.` also shows `can_list`, and the simulation line lists the projects it `would_unlink` and the ones it `kept_projects`. Check both lists carefully.

![cloud_run_logs](/snapshots/cloud_run_logs.png)

The highly recommended next step is a live drill: create an empty test project, set up a 1 USD budget and the function there with `SIMULATE_DEACTIVATION=false`, and watch it really unlink.

### Step 8: Switch to live mode

> **Never publish a fake over-budget message while live mode is on.** It will really unlink the project. Before switching, check in the logs that every test message has been processed: a failed test is retried, and in live mode the retry would act.

```bash
gcloud functions deploy billing-killer --gen2 --region="$REGION" --source=. \
    --update-env-vars=SIMULATE_DEACTIVATION=false
```

From now on, when a notification arrives with `costAmount >= budgetAmount`, the project is unlinked; in billing-account mode, every project on the account except the excluded ones and the host project.

### Step 9: Set up alerts

A breaker you don't hear about is half a breaker. `monitoring/` contains three alert policies:

| Policy | Fires when |
|---|---|
| `policy-shutdown.json` | Billing was disabled (or would have been, in simulation mode). |
| `policy-errors.json` | The function logs an error, for example missing permissions or billing disabled on the project that hosts the function. |
| `policy-heartbeat.json` | **No budget notification arrived for 6 hours.** Budgets report several times a day even with no usage, so silence means the pipeline is broken: a deleted topic connection, a removed trigger, or a disabled host project. |

```bash
# 1. Email notification channel (or create one in Monitoring > Alerting > Edit notification channels).
gcloud alpha monitoring channels create --display-name="Billing Hardstop" \
    --type=email --channel-labels=email_address=YOU@EXAMPLE.COM
CHANNEL=$(gcloud alpha monitoring channels list \
    --filter='displayName="Billing Hardstop"' --format='value(name)')

# 2. Log-based metric that counts received notifications (used by the heartbeat policy).
gcloud logging metrics create billing_hardstop_notifications \
    --description="Budget notifications received by billing-killer" \
    --log-filter='resource.type="cloud_run_revision" AND resource.labels.service_name="billing-killer" AND jsonPayload.message="Received budget notification."'

# 3. The three policies.
for f in monitoring/policy-*.json; do
  gcloud monitoring policies create --policy-from-file="$f" --notification-channels="$CHANNEL"
done
```

If you renamed the function, replace `billing-killer` in the filters first. If creating the heartbeat policy fails because the metric can't be found, wait a minute for the new metric to propagate and run the loop again. The heartbeat alert starts working after the first notification arrives, which can take several hours after you create a budget.

### Step 10: Checklist

- [ ] The `Permission check.` log line showed `can_unlink` = `True`.
- [ ] `SIMULATE_DEACTIVATION=false` (see `gcloud functions describe billing-killer --gen2 --region="$REGION"`).
- [ ] `EXPECTED_BUDGET_ID` lists exactly the budgets connected to `billing-alerts`.
- [ ] The budget amounts are in the billing account's currency and leave room for hours of reporting lag.
- [ ] The three alert policies exist, and the email channel is verified.
- [ ] The project is not locked to its billing account.
- [ ] You did a live drill on a test project, or you accept the risk of not having done one.

## Recovery after a shutdown

> **Re-arm the budget first, then relink.** The budget is still over its amount. If you relink first, the next notification, usually within an hour, unlinks the project again.

1. **Find the cause** under `Billing` → `Reports`, grouped by project and SKU. Fix it: revoke the key, stop the agent, delete the runaway resource.
2. **Re-arm the budget.** Make its amount higher than the cost it has already counted:
   - Monthly budget: raise the amount, or wait for it to reset on the 1st of next month.
   - Credit guard: new amount = current cost shown on the budget + what you are willing to use from now on. Updating the amount keeps the budget ID, so `EXPECTED_BUDGET_ID` stays valid.

   ```bash
   gcloud billing budgets update BUDGET_ID --billing-account="$BILLING_ACCOUNT_ID" --budget-amount=NEW_AMOUNT
   ```

3. **Switch to simulation mode before relinking:** `--update-env-vars=SIMULATE_DEACTIVATION=true`. Pub/Sub may still be redelivering an old over-budget message, for example one that failed earlier. In simulation mode such a message is handled harmlessly and then dropped; in live mode it would unlink the project again. Switch back to `false` only after the logs show a fresh `Current cost is still below budget.`
4. **Relink:**

   ```bash
   gcloud billing projects link "$PROJECT_ID" --billing-account="$BILLING_ACCOUNT_ID"
   ```

   In billing-account mode, relink the projects you still need. Each unlinked project has its own `Billing disabled successfully.` line. Rely on those rather than on the `unlinked` list of `Billing account shutdown finished.`: after a partial failure, a retry or a timeout, the unlinked projects are spread over several deliveries, and the summary line may be missing.

   ```bash
   gcloud logging read 'resource.labels.service_name="billing-killer" AND jsonPayload.message="Billing disabled successfully."' \
       --freshness=7d --format="table(timestamp, jsonPayload.project_name)"
   ```

5. **Restart services.** Some resources can take up to 24 hours to come back, and some need a manual restart. Resources that Google deleted while billing was off cannot be recovered.

## Configuration reference

| Variable | Default | Meaning |
|---|---|---|
| `PROTECT_SCOPE` | `project` | `project`: unlink one project. `billing_account`: unlink every project on the billing account. Any other value is logged as an error and nothing is unlinked. |
| `TARGET_PROJECT_ID` | project the function runs in | Project mode: project to unlink. Falls back to `GCP_PROJECT`, `GOOGLE_CLOUD_PROJECT`, then the metadata server. |
| `ALLOWED_BILLING_ACCOUNTS` | *(empty)* | Billing account IDs, separated by spaces or commas. Notifications from other accounts are ignored. **Required** in billing-account mode, optional in project mode. |
| `EXCLUDED_PROJECTS` | *(empty)* | Billing-account mode: project IDs to keep linked, separated by spaces or commas. The project that hosts the function is always kept. |
| `SIMULATE_DEACTIVATION` | `true` | `true`: log and check permissions only. `false`: really unlink. |
| `EXPECTED_BUDGET_ID` | *(empty: any budget)* | One or more budget IDs, separated by spaces or commas. Other budgets are ignored. **Recommended.** |
| `EXPECTED_BUDGET_NAME` | *(empty)* | Exact budget display name. Kept for compatibility; prefer `EXPECTED_BUDGET_ID`. |

Manage the variables from the code directory:

```bash
gcloud functions describe billing-killer --gen2 --region="$REGION" \
    --format="yaml(serviceConfig.environmentVariables)"                     # view
gcloud functions deploy billing-killer --gen2 --region="$REGION" --source=. \
    --update-env-vars=SIMULATE_DEACTIVATION=true                              # change one
gcloud functions deploy billing-killer --gen2 --region="$REGION" --source=. \
    --remove-env-vars=EXPECTED_BUDGET_NAME                                    # remove one
```

## FAQ and pitfalls

**Why did the shutdown happen hours after the usage spike?** Cost data lags. In one real case, a batch of LLM calls that ran 12:35–12:48 UTC showed up in the budget at 18:31 UTC. Size the buffer for that.

**The alert email says 100%, but the console says I still have 64% of my credits.** Budget percentages are relative to the **budget amount**, not to your total credits. In setup B, the credit guard's 100% means "only the buffer is left".

**Can I create a budget in another currency?** No. Budgets use the billing account's currency, and creating one in another currency fails with `INVALID_ARGUMENT`. The `Credits` page also shows the account's currency. A "$" sign there can mean HKD or SGD.

**I relinked the project and it was unlinked again within the hour.** The budget was still exceeded. See [Recovery](#recovery-after-a-shutdown).

**I host the function in a different project. Anything to watch?** That project's billing must stay healthy. If its billing is disabled, for example because it sits on a free-trial account that runs out, the function stops working and nothing is protected. The errors and heartbeat alerts catch this.

**Billing-account mode unlinked a project I didn't know about.** Tools such as Firebase and AI Studio can create projects for you, and those projects may be linked to your billing account. Run the simulation first and read `would_unlink`; add anything you must keep to `EXCLUDED_PROJECTS`. The simulation also lists `unmatched_excluded`: excluded IDs that match no linked project, usually typos. Live mode reports the same field, and logs a WARNING when nothing was unlinked because of it.

**Can a notification be processed twice?** Yes: delivery is at least once. The function checks the billing status first, so a duplicate is harmless.

**I got HTTP 429 "spend rate" errors from the Gemini API but I'm nowhere near my budget.** That comes from the Gemini API's own per-tier rate and spend limits, not from this project. See the [Gemini API rate limits](https://ai.google.dev/gemini-api/docs/rate-limits).

## Defense in depth

This breaker is the last line, not the only one. Combine it with:

1. **Native spend caps** (generally available since October 31, 2026). A budget of type *Spend cap enforcement* pauses new usage of **one service in one project** once its monthly cost reaches the cap. Supported services: Gemini API, Gemini Enterprise Agent Platform (formerly Vertex AI), Cloud Run, and Cloud Run functions. Things to know:
   - It counts **gross cost before credits**.
   - It resets every month.
   - It does not cover Compute Engine or Cloud SQL.
   - For AI services it can react within minutes, much faster than this breaker.
   - **Don't put a spend cap on Cloud Run functions in the project that hosts `billing-killer`**, or the cap can pause the breaker itself.

   See [Google's documentation](https://docs.cloud.google.com/billing/docs/how-to/budgets-spend-caps).
2. **Quotas.** Lower the request and token quotas of LLM APIs, and the vCPU and GPU quotas of experiment projects, under `IAM & Admin` → `Quotas`.
3. **API key restrictions.** Limit each key to specific APIs and to specific IPs, referrers or app bundle IDs.
4. **Least privilege.** Never give service accounts Owner or Editor for convenience.
5. **Isolation.** Keep experiments and autonomous agents in their own projects, each with a low budget and its own breaker.
6. **Cost anomaly detection.** Turn on alerts under `Billing` → `Anomalies`.

## Development

There is no hosted CI: all checks run locally.

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt -r requirements-dev.txt
scripts/check.sh
```

`scripts/check.sh` runs ruff, the unit tests and `scripts/check_private_ids.py`, which fails on real billing account IDs or project numbers. The scanner also reads an optional, git-ignored `.private-denylist`: put your own project IDs and email addresses in it, one per line. To run all checks before every commit:

```bash
ln -sf ../../scripts/check.sh .git/hooks/pre-commit
```

See [CHANGELOG.md](CHANGELOG.md) for release notes.

## License

[GPL-3.0](LICENSE.md)
