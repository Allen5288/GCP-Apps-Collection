#!/usr/bin/env bash
# teardown-showcase.sh — Delete GCP showcase resources to guarantee zero ongoing charges.
set -euo pipefail

PROJECT_ID="${GCP_PROJECT_ID:-${PROJECT_ID:-}}"
REGION="${GCP_REGION:-us-central1}"

if [ -z "$PROJECT_ID" ]; then
  echo "Error: GCP_PROJECT_ID is required." >&2
  exit 1
fi

echo "==> Deleting Cloud Functions (2nd gen) in $PROJECT_ID ($REGION)..."
gcloud functions delete register-user --gen2 --region "$REGION" --project "$PROJECT_ID" --quiet || true
gcloud functions delete send-welcome --gen2 --region "$REGION" --project "$PROJECT_ID" --quiet || true

echo "==> Teardown complete."
