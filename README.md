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
- `03 - CloudFunctions-BookingReminders` — **finished, 5/5.**
  Scheduled booking reminders for the physio clinic: a Cloud
  Scheduler job calls an HTTP function every 15 minutes, which
  scans Firestore `bookings` for appointments in the next 24
  hours and publishes one message per due reminder to the
  `booking-reminders` Pub/Sub topic, recording each reminder in
  Firestore so it is never sent twice. A second, Pub/Sub-triggered
  function delivers through a sender seam (logging by default) and
  flips each reminder `pending` → `sent` / `failed`, so redelivery
  never contacts a patient twice. `deploy.sh` wires the
  authenticated HTTP scan, Scheduler OIDC, sender `--retry` and
  least-privilege IAM; day 5 closes with cost notes and a tested
  estimator (Firestore reads from rescanning are the meter that
  moves; $0 at clinic volume under the stated free-tier
  assumptions) plus failure modes. The deploy script has not
  been run against a real project yet.
- `04 - CloudRun-WaitlistApi` — **in progress, 2/5.**
  Waitlist for the physio clinic's fully-booked days, on Cloud
  Run + Firestore: a patient joins the queue for a service on a
  preferred date and is told their position, reception lists the
  queue in order when a slot frees up, cancelling moves everyone
  behind up. Position is derived from join order on every read
  (never stored), and joining is idempotent by a deterministic
  document id. Day 1 is the scaffold — pure rules, stdlib HTTP
  handler, Firestore seam with in-memory fake, 21 tests. Nothing
  is deployed yet; the container and `deploy.sh` are day 4.

## How the cases are built

Each case takes 3–5 commits: a substantial chunk per commit
(working code + tests + README/docs in the same commit), and a
case is finished when it works end to end for its stated
user/business purpose. Nothing is deployed to a real GCP project
without saying so in the case README — deploy sketches are
marked NOT RUN until they have actually run.
