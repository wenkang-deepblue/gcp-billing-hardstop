#!/usr/bin/env bash
# Deploy GCP Billing Hardstop in simulation mode.
#
# Does steps 1, 3, 4 and 6 of the README: enables the APIs, creates the
# Pub/Sub topic and a dedicated service account, grants the permissions, and
# deploys the function with SIMULATE_DEACTIVATION=true. Safe to run again:
# existing resources are reused, and every run puts the function back into
# simulation mode, replacing all of its environment variables. Budgets
# (step 5) and alerts (step 9) stay manual, and so does the extra Pub/Sub
# grant in step 4 for projects that enabled Pub/Sub before April 8, 2021.
#
# Run from Cloud Shell or any machine with gcloud, in the repository root:
#
#   PROJECT_ID=my-project BILLING_ACCOUNT_ID=XXXXXX-XXXXXX-XXXXXX \
#   EXPECTED_BUDGET_ID=my-budget-id scripts/deploy.sh
#
# Settings (environment variables):
#   PROJECT_ID            required  Project that hosts the function.
#   BILLING_ACCOUNT_ID    required  Billing account to grant the unlink role on.
#   PROTECT_SCOPE         project   "project" or "billing_account".
#   TARGET_PROJECT_ID     PROJECT_ID  Project mode: the project to protect.
#   EXCLUDED_PROJECTS               Billing-account mode: projects to keep linked.
#   EXPECTED_BUDGET_ID              Budget IDs the function acts on (recommended).
#   REGION                us-central1
#   FUNCTION_NAME         billing-killer
#   TOPIC                 billing-alerts
#   SA_NAME               billing-killer
#   DRY_RUN               0         1: print the commands without running them.

set -euo pipefail

PROJECT_ID="${PROJECT_ID:?Set PROJECT_ID to the project that hosts the function.}"
BILLING_ACCOUNT_ID="${BILLING_ACCOUNT_ID:?Set BILLING_ACCOUNT_ID (Billing > Account management).}"
PROTECT_SCOPE="${PROTECT_SCOPE:-project}"
TARGET_PROJECT_ID="${TARGET_PROJECT_ID:-$PROJECT_ID}"
EXCLUDED_PROJECTS="${EXCLUDED_PROJECTS:-}"
EXPECTED_BUDGET_ID="${EXPECTED_BUDGET_ID:-}"
REGION="${REGION:-us-central1}"
FUNCTION_NAME="${FUNCTION_NAME:-billing-killer}"
TOPIC="${TOPIC:-billing-alerts}"
SA_NAME="${SA_NAME:-billing-killer}"
DRY_RUN="${DRY_RUN:-0}"

SA="${SA_NAME}@${PROJECT_ID}.iam.gserviceaccount.com"
PROTECT_SCOPE="$(printf '%s' "$PROTECT_SCOPE" | tr '[:upper:]-' '[:lower:]_')"

cd "$(dirname "$0")/.."

say() { printf '\n==> %s\n' "$*"; }
warn() { printf 'WARNING: %s\n' "$*" >&2; }

# Print a command, then run it unless DRY_RUN=1.
run() {
  printf '+'
  printf ' %q' "$@"
  printf '\n'
  if [ "$DRY_RUN" != "1" ]; then
    "$@"
  fi
}

# True if a describe-style command succeeds. Always false in a dry run.
exists() {
  [ "$DRY_RUN" != "1" ] && "$@" >/dev/null 2>&1
}

# Like run, but retries: a service account that was just created can take a
# minute to become visible to IAM.
run_retry() {
  local attempt
  for attempt in 1 2 3 4 5; do
    if run "$@"; then
      return 0
    fi
    [ "$attempt" -lt 5 ] && { echo "Retrying in 15 seconds..."; sleep 15; }
  done
  return 1
}

case "$PROTECT_SCOPE" in
  project | billing_account) ;;
  *)
    echo "PROTECT_SCOPE must be 'project' or 'billing_account', got '$PROTECT_SCOPE'." >&2
    exit 1
    ;;
esac

if [ -z "$EXPECTED_BUDGET_ID" ]; then
  warn "EXPECTED_BUDGET_ID is empty: the function will act on every budget connected to '$TOPIC'."
fi
if [ "$FUNCTION_NAME" != "billing-killer" ]; then
  warn "monitoring/*.json match service_name=\"billing-killer\". Edit them before creating alerts."
fi

if [ "$DRY_RUN" = "1" ]; then
  PROJECT_NUMBER="PROJECT_NUMBER"
else
  PROJECT_NUMBER="$(gcloud projects describe "$PROJECT_ID" --format='value(projectNumber)')"
fi

say "Step 1: enable the APIs"
run gcloud services enable --project="$PROJECT_ID" \
  billingbudgets.googleapis.com cloudbilling.googleapis.com \
  cloudresourcemanager.googleapis.com pubsub.googleapis.com cloudfunctions.googleapis.com \
  cloudbuild.googleapis.com run.googleapis.com eventarc.googleapis.com \
  logging.googleapis.com monitoring.googleapis.com

