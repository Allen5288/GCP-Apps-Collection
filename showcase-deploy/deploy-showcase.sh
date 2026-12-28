#!/usr/bin/env bash
# deploy-showcase.sh — Deploy GCP-Apps-Collection showcase backends with strict cost control.
#
# Usage:
#   GCP_PROJECT_ID=your-gemini-project ./showcase-deploy/deploy-showcase.sh
#
# Cost profile (us-central1 GCP Always-Free Tier):
#   - Cloud Functions 2nd gen / Cloud Run: min-instances=0 (scales to zero when idle),
#     max-instances=1, memory=256Mi, 2M free invocations/month -> ~$0.00/mo
#   - Pub/Sub: 10 GB free/month -> ~$0.00/mo
#   - Firestore Native: 1 GiB storage + 50k reads/day free -> ~$0.00/mo
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"

PROJECT_ID="${GCP_PROJECT_ID:-${PROJECT_ID:-}}"
REGION="${GCP_REGION:-us-central1}"
TOPIC="${USER_REGISTERED_TOPIC:-user-registered}"
ALLOWED_ORIGINS="${ALLOWED_ORIGINS:-https://allen5288.github.io}"
SHOWCASE_SA_NAME="${SHOWCASE_SA_NAME:-sa-register-showcase}"
RUNTIME_SA="${CLOUD_RUN_SA:-$SHOWCASE_SA_NAME@$PROJECT_ID.iam.gserviceaccount.com}"
SKIP_BOOTSTRAP="${SKIP_BOOTSTRAP:-0}"

if [ -z "$PROJECT_ID" ]; then
  echo "Error: GCP_PROJECT_ID is required. Example: GCP_PROJECT_ID=my-gemini-project $0" >&2
  exit 1
fi

if ! command -v gcloud >/dev/null 2>&1; then
  echo "Error: gcloud CLI not found. Install from https://cloud.google.com/sdk/docs/install" >&2
  exit 1
fi

SA_FLAG=()
if [ "$SKIP_BOOTSTRAP" != "1" ]; then
  echo "==> Enabling minimal required GCP APIs on project $PROJECT_ID..."
  gcloud services enable \
    cloudfunctions.googleapis.com \
    run.googleapis.com \
    pubsub.googleapis.com \
    firestore.googleapis.com \
    cloudbuild.googleapis.com \
    eventarc.googleapis.com \
    iam.googleapis.com \
    --project "$PROJECT_ID"

  echo "==> Ensuring Pub/Sub topic $TOPIC exists..."
  if ! gcloud pubsub topics describe "$TOPIC" --project "$PROJECT_ID" >/dev/null 2>&1; then
    gcloud pubsub topics create "$TOPIC" --project "$PROJECT_ID"
  fi

  echo "==> Ensuring Firestore Native database (default) exists..."
  if ! gcloud firestore databases describe --project "$PROJECT_ID" >/dev/null 2>&1; then
    gcloud firestore databases create --location="$REGION" --type=firestore-native --project "$PROJECT_ID"
  fi

  echo "==> Ensuring least-privilege service account $RUNTIME_SA..."
  if [ -z "${CLOUD_RUN_SA:-}" ]; then
    if ! gcloud iam service-accounts describe "$RUNTIME_SA" --project "$PROJECT_ID" >/dev/null 2>&1; then
      gcloud iam service-accounts create "$SHOWCASE_SA_NAME" \
        --display-name="GCP Register Showcase Least-Privilege SA" \
        --project "$PROJECT_ID" || true
    fi
    if gcloud iam service-accounts describe "$RUNTIME_SA" --project "$PROJECT_ID" >/dev/null 2>&1; then
      gcloud projects add-iam-policy-binding "$PROJECT_ID" \
        --member="serviceAccount:$RUNTIME_SA" \
        --role="roles/datastore.user" --quiet >/dev/null || true
      gcloud projects add-iam-policy-binding "$PROJECT_ID" \
        --member="serviceAccount:$RUNTIME_SA" \
        --role="roles/logging.logWriter" --quiet >/dev/null || true
      gcloud pubsub topics add-iam-policy-binding "$TOPIC" \
        --project "$PROJECT_ID" \
        --member="serviceAccount:$RUNTIME_SA" \
        --role="roles/pubsub.publisher" --quiet >/dev/null || true
      SA_FLAG=(--run-service-account "$RUNTIME_SA")
    fi
  else
    SA_FLAG=(--run-service-account "$RUNTIME_SA")
  fi
else
  SA_FLAG=(--run-service-account "$RUNTIME_SA")
fi

echo "==> Deploying 00 - CloudFunctions-AsyncUserRegisterApi (scale-to-zero, max 1 instance, 15s timeout)..."
FN_DIR="$REPO_ROOT/00 - CloudFunctions-AsyncUserRegisterApi"

gcloud functions deploy register-user \
  --gen2 \
  --quiet \
  --project "$PROJECT_ID" \
  --region "$REGION" \
  --runtime python312 \
  --trigger-http \
  --allow-unauthenticated \
  --entry-point register_user \
  --memory 256Mi \
  --cpu 1 \
  --timeout 15s \
  --concurrency 20 \
  --min-instances 0 \
  --max-instances 1 \
  ${SA_FLAG[@]+"${SA_FLAG[@]}"} \
  --set-env-vars "^@^GCP_PROJECT=$PROJECT_ID@USER_REGISTERED_TOPIC=$TOPIC@ALLOWED_ORIGINS=$ALLOWED_ORIGINS@RATE_LIMIT_PER_IP_MAX=10@RATE_LIMIT_GLOBAL_MAX=60@DAILY_WRITE_LIMIT=200@DAILY_READ_LIMIT=1000@MAX_BODY_BYTES=4096" \
  --source "$FN_DIR"

gcloud functions deploy send-welcome \
  --gen2 \
  --quiet \
  --project "$PROJECT_ID" \
  --region "$REGION" \
  --runtime python312 \
  --trigger-topic "$TOPIC" \
  --entry-point send_welcome \
  --memory 256Mi \
  --cpu 1 \
  --timeout 15s \
  --concurrency 10 \
  --min-instances 0 \
  --max-instances 1 \
  ${SA_FLAG[@]+"${SA_FLAG[@]}"} \
  --set-env-vars "GCP_PROJECT=$PROJECT_ID,USER_REGISTERED_TOPIC=$TOPIC" \
  --source "$FN_DIR"

REGISTER_URL=$(gcloud functions describe register-user --gen2 --region "$REGION" --project "$PROJECT_ID" --format="value(serviceConfig.uri)")

echo ""
echo "==================================================================="
echo "GCP Showcase Deployed ($PROJECT_ID / $REGION)"
echo "register-user URL: $REGISTER_URL"
echo ""
echo "Next step: set SHOWCASE_CONFIG.apiBaseUrl in docs/index.html to:"
echo "  $REGISTER_URL"
echo "Or preview immediately without editing files via:"
echo "  https://allen5288.github.io/GCP-Apps-Collection/?api=$REGISTER_URL"
echo "==================================================================="
