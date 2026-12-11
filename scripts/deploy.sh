#!/usr/bin/env bash
# Deploy GCP Billing Hardstop in simulation mode.
#
# Does steps 1, 3, 4 and 6 of the README: enables the APIs, creates the
# Pub/Sub topic and a dedicated service account, grants the permissions, and
# deploys the function with SIMULATE_DEACTIVATION=true. Safe to run again:
# existing resources are reused. An existing function is only redeployed with
# FORCE=1, because that replaces all of its environment variables and puts it
# back into simulation mode. Budgets (step 5) and alerts (step 9) stay
# manual, and so does the extra Pub/Sub grant in step 4 for projects that
# enabled Pub/Sub on or before April 8, 2021.
#
# Run from Cloud Shell or any machine with gcloud. Any directory works: the
# script changes to the repository root itself.
#
#   PROJECT_ID=my-project BILLING_ACCOUNT_ID=XXXXXX-XXXXXX-XXXXXX \
#   EXPECTED_BUDGET_ID=my-budget-id scripts/deploy.sh
#
# Settings (environment variables):
#   PROJECT_ID            required  Project that hosts the function.
#   BILLING_ACCOUNT_ID    required  Billing account to protect. The service account gets
#                                   roles/billing.admin on it; in billing-account mode it
#                                   also becomes ALLOWED_BILLING_ACCOUNTS.
#   PROTECT_SCOPE         project   "project" or "billing_account".
#   TARGET_PROJECT_ID     PROJECT_ID  Project mode: the project to protect.
#   EXCLUDED_PROJECTS               Billing-account mode: projects to keep linked.
#   EXPECTED_BUDGET_ID              Budget IDs the function acts on (recommended).
#   REGION                us-central1
#   FUNCTION_NAME         billing-killer
#   TOPIC                 billing-alerts
#   SA_NAME               billing-killer
#   FORCE                 0         1: redeploy an existing function. Its environment
#                                   variables are replaced and simulation is turned on.
#   DRY_RUN               0         1: print the commands without running them. Assumes
#                                   nothing exists yet, and skips the existing-function
#                                   and host-account checks.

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
FORCE="${FORCE:-0}"
DRY_RUN="${DRY_RUN:-0}"

SA="${SA_NAME}@${PROJECT_ID}.iam.gserviceaccount.com"
PROTECT_SCOPE="$(printf '%s' "$PROTECT_SCOPE" | tr '[:upper:]-' '[:lower:]_')"
# Accept "billingAccounts/ID" and any case, like the function does.
BILLING_ACCOUNT_ID="$(printf '%s' "${BILLING_ACCOUNT_ID#billingAccounts/}" | tr '[:lower:]' '[:upper:]')"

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

# Run a describe-style command. Returns 0 if the resource exists and 1 if it
# doesn't (or its API is not enabled yet). Any other error, such as missing
# permissions or a network failure, stops the script instead of being
# mistaken for "not found". Always 1 in a dry run.
exists() {
  local output
  [ "$DRY_RUN" = "1" ] && return 1
  if output="$("$@" 2>&1)"; then
    return 0
  fi
  if printf '%s' "$output" | grep -Eqi 'NOT_FOUND|not found|does not exist|SERVICE_DISABLED|has not been used'; then
    return 1
  fi
  printf '%s\n' "$output" >&2
  echo "Could not tell whether the resource exists (command: $*). Stopping." >&2
  exit 1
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

# Redeploying replaces every environment variable (EXCLUDED_PROJECTS,
# EXPECTED_BUDGET_NAME, ...) and turns simulation back on. Never do that to
# an existing function by accident.
if exists gcloud functions describe "$FUNCTION_NAME" --project="$PROJECT_ID" --region="$REGION" --gen2; then
  if [ "$FORCE" != "1" ]; then
    echo "'$FUNCTION_NAME' already exists with these environment variables:" >&2
    gcloud functions describe "$FUNCTION_NAME" --project="$PROJECT_ID" --region="$REGION" --gen2 \
      --format='yaml(serviceConfig.environmentVariables)' >&2 || true
    echo "Redeploying replaces all of them and turns simulation back on. Pass every setting you" >&2
    echo "want to keep, then run again with FORCE=1. To change one variable, use" >&2
    echo "'gcloud functions deploy ... --update-env-vars' instead (README: Configuration)." >&2
    exit 1
  fi
  warn "'$FUNCTION_NAME' exists. FORCE=1: replacing its environment variables, simulation on."
fi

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
# roles/browser (read-only) lets the function read a project's billing status
# (resourcemanager.projects.get). Project mode needs it on the target project
# for the "already disabled" check; billing-account mode needs it on the host
# project for the host-project check. The host project always gets it.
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
  # Normalize like BILLING_ACCOUNT_ID above, so the two compare equal.
  HOST_ACCOUNT="$(printf '%s' "${HOST_ACCOUNT#billingAccounts/}" | tr '[:lower:]' '[:upper:]')"
  if [ "$HOST_ACCOUNT" = "$BILLING_ACCOUNT_ID" ]; then
    warn "$PROJECT_ID is billed to the account it protects. It will never be unlinked, and if"
    warn "that account is disabled the function stops too. Prefer a host project on another account."
  fi
fi

say "Step 6: deploy '$FUNCTION_NAME' in simulation mode"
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