say "Step 3: Pub/Sub topic '$TOPIC'"
if exists gcloud pubsub topics describe "$TOPIC" --project="$PROJECT_ID"; then
  echo "Topic exists."
else
  run gcloud pubsub topics create "$TOPIC" --project="$PROJECT_ID"
fi

say "Step 4: service account and permissions"
if exists gcloud iam service-accounts describe "$SA" --project="$PROJECT_ID"; then
  echo "Service account exists."
else
  run gcloud iam service-accounts create "$SA_NAME" --project="$PROJECT_ID" \
    --display-name="Billing Hardstop"
fi
run_retry gcloud billing accounts add-iam-policy-binding "$BILLING_ACCOUNT_ID" \
  --member="serviceAccount:$SA" --role=roles/billing.admin
run gcloud projects add-iam-policy-binding "$PROJECT_ID" \
  --member="serviceAccount:${PROJECT_NUMBER}-compute@developer.gserviceaccount.com" \
  --role=roles/cloudbuild.builds.builder --condition=None
# Read-only access, so the function can read billing status
# (resourcemanager.projects.get): the "already disabled" check in project
# mode and the host-project check in billing-account mode need it.
BROWSER_PROJECTS="$PROJECT_ID"
if [ "$PROTECT_SCOPE" = "project" ] && [ "$TARGET_PROJECT_ID" != "$PROJECT_ID" ]; then
  BROWSER_PROJECTS="$PROJECT_ID $TARGET_PROJECT_ID"
fi
for project in $BROWSER_PROJECTS; do
  run_retry gcloud projects add-iam-policy-binding "$project" \
    --member="serviceAccount:$SA" --role=roles/browser --condition=None
done

if [ "$PROTECT_SCOPE" = "billing_account" ] && [ "$DRY_RUN" != "1" ]; then
  HOST_ACCOUNT="$(gcloud billing projects describe "$PROJECT_ID" --format='value(billingAccountName)' || true)"
  HOST_ACCOUNT="$(printf '%s' "${HOST_ACCOUNT#billingAccounts/}" | tr '[:lower:]' '[:upper:]')"
  if [ "$HOST_ACCOUNT" = "$(printf '%s' "$BILLING_ACCOUNT_ID" | tr '[:lower:]' '[:upper:]')" ]; then
    warn "$PROJECT_ID is billed to the account it protects. It will never be unlinked, and if"
    warn "that account is disabled the function stops too. Prefer a host project on another account."
  fi
fi

say "Step 6: deploy '$FUNCTION_NAME' in simulation mode"
if exists gcloud functions describe "$FUNCTION_NAME" --project="$PROJECT_ID" --region="$REGION" --gen2; then
  warn "'$FUNCTION_NAME' already exists. This deploy puts it back into SIMULATION mode and replaces"
  warn "all of its environment variables. Go live again afterwards (step 8)."
fi
ENV_VARS="PROTECT_SCOPE=$PROTECT_SCOPE|SIMULATE_DEACTIVATION=true|EXPECTED_BUDGET_ID=$EXPECTED_BUDGET_ID"
if [ "$PROTECT_SCOPE" = "billing_account" ]; then
  ENV_VARS="$ENV_VARS|ALLOWED_BILLING_ACCOUNTS=$BILLING_ACCOUNT_ID|EXCLUDED_PROJECTS=$EXCLUDED_PROJECTS"
else
  ENV_VARS="$ENV_VARS|TARGET_PROJECT_ID=$TARGET_PROJECT_ID"
fi
# "^|^" makes "|" the separator, so values may contain commas.
run gcloud functions deploy "$FUNCTION_NAME" \
  --project="$PROJECT_ID" \
  --gen2 \
  --runtime=python313 \
  --region="$REGION" \
  --source=. \
  --entry-point=stop_billing \
  --trigger-topic="$TOPIC" \
  --retry \
  --service-account="$SA" \
  --trigger-service-account="$SA" \
  --max-instances=1 \
  --timeout=300s \
  --set-env-vars="^|^$ENV_VARS"
run gcloud functions add-invoker-policy-binding "$FUNCTION_NAME" \
  --project="$PROJECT_ID" --region="$REGION" --member="serviceAccount:$SA"

say "Done. The function is in simulation mode."
cat <<EOF
Next steps (see the README):
  - Step 5: connect your budget(s) to projects/$PROJECT_ID/topics/$TOPIC.
  - Step 7: publish a test message and check that "Permission check." shows can_unlink=True.
  - Step 8: go live with
      gcloud functions deploy $FUNCTION_NAME --project=$PROJECT_ID --gen2 --region=$REGION --source=. \\
          --update-env-vars=SIMULATE_DEACTIVATION=false
  - Step 9: create the alert policies in monitoring/.
EOF
