# Event-Driven Cloud Run on GCP (Terraform + Least-Privilege IAM)

A production-minded GCP sample project managed with **Terraform**. It demonstrates how to build an asynchronous, event-driven pipeline on Google Cloud using **Cloud Run (v2)**, **Pub/Sub** (with a Dead-Letter Queue), **Firestore (Native mode)**, and **least-privilege Service Accounts**.

## Architecture

```mermaid
flowchart LR
    Client["Client / Caller"] -->|"POST /events (202)"| Ingest["Cloud Run: ingest\n(sa-event-ingest)"]
    Ingest -->|"roles/pubsub.publisher\n(topic-scoped)"| Topic["Pub/Sub Topic\norder-events"]
    Topic -->|"OIDC Push\n(sa-pubsub-invoker)"| Worker["Cloud Run: worker (Private)\n(sa-event-worker)"]
    Topic -->|"After 5 failed\ndeliveries"| DLQ["Pub/Sub DLQ\norder-events-dlq"]
    Worker -->|"Idempotent create()\n(roles/datastore.user)"| Firestore["Firestore Native\nprocessed_events"]
```

## GCP Best Practices Demonstrated

1. **No Default Compute Service Account**: Each workload has a dedicated service account (`sa-event-ingest`, `sa-event-worker`, `sa-pubsub-invoker`) instead of sharing the overly permissive default Compute Engine SA.
2. **Resource-Scoped Least-Privilege IAM**:
   - `sa-event-ingest` only gets `roles/pubsub.publisher` on the specific `order-events` topic (via `google_pubsub_topic_iam_member`), not project-wide Pub/Sub admin.
   - `sa-event-worker` only gets `roles/datastore.user` and `roles/logging.logWriter`.
   - `sa-pubsub-invoker` only gets `roles/run.invoker` on the private `worker` Cloud Run service.
3. **Private Worker with OIDC Push Auth**: The `worker` service restricts ingress (`INGRESS_TRAFFIC_INTERNAL_LOAD_BALANCER`) and rejects unauthenticated traffic. Pub/Sub authenticates each push delivery using a signed OIDC token.
4. **Dead-Letter Queue (DLQ) + Retry Backoff**: Failed deliveries retry with exponential backoff (`10s` to `300s`) up to 5 attempts before routing to `order-events-dlq`. Malformed payloads return `400` so poison pills do not loop.
5. **Idempotent Event Processing**: The worker uses `event_id` as the Firestore document ID with `create()`. Duplicate Pub/Sub deliveries catch `AlreadyExists` and return `204` safely.
6. **Non-Root Containers**: Both `Dockerfile`s run Gunicorn as an unprivileged `appuser`.

## Project Layout

```text
01 - Terraform-EventDriven-CloudRun/
├── infra/
│   ├── apis.tf                    # Enables only required GCP APIs
│   ├── cloudrun.tf                # Ingest + private Worker Cloud Run v2 services
│   ├── firestore.tf               # Firestore Native database
│   ├── iam.tf                     # Dedicated SAs + least-privilege bindings
│   ├── outputs.tf                 # Service URLs, topics, and SA emails
│   ├── pubsub.tf                  # Topic, DLQ topic, OIDC push subscription
│   ├── terraform.tfvars.example   # Example variable values
│   ├── variables.tf               # Input variables
│   └── versions.tf                # Terraform & google provider constraints
├── services/
│   ├── ingest/                    # HTTP API -> Pub/Sub publisher (202 Accepted)
│   └── worker/                    # Pub/Sub push handler -> Firestore (204)
└── tests/
    └── test_services.py           # Unit tests with local fakes (no GCP creds needed)
```

## Run Unit Tests Locally

```bash
cd "01 - Terraform-EventDriven-CloudRun"
python -m venv .venv && source .venv/bin/activate
pip install -r services/ingest/requirements.txt -r services/worker/requirements.txt pytest
pytest -v
```

## Deploy with Terraform

1. Build and push both container images to Artifact Registry:

```bash
export PROJECT_ID="your-gcp-project-id"
export REGION="us-west2"

gcloud artifacts repositories create apps \
  --repository-format=docker --location="$REGION" --project="$PROJECT_ID"

gcloud builds submit services/ingest \
  --tag "$REGION-docker.pkg.dev/$PROJECT_ID/apps/event-ingest:latest" \
  --project="$PROJECT_ID"

gcloud builds submit services/worker \
  --tag "$REGION-docker.pkg.dev/$PROJECT_ID/apps/event-worker:latest" \
  --project="$PROJECT_ID"
```

2. Configure variables and apply:

```bash
cd infra
cp terraform.tfvars.example terraform.tfvars
# Edit terraform.tfvars with your project_id and image URIs

terraform init
terraform plan
terraform apply
```

3. Test the deployed pipeline (authenticated):

```bash
INGEST_URL=$(terraform output -raw ingest_url)
TOKEN=$(gcloud auth print-identity-token)

curl -X POST "$INGEST_URL/events" \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"event_type": "order.created", "payload": {"order_id": 101, "total": 49.50}}'
```
