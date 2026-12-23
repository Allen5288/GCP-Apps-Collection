#!/usr/bin/env bash
# deploy.sh — deploy ClassBookingApi to GCP (Cloud Run, scale to zero).
#
# Builds the Dockerfile in this folder (via Cloud Build, because
# --source with a Dockerfile present builds that Dockerfile) and
# deploys it as a Cloud Run service in Sydney:
#   class-booking-api
#                  container listening on $PORT (8080),
#                  --min-instances=0 so an idle studio timetable
#                  costs nothing between requests, Firestore
#                  collections `classbooking_classes`,
#                  `classbooking_bookings` and
#                  `classbooking_waitlist` for storage (prefixed:
#                  the bare `waitlist` name already belongs to
#                  another case in this collection).
#
# Usage (run from this folder):
#   PROJECT_ID=my-gcp-project bash deploy.sh
#
#   PROJECT_ID            GCP project id (required).
#   REGION                Defaults to australia-southeast1 (Sydney).
#   SERVICE_NAME          Defaults to class-booking-api.
#   SERVICE_ACCOUNT_NAME  Runtime service account, defaults to
#                         class-booking-api-runner.
#   CLASSBOOKING_COLLECTION_PREFIX
#                         Firestore collection prefix, defaults
#                         to classbooking_.
#   MEMORY / CPU          Defaults 256Mi / 1 — a stdlib HTTP server
#                         plus one Firestore stream per request.
#   MAX_INSTANCES         Defaults to 5; bounds the bill if traffic
#                         (or a retry loop) ever multiplies.
#   CONCURRENCY           Defaults to 10 requests per instance.
#   TIMEOUT               Defaults to 30s per request.
#   ALLOW_UNAUTHENTICATED 0 (default) or 1. See below.
#
# The service is NOT public by default: --no-allow-unauthenticated.
# The API itself has no authentication yet (anyone who can reach it
# could book, cancel or join a waitlist on a member's behalf, and
# the booking/waitlist listings carry names and emails), so the
# safe default is that
# only identities granted roles/run.invoker can call it at all.
# ALLOW_UNAUTHENTICATED=1 flips that for a demo; do not use it for
# a real studio until app-level auth lands.
#
# IAM — least privilege: the runtime service account gets exactly
# one role, roles/datastore.user (Firestore document read/write;
# Firestore has no per-collection IAM, so collection-level scoping
# would need security rules, which do not apply to server
# clients). No owner/editor, no Pub/Sub, no storage. The script
# creates the service account if it is missing and grants that one
# role; it does NOT enable APIs and does NOT create the Firestore
# database — enable Cloud Run, Cloud Build, Artifact Registry and
# Firestore first, and create Firestore in Native mode in the same
# region. The deploy identity needs roles/run.admin,
# roles/cloudbuild.builds.editor, roles/iam.serviceAccountUser on
# the runtime account and permission to grant roles/datastore.user
# — granted by an admin, not by this script.
#
# CLASSBOOKING_USE_LOCAL is deliberately never set here: a deployed
# service must use Firestore. config.py rejects any value it does
# not recognise at container startup.
#
# Dry run (prints every gcloud command, runs none of them):
#   PROJECT_ID=p bash deploy.sh --dry-run
#
# Nothing here holds a real project id or secret: everything comes
# from the environment.
set -euo pipefail

SCRIPT_DIR="${0%/*}"
if [ "$SCRIPT_DIR" = "$0" ]; then
  SCRIPT_DIR="."
fi
cd "$SCRIPT_DIR"

PROJECT_ID="${PROJECT_ID:-}"
REGION="${REGION:-australia-southeast1}"
SERVICE_NAME="${SERVICE_NAME:-class-booking-api}"
SERVICE_ACCOUNT_NAME="${SERVICE_ACCOUNT_NAME:-class-booking-api-runner}"
CLASSBOOKING_COLLECTION_PREFIX="${CLASSBOOKING_COLLECTION_PREFIX:-classbooking_}"
MEMORY="${MEMORY:-256Mi}"
CPU="${CPU:-1}"
MAX_INSTANCES="${MAX_INSTANCES:-5}"
CONCURRENCY="${CONCURRENCY:-10}"
TIMEOUT="${TIMEOUT:-30s}"
ALLOW_UNAUTHENTICATED="${ALLOW_UNAUTHENTICATED:-0}"

DRY_RUN=0
if [ "${1:-}" = "--dry-run" ]; then
  DRY_RUN=1
elif [ -n "${1:-}" ]; then
  echo "unknown argument: $1 (only --dry-run is supported)" >&2
  exit 1
fi

# --- Validate config before printing or running anything --------
# Same fail-fast rule as config.py: a typo stops here, naming the
# variable, instead of deploying something unintended.
if [ -z "$PROJECT_ID" ]; then
  echo "PROJECT_ID is required: PROJECT_ID=my-gcp-project bash deploy.sh" >&2
  exit 1
fi
case "$PROJECT_ID" in
  *[!a-z0-9-]* | -* | *-)
    echo "PROJECT_ID must be a project id (lowercase letters, digits, hyphens), got: $PROJECT_ID" >&2
    exit 1
    ;;
