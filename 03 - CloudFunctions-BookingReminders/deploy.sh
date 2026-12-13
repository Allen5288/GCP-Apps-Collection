#!/usr/bin/env bash
# deploy.sh — deploy BookingReminders to GCP (Cloud Functions 2nd gen).
#
# Deploys two functions from this one source directory, plus the
# clock that drives them:
#   send-booking-reminders   HTTP trigger; scans Firestore bookings
#                            and publishes due reminders (main.py:
#                            send_booking_reminders).
#   deliver-booking-reminder Pub/Sub trigger on the reminders
#                            topic; sends and flips the reminder
#                            document pending -> sent/failed
#                            (main.py: deliver_booking_reminder).
#   booking-reminders-scan   Cloud Scheduler job calling the HTTP
#                            function every 15 minutes with an OIDC
#                            token for the runtime service account.
#
# Usage (run from this folder):
#   PROJECT_ID=my-gcp-project ./deploy.sh
#
#   PROJECT_ID            GCP project id (required).
#   REGION                Defaults to australia-southeast1 (Sydney).
#   REMINDERS_TOPIC       Defaults to booking-reminders.
#   SCHEDULE              Defaults to "*/15 * * * *".
#   TIME_ZONE             Defaults to Australia/Sydney.
#   SERVICE_ACCOUNT_NAME  Runtime service account, defaults to
#                         booking-reminders-runner.
#   MEMORY / TIMEOUT / MAX_INSTANCES
#                         Defaults 256Mi / 60s / 5 — the scan is a
#                         small Firestore query plus publishes; the
#                         instance cap bounds the bill if Scheduler
#                         retries ever multiply executions.
#
# The HTTP function is NOT public: --no-allow-unauthenticated, and
# the only invoker granted is the runtime service account, which is
# also the identity Scheduler presents via OIDC. Anyone who finds
# the URL gets a 403, not a free reminder scan. The sender function
# gets --retry: sender.py raises on transient failures precisely so
# Pub/Sub redelivers, and without --retry that raise only logs.
# Poison messages are acked in code, so they never consume a retry.
#
# The script does NOT enable APIs and does NOT create the Firestore
# database: enable Cloud Functions, Cloud Run, Cloud Scheduler,
# Pub/Sub, Eventarc and Cloud Build first, and create Firestore in
# Native mode in the same region. It does create the Pub/Sub topic
# and the runtime service account if they are missing, and grants
# only the roles the two functions need (see "IAM — least
# privilege" in README.md). The deploy identity needs
# roles/cloudfunctions.developer, roles/cloudscheduler.admin,
# roles/pubsub.admin (topic create) and
# roles/iam.serviceAccountUser on the runtime account — granted by
# an admin, not by this script.
#
# Dry run (prints every gcloud command, runs none of them):
#   PROJECT_ID=p ./deploy.sh --dry-run
#
# Nothing here holds a real project id or secret: everything comes
# from the environment. REMINDER_SENDER stays unset, so the sender
# keeps the logging default until a real provider is wired.
set -euo pipefail

SCRIPT_DIR="${0%/*}"
if [ "$SCRIPT_DIR" = "$0" ]; then
  SCRIPT_DIR="."
fi
cd "$SCRIPT_DIR"

PROJECT_ID="${PROJECT_ID:-}"
REGION="${REGION:-australia-southeast1}"
REMINDERS_TOPIC="${REMINDERS_TOPIC:-booking-reminders}"
SCHEDULE="${SCHEDULE:-*/15 * * * *}"
TIME_ZONE="${TIME_ZONE:-Australia/Sydney}"
SERVICE_ACCOUNT_NAME="${SERVICE_ACCOUNT_NAME:-booking-reminders-runner}"
SCAN_FUNCTION="${SCAN_FUNCTION:-send-booking-reminders}"
SENDER_FUNCTION="${SENDER_FUNCTION:-deliver-booking-reminder}"
SCHEDULER_JOB="${SCHEDULER_JOB:-booking-reminders-scan}"
MEMORY="${MEMORY:-256Mi}"
TIMEOUT="${TIMEOUT:-60s}"
MAX_INSTANCES="${MAX_INSTANCES:-5}"

