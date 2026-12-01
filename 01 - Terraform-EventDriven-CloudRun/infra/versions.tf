terraform {
  required_version = ">= 1.6.0"

  required_providers {
    google = {
      source  = "hashicorp/google"
      version = "~> 6.0"
    }
  }

  # Best practice for teams: store state in a versioned GCS bucket.
  # Uncomment and configure before running in a shared environment:
  # backend "gcs" {
  #   bucket = "your-terraform-state-bucket"
  #   prefix = "gcp-apps-collection/01-event-driven-cloudrun"
  # }
}

provider "google" {
  project = var.project_id
  region  = var.region
}
