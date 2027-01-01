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
- `04 - CloudRun-WaitlistApi` — **finished, 5/5.**
  Waitlist for the physio clinic's fully-booked days, on Cloud
  Run + Firestore: a patient joins the queue for a service on a
  preferred date and is told their position, reception lists the
  queue in order when a slot frees up, cancelling moves everyone
  behind up. Position is derived from join order on every read
  (never stored), and joining is idempotent by a deterministic
  document id. Day 2 added the head-only offer flow, day 3 lazy
  expiry with one active offer per service+date, and day 4 the
  deploy wiring: slim Dockerfile, `deploy.sh` (Sydney,
  `--min-instances=0` scale-to-zero, private by default,
  least-privilege `roles/datastore.user` runtime account,
  `--dry-run`) and fail-fast env config validation. Day 5 closes
  with a tested cost estimator and failure modes, 84 tests:
  Firestore reads follow collection size, not traffic (every
  request streams the whole collection; an offer streams it
  three times), so $0 at clinic volume under the stated
  free-tier assumptions, but retained history left to grow to
  5,000 documents costs about $4.25/month at the same traffic.
  Nothing is deployed yet; the deploy script has not been run
  against a real project.

- `05 - CloudRun-ClassBookingApi` — **finished, 5/5.**
  Class booking for a yoga/pilates studio on Cloud Run +
  Firestore: sessions with fixed capacity, members book a spot,
  a full class is a clean 409, cancelling frees the spot.
  Spots left is derived from active bookings on every read,
  never a stored counter, and deterministic ids make retries
  safe. Day 2 adds the waitlist: join a full class, position
  derived from join order, leave any time, and a cancellation
  promotes the head of the queue directly into the freed spot.
  Day 3 makes the capacity check transactional: mutating
  requests run in a Firestore transaction anchored on a
  `booking_version` bump on the class document, so the last
  spot is sold once and promotion cannot be queue-jumped
  (32 tests, including threaded races and a fake-Firestore
  retry). Day 4 adds the deploy wiring: slim Dockerfile,
  fail-fast env config, and `deploy.sh` for Cloud Run in Sydney
  (scale-to-zero, capped instances, private by default,
  runtime account with `roles/datastore.user` only, prefixed
  `classbooking_` collections so they cannot collide with the
  earlier waitlist case). Day 5 closes with a tested cost
  estimator and failure modes, 79 tests: Firestore reads bind
  first and it is not close — the timetable listing re-streams
  bookings and waitlist per listed class, so a small studio
  models at $2.24/month in month 1 and $29.15/month by month 6
  on retained history alone, while Cloud Run compute and
  Firestore writes stay inside the assumed free allowances.
  Nothing is deployed yet; the deploy script has only run in
  `--dry-run`, and app-level auth plus per-class queries come
  before a real studio.
- `06 - CloudRun-ToolHireApi` — **finished, 5/5.**
  Hire desk for a community tool library on Cloud Run +
  Firestore: catalogue, checkout and return, with availability,
  overdue and late fee all derived from the hire records on
  every read (never stored flags), and deterministic ids so a
  retried checkout cannot hire a tool twice. Day 2 adds
  reservations: half-open booking windows with overlap checks
  against active hires (an overdue hire blocks everything until
  returned) and existing reservations, and checkout that cannot
  steal a booked window. Day 3 makes checkout, return and
  reservation transactional, anchored on a `hire_version` bump
  on the tool document, so two desks racing cannot hire the same
  tool to two members. Day 4 adds the deploy wiring: slim
  Dockerfile, fail-fast env config (no silent in-memory
  fall-back), and `deploy.sh` for Cloud Run in Sydney
  (scale-to-zero, capped instances, private by default,
  runtime account with `roles/datastore.user` only, prefixed
  `toolhire_` collections). Day 5 closes with a tested cost
  estimator and failure modes, 92 tests: Firestore reads bind
  first — whole-collection streams put one library at
  $0.0510/month under the stated assumptions (111% of the
  assumed daily read quota, while writes and scale-to-zero
  Cloud Run stay under 1% of theirs), the same library five
  months later at $3.7284/month on retained history alone, so
  per-tool queries and archiving come before multi-branch use.
  Nothing is deployed yet; the deploy script has only run in
  `--dry-run`, and app-level auth, member accounts and a
  backup/retention policy come before a real library.

- `07 - CloudRun-PantryStockApi` — **day 3 of 5.**
  Stock desk for a community food pantry on Cloud Run +
  Firestore: donations arrive as lots with expiry dates,
  volunteers allocate food to hampers first-expiry-first-out,
  and remaining quantity, expiry status and the per-item stock
  summary are all derived from the lot and allocation records
  on every read (never stored counters). Expired lots are
  recorded but never allocated, allocation is all-or-nothing
  with the usable quantity named on a 409, and delivery-note /
  hamper-ticket references make retries safe without merging
  two real deliveries of identical goods. Day 2 makes a hamper a basket of items planned all-or-nothing across the whole basket (every shortage named in one 409), judges expiry on the pantry's local date (`PANTRY_TIMEZONE`, default `Australia/Sydney`) instead of the UTC date, and closes the loop: collecting a hamper when it is handed over (collected food never returns to the shelf) and writing off expired lots so deliberate disposal stops inflating the expired view. Day 3 makes every mutating request transactional, bumping an internal `stock_version` on each lot an allocation touches so two desks racing for the last tins serialise on the lot documents and the loser retries into a clean shortage 409 (46 tests, Firestore path fake-tested only). Nothing is deployed
  yet; day 4 is deploy wiring, dry-run only.
  

## How the cases are built

Each case takes 3–5 commits: a substantial chunk per commit
(working code + tests + README/docs in the same commit), and a
case is finished when it works end to end for its stated
user/business purpose. Nothing is deployed to a real GCP project
without saying so in the case README — deploy sketches are
marked NOT RUN until they have actually run.
