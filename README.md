# GCP-Apps-Collection

> **Live Interactive Showcase:** [allen5288.github.io/GCP-Apps-Collection](https://allen5288.github.io/GCP-Apps-Collection/) · **Main Portfolio:** [allen5288.github.io](https://allen5288.github.io/) · **Deploy Script:** [`showcase-deploy/deploy-showcase.sh`](./showcase-deploy/deploy-showcase.sh)

GCP deployment things — small, real cases built on Google Cloud,
one case at a time, in the same pattern as the AWS and Azure
collections: working code + tests + a README that says what it
does for a real user and what it honestly costs.

## Cases

- `00 - CloudFunctions-AsyncUserRegisterApi` — **finished, 5/5.**
  Async user registration on Cloud Functions (2nd gen) +
  Firestore + Pub/Sub: a signup gets an immediate 202, the
  welcome step happens in the background, idempotent by Pub/Sub
  message id. Deploy with one script (`deploy.sh`, Sydney
  region), least-privilege IAM, cost notes at clinic volume.
- `01 - Terraform-EventDriven-CloudRun` — pre-existing Terraform
  sample (event-driven Cloud Run), not a daily case.
- `02 - CloudFunctions-ImageResize` — **finished, 5/5.**
  GCS-triggered thumbnails: an image upload produces 128/256/512
  px thumbnails under `thumbs/` in the same bucket. Deploy script
  + least-privilege IAM + `--retry` so transient failures
  redeliver; cost notes close the case. The deploy script has not
  been run against a real project yet.
- `03 - CloudFunctions-BookingReminders` — **day 4 of 5.**
  Scheduled booking reminders for the physio clinic: a Cloud
  Scheduler job calls an HTTP function every 15 minutes, which
  scans Firestore `bookings` for appointments in the next 24
  hours and publishes one message per due reminder to the
  `booking-reminders` Pub/Sub topic, recording each reminder in
  Firestore so it is never sent twice. A second, Pub/Sub-triggered
  function delivers through a sender seam (logging by default) and
  flips each reminder `pending` → `sent` / `failed`, so redelivery
  never contacts a patient twice. Day 4 adds `deploy.sh`:
  authenticated HTTP scan, Scheduler OIDC, sender `--retry`,
  least-privilege IAM, `--dry-run` + tests. The deploy script has
  not been run against a real project yet; cost notes close the
  case on day 5.

## How the cases are built

Each case takes 3–5 commits: a substantial chunk per commit
(working code + tests + README/docs in the same commit), and a
case is finished when it works end to end for its stated
user/business purpose. Nothing is deployed to a real GCP project
without saying so in the case README — deploy sketches are
marked NOT RUN until they have actually run.
