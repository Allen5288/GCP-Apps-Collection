#!/usr/bin/env bash
# deploy.sh — deploy ImageResize to GCP (Cloud Functions 2nd gen).
#
# Deploys one function:
#   resize-image — GCS trigger on the bucket, writes 128/256/512 px
#   thumbnails under thumbs/ in the same bucket (see main.py).
#
# Usage (run from this folder):
#   PROJECT_ID=my-gcp-project IMAGE_RESIZE_BUCKET=my-photo-bucket ./deploy.sh
#
#   PROJECT_ID            GCP project id (required).
#   IMAGE_RESIZE_BUCKET   GCS bucket that holds the uploads (required).
#   REGION                Defaults to australia-southeast1 (Sydney).
#   FUNCTION_NAME         Defaults to resize-image.
#   SERVICE_ACCOUNT_NAME  Runtime service account, defaults to
#                         resize-image-runner.
#   MEMORY / TIMEOUT / MAX_INSTANCES
#                         Defaults 512Mi / 60s / 10 — a 10 MiB source
#                         (the resize.py limit) decodes and resizes
#                         three times in well under a minute; the
#                         instance cap bounds the bill if retries
#                         ever multiply executions.
#
# --retry is the point of this script (commit 4). The handler raises
# on a transient download/upload failure (commit 3) so the event is
# retried — but Eventarc only redelivers when the function is
# deployed with --retry. Without it a raised error is still visible
# as a failed execution in logs and metrics, but the event is not
# retried and a good file is silently lost. Poison files are the
# opposite case: the handler quarantines them instead of raising,
# so they never consume a retry.
#
# The script does NOT create the bucket and does NOT enable APIs:
# enable Cloud Functions, Cloud Run, Cloud Storage, Eventarc and
# Cloud Build first, and create the bucket — the first upload
# would trigger nothing without them. It does create the runtime
# service account if it is missing, and grants it only the roles
# the function needs (see "IAM — least privilege" in README.md).
# The deploy identity needs roles/cloudfunctions.developer on the
# project and roles/iam.serviceAccountUser on the runtime service
# account — those are granted to the deployer by an admin, not by
# this script.
#
# Dry run (prints every gcloud command, runs none of them):
#   PROJECT_ID=p IMAGE_RESIZE_BUCKET=b ./deploy.sh --dry-run
#
# Nothing in this script holds a real project id, bucket name or
# secret: everything comes from the environment.
set -euo pipefail

SCRIPT_DIR="${0%/*}"
if [ "$SCRIPT_DIR" = "$0" ]; then
  SCRIPT_DIR="."
fi
cd "$SCRIPT_DIR"

PROJECT_ID="${PROJECT_ID:-}"
BUCKET="${IMAGE_RESIZE_BUCKET:-}"
REGION="${REGION:-australia-southeast1}"
FUNCTION_NAME="${FUNCTION_NAME:-resize-image}"
SERVICE_ACCOUNT_NAME="${SERVICE_ACCOUNT_NAME:-resize-image-runner}"
MEMORY="${MEMORY:-512Mi}"
TIMEOUT="${TIMEOUT:-60s}"
MAX_INSTANCES="${MAX_INSTANCES:-10}"

DRY_RUN=0
if [ "${1:-}" = "--dry-run" ]; then
  DRY_RUN=1
fi

if [ -z "$PROJECT_ID" ]; then
  echo "PROJECT_ID is required: PROJECT_ID=my-gcp-project IMAGE_RESIZE_BUCKET=my-bucket ./deploy.sh" >&2
  exit 1
fi
if [ -z "$BUCKET" ]; then
  echo "IMAGE_RESIZE_BUCKET is required: PROJECT_ID=my-gcp-project IMAGE_RESIZE_BUCKET=my-bucket ./deploy.sh" >&2
  exit 1
fi

SA_EMAIL="$SERVICE_ACCOUNT_NAME@$PROJECT_ID.iam.gserviceaccount.com"
# The Eventarc trigger invokes the function as the project's
# Compute Engine default service account. Its address needs the
# project number, so it is resolved from gcloud — except in
# dry-run mode, where no gcloud command may run at all and a
# placeholder is printed instead.
if [ "$DRY_RUN" = "1" ]; then
  TRIGGER_SA="<project-number>-compute@developer.gserviceaccount.com"
else
  if ! command -v gcloud >/dev/null 2>&1; then
    echo "gcloud is not installed — see https://cloud.google.com/sdk/docs/install" >&2
    exit 1
  fi
  TRIGGER_SA="$(gcloud projects describe "$PROJECT_ID" --format='value(projectNumber)')-compute@developer.gserviceaccount.com"
fi

# run: execute a command, or just print it in dry-run mode.
run() {
  if [ "$DRY_RUN" = "1" ]; then
    printf '+ %s\n' "$*"
  else
    "$@"
  fi
}

