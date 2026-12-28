resource "google_pubsub_topic" "order_events" {
  project = var.project_id
  name    = "order-events-${var.environment}"

  labels = {
    environment = var.environment
    managed_by  = "terraform"
  }

  depends_on = [google_project_service.enabled]
}

resource "google_pubsub_topic" "order_events_dlq" {
  project = var.project_id
  name    = "order-events-dlq-${var.environment}"

  labels = {
    environment = var.environment
    managed_by  = "terraform"
  }

  depends_on = [google_project_service.enabled]
}

# Without a subscription a dead-letter topic drops everything it
# receives; this pull subscription retains failed events for 7 days.
resource "google_pubsub_subscription" "order_events_dlq_pull" {
  project = var.project_id
  name    = "order-events-dlq-pull-${var.environment}"
  topic   = google_pubsub_topic.order_events_dlq.id

  ack_deadline_seconds       = 30
  message_retention_duration = "604800s"
}

resource "google_pubsub_subscription" "order_events_push" {
  project = var.project_id
  name    = "order-events-worker-push-${var.environment}"
  topic   = google_pubsub_topic.order_events.id

  ack_deadline_seconds = 30

  push_config {
    push_endpoint = google_cloud_run_v2_service.worker.uri

    oidc_token {
      service_account_email = google_service_account.pubsub_invoker.email
      audience              = google_cloud_run_v2_service.worker.uri
    }
  }

  dead_letter_policy {
    dead_letter_topic     = google_pubsub_topic.order_events_dlq.id
    max_delivery_attempts = 5
  }

  retry_policy {
    minimum_backoff = "10s"
    maximum_backoff = "300s"
  }

  depends_on = [google_cloud_run_v2_service_iam_member.worker_invoker]
}
