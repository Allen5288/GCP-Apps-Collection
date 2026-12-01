output "ingest_url" {
  description = "HTTPS URL of the ingest Cloud Run service."
  value       = google_cloud_run_v2_service.ingest.uri
}

output "worker_url" {
  description = "HTTPS URL of the private worker Cloud Run service."
  value       = google_cloud_run_v2_service.worker.uri
}

output "pubsub_topic" {
  description = "Pub/Sub topic receiving ingested events."
  value       = google_pubsub_topic.order_events.id
}

output "pubsub_dlq_topic" {
  description = "Dead-letter Pub/Sub topic for failed deliveries."
  value       = google_pubsub_topic.order_events_dlq.id
}

output "service_accounts" {
  description = "Dedicated least-privilege service accounts."
  value = {
    ingest         = google_service_account.ingest.email
    worker         = google_service_account.worker.email
    pubsub_invoker = google_service_account.pubsub_invoker.email
  }
}