DRY_RUN=0
if [ "${1:-}" = "--dry-run" ]; then
  DRY_RUN=1
fi

if [ -z "$PROJECT_ID" ]; then
  echo "PROJECT_ID is required: PROJECT_ID=my-gcp-project ./deploy.sh" >&2
  exit 1
fi

SA_EMAIL="$SERVICE_ACCOUNT_NAME@$PROJECT_ID.iam.gserviceaccount.com"

run() {
  if [ "$DRY_RUN" = "1" ]; then
    printf '+ %s\n' "$*"
  else
    "$@"
  fi
}

if [ "$DRY_RUN" = "0" ]; then
  if ! command -v gcloud >/dev/null 2>&1; then
    echo "gcloud is not installed — see https://cloud.google.com/sdk/docs/install" >&2
    exit 1
  fi
  # Preflight: fail here, naming the missing API, instead of
  # mid-deploy with a gcloud error that names a different one.
  for api in cloudfunctions.googleapis.com run.googleapis.com cloudscheduler.googleapis.com pubsub.googleapis.com eventarc.googleapis.com cloudbuild.googleapis.com firestore.googleapis.com; do
    if ! gcloud services list --enabled --project "$PROJECT_ID" --format='value(name)' 2>/dev/null | grep -qx "$api"; then
      echo "API $api is not enabled in $PROJECT_ID — enable it first:" >&2
      echo "  gcloud services enable $api --project $PROJECT_ID" >&2
      exit 1
    fi
  done
fi

# --- Topic + runtime service account (create if missing) ---
if [ "$DRY_RUN" = "1" ]; then
  echo "# create the topic and runtime service account if missing:"
  run gcloud pubsub topics create "$REMINDERS_TOPIC" --project "$PROJECT_ID"
  run gcloud iam service-accounts create "$SERVICE_ACCOUNT_NAME" \
    --project "$PROJECT_ID" \
    --display-name "BookingReminders runtime (scan + sender)"
else
  if ! gcloud pubsub topics describe "$REMINDERS_TOPIC" --project "$PROJECT_ID" >/dev/null 2>&1; then
    run gcloud pubsub topics create "$REMINDERS_TOPIC" --project "$PROJECT_ID"
  fi
  if ! gcloud iam service-accounts describe "$SA_EMAIL" --project "$PROJECT_ID" >/dev/null 2>&1; then
    run gcloud iam service-accounts create "$SERVICE_ACCOUNT_NAME" \
      --project "$PROJECT_ID" \
      --display-name "BookingReminders runtime (scan + sender)"
  fi
fi

# --- IAM: least privilege for the runtime service account ---
# Firestore: the scan reads bookings and writes reminder records;
# the sender reads and updates reminder records. roles/datastore.user
# is the narrowest predefined role covering document read/write —
# Firestore has no per-collection IAM, so collection-level scoping
# would need security rules, which do not apply to server clients.
# Pub/Sub: publish on the one topic only, granted on the topic, not
# the project. No subscriber role: the trigger subscription is
# managed by Eventarc, not pulled by this account.
run gcloud projects add-iam-policy-binding "$PROJECT_ID" \
  --member="serviceAccount:$SA_EMAIL" \
  --role="roles/datastore.user"
run gcloud pubsub topics add-iam-policy-binding "$REMINDERS_TOPIC" \
  --project "$PROJECT_ID" \
  --member="serviceAccount:$SA_EMAIL" \
  --role="roles/pubsub.publisher"

ENV_VARS="GCP_PROJECT=$PROJECT_ID,REMINDERS_TOPIC=$REMINDERS_TOPIC"

# --- Deploy the scan (HTTP, authenticated) ---
run gcloud functions deploy "$SCAN_FUNCTION" \
  --gen2 \
  --project "$PROJECT_ID" \
  --region "$REGION" \
  --runtime python312 \
  --trigger-http \
  --no-allow-unauthenticated \
  --entry-point send_booking_reminders \
  --service-account "$SA_EMAIL" \
  --set-env-vars "$ENV_VARS" \
  --memory "$MEMORY" \
  --timeout "$TIMEOUT" \
  --max-instances "$MAX_INSTANCES" \
  --source .