if [ "$DRY_RUN" = "0" ]; then
  # Preflight: the bucket must already exist (this script never
  # creates it), and the APIs the function needs must be enabled.
  # A missing API fails the deploy anyway; failing here says which
  # one, and how to fix it, instead of a gcloud error mid-deploy.
  if ! gcloud storage buckets describe "gs://$BUCKET" --project "$PROJECT_ID" >/dev/null 2>&1; then
    echo "Bucket gs://$BUCKET does not exist in $PROJECT_ID (or is not readable) — create it first:" >&2
    echo "  gcloud storage buckets create gs://$BUCKET --project $PROJECT_ID --location $REGION" >&2
    exit 1
  fi
  for api in cloudfunctions.googleapis.com run.googleapis.com storage.googleapis.com eventarc.googleapis.com cloudbuild.googleapis.com; do
    if ! gcloud services list --enabled --project "$PROJECT_ID" --format='value(name)' 2>/dev/null | grep -qx "$api"; then
      echo "API $api is not enabled in $PROJECT_ID — enable it first:" >&2
      echo "  gcloud services enable $api --project $PROJECT_ID" >&2
      exit 1
    fi
  done
fi

# --- IAM: least privilege for the runtime service account ---
# The function only ever reads objects (the source upload) and
# writes objects under two prefixes: thumbs/ (the thumbnails) and
# quarantine/ (the poison-file copy + JSON report, commit 3). So:
#   Storage Object Viewer on the whole bucket (read the source),
#   Storage Object User on the bucket, conditioned to those
#   two prefixes — and nothing else. No delete, no bucket admin,
#   no Owner/Editor anywhere near this function.
# The thumbs/-only grant the commit-4 plan first sketched would
# have been wrong: a poison file's quarantine upload would 403,
# the handler would raise, and Eventarc would retry a file that
# can never succeed — the exact loop commit 3 was built to avoid.
if [ "$DRY_RUN" = "1" ]; then
  echo "# create the runtime service account if missing:"
  run gcloud iam service-accounts create "$SERVICE_ACCOUNT_NAME" \
    --project "$PROJECT_ID" \
    --display-name "ImageResize runtime (thumbnails + quarantine)"
else
  if ! gcloud iam service-accounts describe "$SA_EMAIL" --project "$PROJECT_ID" >/dev/null 2>&1; then
    run gcloud iam service-accounts create "$SERVICE_ACCOUNT_NAME" \
      --project "$PROJECT_ID" \
      --display-name "ImageResize runtime (thumbnails + quarantine)"
  fi
fi

run gcloud storage buckets add-iam-policy-binding "gs://$BUCKET" \
  --member="serviceAccount:$SA_EMAIL" \
  --role="roles/storage.objectViewer"

# IAM condition: create is allowed only under thumbs/ or
# quarantine/. The resource.name form is the documented shape
# for GCS bucket conditions.
CONDITION_EXPR="resource.name.startsWith(\"projects/_/buckets/$BUCKET/objects/thumbs/\") || resource.name.startsWith(\"projects/_/buckets/$BUCKET/objects/quarantine/\")"
run gcloud storage buckets add-iam-policy-binding "gs://$BUCKET" \
  --member="serviceAccount:$SA_EMAIL" \
  --role="roles/storage.objectUser" \
  --condition="title=image-resize-writes,description=Thumbnails and quarantine reports only,expression=$CONDITION_EXPR"

# --- Deploy: --retry makes commit 3's raised transient failures
# redeliver instead of dropping a good file. ---
run gcloud functions deploy "$FUNCTION_NAME" \
  --gen2 \
  --project "$PROJECT_ID" \
  --region "$REGION" \
  --runtime python312 \
  --trigger-bucket "$BUCKET" \
  --entry-point resize_image \
  --service-account "$SA_EMAIL" \
  --retry \
  --memory "$MEMORY" \
  --timeout "$TIMEOUT" \
  --max-instances "$MAX_INSTANCES" \
  --source .

if [ "$DRY_RUN" = "1" ]; then
  echo "# dry run: no gcloud command was executed."
  exit 0
fi

# Let the Eventarc trigger invoke the function (after the deploy:
# the function must exist before it can take a policy binding). gcloud normally
# grants this when the trigger is created; the binding is
# idempotent, so stating it here makes the deploy deterministic
# instead of depending on that side effect.
run gcloud functions add-invoker-policy-binding "$FUNCTION_NAME" \
  --gen2 \
  --project "$PROJECT_ID" \
  --region "$REGION" \
  --member="serviceAccount:$TRIGGER_SA" \
  --role="roles/run.invoker"

# Verify the deploy landed: the function must exist and be ACTIVE.
# This proves the deploy, not the retry — retry behaviour is only
# proven by a real transient failure on a real upload.
run gcloud functions describe "$FUNCTION_NAME" \
  --gen2 \
  --project "$PROJECT_ID" \
  --region "$REGION" \
  --format='value(state)'

echo "Deployed $FUNCTION_NAME to $PROJECT_ID ($REGION), trigger bucket gs://$BUCKET, retry enabled."
echo "Next: upload a test image to gs://$BUCKET/uploads/ and check thumbs/128, thumbs/256, thumbs/512."
