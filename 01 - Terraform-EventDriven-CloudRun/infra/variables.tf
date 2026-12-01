variable "project_id" {
  description = "GCP project ID where resources will be deployed."
  type        = string
}

variable "region" {
  description = "GCP region for Cloud Run and Firestore."
  type        = string
  default     = "us-west2"
}

variable "environment" {
  description = "Deployment environment label (e.g. dev, staging, prod)."
  type        = string
  default     = "dev"
}

variable "ingest_image" {
  description = "Container image URI for the ingest Cloud Run service."
  type        = string
}

variable "worker_image" {
  description = "Container image URI for the worker Cloud Run service."
  type        = string
}

variable "allow_unauthenticated_ingest" {
  description = "Whether the ingest endpoint allows unauthenticated public HTTP calls."
  type        = bool
  default     = false
}