# Only the runtime account may invoke the scan — that is the
# identity the Scheduler job presents. Idempotent binding.
run gcloud functions add-invoker-policy-binding "$SCAN_FUNCTION" \
  --gen2 \
  --project "$PROJECT_ID" \
  --region "$REGION" \
  --member="serviceAccount:$SA_EMAIL" \
  --role="roles/run.invoker"

# --- Deploy the sender (Pub/Sub, with retry) ---
run gcloud functions deploy "$SENDER_FUNCTION" \
  --gen2 \
  --project "$PROJECT_ID" \
  --region "$REGION" \
  --runtime python312 \
  --trigger-topic "$REMINDERS_TOPIC" \
  --entry-point deliver_booking_reminder \
  --service-account "$SA_EMAIL" \
  --retry \
  --set-env-vars "$ENV_VARS" \
  --memory "$MEMORY" \
  --timeout "$TIMEOUT" \
  --max-instances "$MAX_INSTANCES" \
  --source .

# --- Scheduler: every 15 minutes, OIDC as the runtime account ---
# The function URL is only known after deploy; in dry-run a
# placeholder is printed so no gcloud command runs at all.
if [ "$DRY_RUN" = "1" ]; then
  SCAN_URL="https://$REGION-$PROJECT_ID.cloudfunctions.net/$SCAN_FUNCTION"
else
  SCAN_URL="$(gcloud functions describe "$SCAN_FUNCTION" --gen2 --project "$PROJECT_ID" --region "$REGION" --format='value(serviceConfig.uri)')"
fi

if [ "$DRY_RUN" = "1" ]; then
  echo "# create the Scheduler job if missing (update it if it exists):"
  run gcloud scheduler jobs create http "$SCHEDULER_JOB" \
    --project "$PROJECT_ID" \
    --location "$REGION" \
    --schedule "$SCHEDULE" \
    --time-zone "$TIME_ZONE" \
    --uri "$SCAN_URL" \
    --http-method POST \
    --oidc-service-account-email "$SA_EMAIL" \
    --oidc-token-audience "$SCAN_URL"
elif gcloud scheduler jobs describe "$SCHEDULER_JOB" --project "$PROJECT_ID" --location "$REGION" >/dev/null 2>&1; then
  run gcloud scheduler jobs update http "$SCHEDULER_JOB" \
    --project "$PROJECT_ID" \
    --location "$REGION" \
    --schedule "$SCHEDULE" \
    --time-zone "$TIME_ZONE" \
    --uri "$SCAN_URL" \
    --http-method POST \
    --oidc-service-account-email "$SA_EMAIL" \
    --oidc-token-audience "$SCAN_URL"
else
  run gcloud scheduler jobs create http "$SCHEDULER_JOB" \
    --project "$PROJECT_ID" \
    --location "$REGION" \
    --schedule "$SCHEDULE" \
    --time-zone "$TIME_ZONE" \
    --uri "$SCAN_URL" \
    --http-method POST \
    --oidc-service-account-email "$SA_EMAIL" \
    --oidc-token-audience "$SCAN_URL"
fi

if [ "$DRY_RUN" = "1" ]; then
  echo "# dry run: no gcloud command was executed."
  exit 0
fi

run gcloud functions describe "$SCAN_FUNCTION" --gen2 --project "$PROJECT_ID" --region "$REGION" --format='value(state)'
run gcloud functions describe "$SENDER_FUNCTION" --gen2 --project "$PROJECT_ID" --region "$REGION" --format='value(state)'
echo "Deployed $SCAN_FUNCTION + $SENDER_FUNCTION to $PROJECT_ID ($REGION); Scheduler job $SCHEDULER_JOB runs '$SCHEDULE' ($TIME_ZONE)."
echo "Sender is on the logging default — set REMINDER_SENDER=provider only once a real provider is wired."