esac
case "$REGION" in
  *[!a-z0-9-]* | "" | -* | *-)
    echo "REGION must look like australia-southeast1, got: $REGION" >&2
    exit 1
    ;;
esac
case "$SERVICE_NAME" in
  *[!a-z0-9-]* | "" | -* | *-)
    echo "SERVICE_NAME must be lowercase letters, digits and hyphens, got: $SERVICE_NAME" >&2
    exit 1
    ;;
esac
case "$CLASSBOOKING_COLLECTION_PREFIX" in
  *[!A-Za-z0-9_-]* | "" | __*)
    echo "CLASSBOOKING_COLLECTION_PREFIX must be letters, digits, '-' or '_' and not start with '__', got: $CLASSBOOKING_COLLECTION_PREFIX" >&2
    exit 1
    ;;
esac
for pair in "MAX_INSTANCES=$MAX_INSTANCES" "CONCURRENCY=$CONCURRENCY" "CPU=$CPU"; do
  name="${pair%%=*}"
  value="${pair#*=}"
  case "$value" in
    "" | *[!0-9]* | 0)
      echo "$name must be a positive integer, got: $value" >&2
      exit 1
      ;;
  esac
done
case "$ALLOW_UNAUTHENTICATED" in
  0 | 1) ;;
  *)
    echo "ALLOW_UNAUTHENTICATED must be 0 or 1, got: $ALLOW_UNAUTHENTICATED" >&2
    exit 1
    ;;
esac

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
  for api in run.googleapis.com cloudbuild.googleapis.com artifactregistry.googleapis.com firestore.googleapis.com; do
    if ! gcloud services list --enabled --project "$PROJECT_ID" --format='value(name)' 2>/dev/null | grep -qx "$api"; then
      echo "API $api is not enabled in $PROJECT_ID — enable it first:" >&2
      echo "  gcloud services enable $api --project $PROJECT_ID" >&2
      exit 1
    fi
  done
fi

# --- Runtime service account (create if missing) ----------------
if [ "$DRY_RUN" = "1" ]; then
  echo "# create the runtime service account if missing:"
  run gcloud iam service-accounts create "$SERVICE_ACCOUNT_NAME" \
    --project "$PROJECT_ID" \
    --display-name "ClassBookingApi runtime (Cloud Run)"
else
  if ! gcloud iam service-accounts describe "$SA_EMAIL" --project "$PROJECT_ID" >/dev/null 2>&1; then
    run gcloud iam service-accounts create "$SERVICE_ACCOUNT_NAME" \
      --project "$PROJECT_ID" \
      --display-name "ClassBookingApi runtime (Cloud Run)"
  fi
fi

# --- IAM: least privilege for the runtime service account -------
# Firestore only. roles/datastore.user is the narrowest predefined
# role covering document read/write; the service needs nothing
# else — no Pub/Sub, no storage, no secrets.
run gcloud projects add-iam-policy-binding "$PROJECT_ID" \
  --member="serviceAccount:$SA_EMAIL" \
  --role="roles/datastore.user"

if [ "$ALLOW_UNAUTHENTICATED" = "1" ]; then
  AUTH_FLAG="--allow-unauthenticated"
  echo "# WARNING: ALLOW_UNAUTHENTICATED=1 — anyone can call this API," >&2
  echo "# and it has no app-level auth. Demo only, not for a real studio." >&2
else
  AUTH_FLAG="--no-allow-unauthenticated"
fi

ENV_VARS="GCP_PROJECT=$PROJECT_ID,CLASSBOOKING_COLLECTION_PREFIX=$CLASSBOOKING_COLLECTION_PREFIX"

# --- Deploy: scale to zero, capped, Sydney ----------------------
# --min-instances=0 is the point of Cloud Run for this workload:
# a studio timetable is idle most of the day. --max-instances and
# the small memory/CPU bound the worst-case bill. --source builds
# the Dockerfile in this folder with Cloud Build.
run gcloud run deploy "$SERVICE_NAME" \
  --source . \
  --project "$PROJECT_ID" \
  --region "$REGION" \
  --service-account "$SA_EMAIL" \
  --port 8080 \
  --min-instances 0 \
  --max-instances "$MAX_INSTANCES" \
  --concurrency "$CONCURRENCY" \
  --memory "$MEMORY" \
  --cpu "$CPU" \
  --timeout "$TIMEOUT" \
  --set-env-vars "$ENV_VARS" \
  "$AUTH_FLAG"

if [ "$DRY_RUN" = "1" ]; then
  echo "# dry run: no gcloud command was executed."
  exit 0
fi

run gcloud run services describe "$SERVICE_NAME" \
  --project "$PROJECT_ID" --region "$REGION" --format='value(status.url)'
echo "Deployed $SERVICE_NAME to $PROJECT_ID ($REGION), min-instances 0 (scale to zero), max $MAX_INSTANCES."
if [ "$ALLOW_UNAUTHENTICATED" = "1" ]; then
  echo "Service is public and the API has no app-level auth — demo only."
else
  echo "Service is private: grant roles/run.invoker to callers who need it."
fi
