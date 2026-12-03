#!/usr/bin/env bash
# deploy.sh — deploy AsyncUserRegisterApi to GCP (Cloud Functions 2nd gen).
#
# Deploys both functions in main.py:
#   register-user — HTTP trigger, the fast path (validate, write, publish, 202)
#   send-welcome  — Pub/Sub trigger on the user-registered topic
#
# Usage (run from this folder):
#   PROJECT_ID=my-gcp-project ./deploy.sh
#
# Nothing in this script holds a real project id or a secret: the
# project comes from PROJECT_ID, the region defaults to
# australia-southeast1 (Sydney), and both functions read their config
# from environment variables at runtime (see main.py). The deploy
# identity needs roles/cloudfunctions.developer on the project and
# roles/iam.serviceAccountUser on the runtime service accounts — see
# README, "IAM — least privilege".
#
# Firestore rules (firestore.rules) are NOT deployed by this script:
# they go out with the Firebase CLI (`firebase deploy --only
# firestore:rules`), which is a different tool from gcloud.
set -euo pipefail

cd "$(dirname "$0")"

PROJECT_ID="${PROJECT_ID:-}"
REGION="${REGION:-australia-southeast1}"
TOPIC="${USER_REGISTERED_TOPIC:-user-registered}"

if [ -z "$PROJECT_ID" ]; then
  echo "PROJECT_ID is required: PROJECT_ID=my-gcp-project ./deploy.sh" >&2
  exit 1
fi

if ! command -v gcloud >/dev/null 2>&1; then
  echo "gcloud is not installed — see https://cloud.google.com/sdk/docs/install" >&2
  exit 1
fi

# The HTTP function is public: anyone can register. The write it
# makes is still guarded — the Firestore rule only allows a create
# with the exact shape (name, email, status "pending"), and the
# duplicate check in main.py returns 409 for a second signup.
gcloud functions deploy register-user \
  --gen2 \
  --project "$PROJECT_ID" \
  --region "$REGION" \
  --runtime python312 \
  --trigger-http \
  --allow-unauthenticated \
  --entry-point register_user \
  --set-env-vars "GCP_PROJECT=$PROJECT_ID,USER_REGISTERED_TOPIC=$TOPIC" \
  --source .

# The subscriber is not HTTP: it only runs when Pub/Sub delivers a
# message on the topic, so there is no public URL to protect.
gcloud functions deploy send-welcome \
  --gen2 \
  --project "$PROJECT_ID" \
  --region "$REGION" \
  --runtime python312 \
  --trigger-topic "$TOPIC" \
  --entry-point send_welcome \
  --set-env-vars "GCP_PROJECT=$PROJECT_ID,USER_REGISTERED_TOPIC=$TOPIC" \
  --source .

echo "Deployed to $PROJECT_ID ($REGION): register-user + send-welcome."
echo "Deploy the Firestore rules next: firebase deploy --only firestore:rules"
