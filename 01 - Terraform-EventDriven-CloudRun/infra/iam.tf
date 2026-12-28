data "google_project" "current" {
  project_id = var.project_id
}

# 1. Dedicated Service Account for the Ingest Cloud Run service
resource "google_service_account" "ingest" {
  project      = var.project_id
  account_id   = "sa-event-ingest-${var.environment}"
  display_name = "Event Ingest Cloud Run (${var.environment})"

  depends_on = [google_project_service.enabled]
}

# Least-privilege: Ingest can ONLY publish to the specific order-events topic
resource "google_pubsub_topic_iam_member" "ingest_publisher" {
  project = var.project_id
  topic   = google_pubsub_topic.order_events.name
  role    = "roles/pubsub.publisher"
  member  = "serviceAccount:${google_service_account.ingest.email}"
}

resource "google_project_iam_member" "ingest_log_writer" {
  project = var.project_id
  role    = "roles/logging.logWriter"
  member  = "serviceAccount:${google_service_account.ingest.email}"
}

# 2. Dedicated Service Account for the Worker Cloud Run service
resource "google_service_account" "worker" {
  project      = var.project_id
  account_id   = "sa-event-worker-${var.environment}"
  display_name = "Event Worker Cloud Run (${var.environment})"

  depends_on = [google_project_service.enabled]
}

# Least-privilege: Worker only needs Firestore read/write and log writing
resource "google_project_iam_member" "worker_firestore_user" {
  project = var.project_id
  role    = "roles/datastore.user"
  member  = "serviceAccount:${google_service_account.worker.email}"
}

resource "google_project_iam_member" "worker_log_writer" {
  project = var.project_id
  role    = "roles/logging.logWriter"
  member  = "serviceAccount:${google_service_account.worker.email}"
}

# 3. Dedicated Service Account for Pub/Sub Push OIDC authentication
resource "google_service_account" "pubsub_invoker" {
  project      = var.project_id
  account_id   = "sa-pubsub-invoker-${var.environment}"
  display_name = "Pub/Sub Push OIDC Invoker (${var.environment})"

  depends_on = [google_project_service.enabled]
}

# Only this invoker SA can call the private Worker Cloud Run service
resource "google_cloud_run_v2_service_iam_member" "worker_invoker" {
  project  = var.project_id
  location = var.region
  name     = google_cloud_run_v2_service.worker.name
  role     = "roles/run.invoker"
  member   = "serviceAccount:${google_service_account.pubsub_invoker.email}"
}

# Optional public access for the Ingest service (off by default)
resource "google_cloud_run_v2_service_iam_member" "ingest_public" {
  count = var.allow_unauthenticated_ingest ? 1 : 0

  project  = var.project_id
  location = var.region
  name     = google_cloud_run_v2_service.ingest.name
  role     = "roles/run.invoker"
  member   = "allUsers"
}

# Pub/Sub service agent permissions required for Dead-Letter Queue forwarding
locals {
  pubsub_service_agent = "serviceAccount:service-${data.google_project.current.number}@gcp-sa-pubsub.iam.gserviceaccount.com"
}

resource "google_pubsub_topic_iam_member" "dlq_publisher" {
  project = var.project_id
  topic   = google_pubsub_topic.order_events_dlq.name
  role    = "roles/pubsub.publisher"
  member  = local.pubsub_service_agent
}

resource "google_pubsub_subscription_iam_member" "main_sub_subscriber" {
  project      = var.project_id
  subscription = google_pubsub_subscription.order_events_push.name
  role         = "roles/pubsub.subscriber"
  member       = local.pubsub_service_agent
}

# Pub/Sub mints the OIDC token for push delivery by impersonating the
# invoker SA, so the service agent needs Token Creator on that SA only.
resource "google_service_account_iam_member" "pubsub_token_creator" {
  service_account_id = google_service_account.pubsub_invoker.name
  role               = "roles/iam.serviceAccountTokenCreator"
  member             = local.pubsub_service_agent
}

# Pub/Sub must be able to ack messages it forwards to the DLQ.
resource "google_pubsub_subscription_iam_member" "dlq_sub_subscriber" {
  project      = var.project_id
  subscription = google_pubsub_subscription.order_events_dlq_pull.name
  role         = "roles/pubsub.subscriber"
  member       = local.pubsub_service_agent
}
