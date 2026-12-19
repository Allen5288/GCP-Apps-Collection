# WaitlistApi on GCP — Cloud Run + Firestore

The physio clinic's fully-booked days are a quiet revenue leak: a
patient who cannot get a Thursday physio slot books somewhere else,
and when a Thursday patient cancels on Wednesday the slot sits
empty because reception has no list to call. This case is that
list, as a small API on Google Cloud: a patient joins the waitlist
for a service on a preferred date and is told their place in the
queue; reception lists the queue in order and works down it when a
slot frees up; a patient who no longer needs the slot cancels and
everyone behind them moves up. The earlier cases in this collection
were Cloud Functions; this one is Cloud Run — a container that
listens on `$PORT` and scales to zero between requests — because a
small always-addressable HTTP API with several routes is the shape
Cloud Run is for, and it is worth having one case that shows the
container side of GCP rather than only functions.

## Why this shape

Three decisions carry day 1:

- **Position is derived, never stored.** A stored `position` field
  has to be rewritten for everyone behind a cancellation, and any
  missed rewrite leaves two people told they are second. Here the
  queue is the still-waiting entries for a service+date sorted by
  `joined_at`, and position is just the index in that list — a
  cancellation moves everyone up by construction.
- **Joining is idempotent.** The document id is a hash of
  email+service+preferred_date, so a double-tap, a retried request
  or a second device cannot put the same person in the same queue
  twice; re-joining returns the existing entry and its current
  position. Re-joining after cancelling is a fresh entry at the
  back of the queue, which is the fair outcome.
- **Storage is a seam.** `handle_request` only calls
  `get` / `put` / `list_all` on a store. Tests and local runs use
  an in-memory dict; the deployed service uses Firestore, imported
  lazily so importing the module never needs GCP libraries or
  credentials. `list_all` streams the collection and filters in
  Python, so no composite index is needed at single-clinic volume.

## Architecture

```
Patient / reception ──> Cloud Run service (container, $PORT)
                             │  POST   /waitlist          join (idempotent)
                             │  GET    /waitlist?service=&preferred_date=
                             │  DELETE /waitlist/<id>     cancel
                             │  POST   /waitlist/<id>/offer|accept|decline
                             │  GET    /health
                             └──> Firestore collection `waitlist`
                                  (one document per entry;
                                   queue order derived on read;
                                   expiry swept lazily per request)
```

## Files (day 4 of 5 — Dockerfile, deploy.sh and IAM)

- `waitlist.py` — the pure rules, no GCP imports: the service
  allowlist, `validate_join` (name, email, service, preferred date
  not in the past), the deterministic `entry_id`, `build_entry`,
  the queue maths (`queue_for`, `with_positions`, `position_of`),
  the offer window, and the day 3 expiry rules (`is_stale`,
  `sweep_expired`, `active_offer`).
- `main.py` — `handle_request(method, path, body, store)` is the
  whole API surface, stdlib-only, so tests need no server; running
  the file serves it with a threading `http.server` on `$PORT`
  (default 8080). `InMemoryStore` is the fake (lock-guarded, for
  concurrent local requests); `FirestoreStore` is the real client,
  imported lazily. `WAITLIST_USE_LOCAL=1` forces the in-memory
  store. Each waitlist request first sweeps stale and lapsed
  entries, and the offer route enforces one active offer per
  service+date.
- `config.py` — day 4 env config, validated fail-fast at startup:
  `PORT` (1–65535, default 8080), `WAITLIST_USE_LOCAL` (only
  `1`/`true`/`0`/`false`/unset — a typo like `yes` is an error,
  not a guess), `WAITLIST_COLLECTION` (default `waitlist`) and
  optional `GCP_PROJECT`. A bad value stops the container naming
  the variable.
- `Dockerfile` + `.dockerignore` — `python:3.12-slim`, non-root
  user, only `config.py` / `main.py` / `waitlist.py` plus the
  pinned Firestore client in the image; tests and `seed.py` stay
  out. Listens on `$PORT` via `python main.py`.
- `deploy.sh` — `gcloud run deploy --source .` in Sydney
  (`australia-southeast1`) with `--min-instances=0` (scale to
  zero), `--max-instances=5`, 256Mi/1 CPU, concurrency 10, a
  least-privilege runtime service account and `--dry-run` mode.
  Private by default (`--no-allow-unauthenticated`); see Deploy.
- `tests/test_config.py` — 25 tests for env validation (defaults,
  bad `PORT`, `WAITLIST_USE_LOCAL` typos, collection/project
  shapes, the exact env `deploy.sh` sets).
- `tests/test_deploy.py` — 11 tests for the deploy wiring
  (dry-run scale-to-zero in Sydney, private by default, public
  only as explicit opt-in, `roles/datastore.user` only, bad
  config failing before any command, dry-run never calling
  `gcloud`, Dockerfile shape).
- `requirements.txt` — only `google-cloud-firestore==2.19.0`, the
  same pin as the 00 and 03 cases; imported lazily, so tests never
  need it installed.
- `tests/test_expiry_fairness.py` — 9 tests for day 3 (stale queue
  drops out, sweep leaves history alone, one active offer per
  service+date, other queues unaffected, lapsed offer frees the
  next person, stale accept/offer, rejoin-to-back after a lapse).
- `tests/test_offer.py` — 7 tests for the offer flow (head-only
  offer, window validation, accept, decline-to-next, lazy
  expiry, cancel-while-offered).
- `seed.py` — seeds three example patients against a locally
  running server and walks offer → decline → offer → accept.
- `tests/test_waitlist.py` — 13 tests for the pure rules.
- `tests/test_main.py` — 8 tests for the handler (join, idempotent
  re-join, queue order, cancel-moves-everyone-up, rejoin-to-back,
  400/404 paths) plus the Firestore store against a stub client.
  No GCP credentials, no network.
- `.gitignore` — `__pycache__/`, `*.pyc`, `.venv/`, `.pytest_cache/`.

## Run it locally

```bash
cd "04 - CloudRun-WaitlistApi"
python -m venv .venv && source .venv/bin/activate
pip install pytest
python -m pytest tests/ -v   # 73 tests, no GCP credentials needed

WAITLIST_USE_LOCAL=1 python main.py   # serves on :8080
curl -X POST localhost:8080/waitlist -H 'Content-Type: application/json' \
  -d '{"name":"Sam Lee","email":"sam@example.com","service":"physio","preferred_date":"2026-12-20"}'
curl 'localhost:8080/waitlist?service=physio&preferred_date=2026-12-20'
```

## Deploy (day 4 — script ready, NOT RUN)

Nothing has been deployed: no Cloud Run service, image or
Firestore collection exists for this case yet, and `deploy.sh`
has not been run against a real project. What day 4 adds is the
wiring, tested in dry-run:

```bash
cd "04 - CloudRun-WaitlistApi"
PROJECT_ID=my-gcp-project bash deploy.sh --dry-run   # prints, runs nothing
PROJECT_ID=my-gcp-project bash deploy.sh             # the real deploy
```

Before the real run, enable the Cloud Run, Cloud Build, Artifact
Registry and Firestore APIs and create Firestore in Native mode
in `australia-southeast1` (Sydney); the script preflights the
APIs and names any that are missing, but enables nothing itself.
It creates the `waitlist-api-runner` service account if missing,
grants it one role (below), then runs `gcloud run deploy
waitlist-api --source .` — with a `Dockerfile` present, `--source`
builds that Dockerfile with Cloud Build — with
`--min-instances=0` so the service scales to zero between
requests, `--max-instances=5`, `--memory=256Mi`, `--cpu=1`,
`--concurrency=10`, `--timeout=30s` and env vars
`GCP_PROJECT=<project>` + `WAITLIST_COLLECTION=waitlist`.
`WAITLIST_USE_LOCAL` is deliberately never set, so a deployed
service cannot quietly run on the in-memory store and lose every
entry on scale-to-zero; `config.py` also rejects any
`WAITLIST_USE_LOCAL` value it does not recognise at startup.

### IAM — least privilege

The runtime service account gets exactly one role:
`roles/datastore.user` (Firestore document read/write — the
narrowest predefined role covering it; Firestore has no
per-collection IAM, so collection-level scoping would need
security rules, which do not apply to server clients). No
owner/editor, no Pub/Sub, no storage, no secrets.

The service itself is **private by default**
(`--no-allow-unauthenticated`): the API has no app-level
authentication yet, and the queue listing carries names and
emails, so only identities granted `roles/run.invoker` can call
it at all. `ALLOW_UNAUTHENTICATED=1` makes it public for a demo
and prints a warning; a real clinic deployment needs app-level
auth first either way (day 5 states this in the failure modes).

## 5-day plan

- **Day 1 — scaffold:** pure waitlist rules, the
  HTTP handler with join/list/cancel/health, Firestore seam with
  in-memory fake, 21 tests, README with the plan.
- **Day 2 — offer flow:** done, see the dated section below.
- **Day 3 — expiry and fairness:** done, see the dated section
  below.
- **Day 4 (this commit) — Dockerfile + deploy.sh + IAM:** done,
  see the dated section below.
- **Day 5 — cost notes + finish:** cost at clinic volume (Cloud
  Run requests/CPU-seconds at scale-to-zero + Firestore
  reads/writes, with the free-tier arithmetic and a tested
  estimator), failure modes (concurrent joins, clock/timezone on
  preferred dates, unauthenticated writes), case finished.

## 2026-12-16 — Day 1: scaffold

Day 1 is the queue, not the container. The interesting problem in
a waitlist is not HTTP, it is fairness under churn: people join,
cancel and rejoin, and the order has to stay explainable to the
patient who asks "why am I third?". Deriving position from join
order on every read makes the answer mechanical — you joined at
this time, these two waiting people joined earlier — and removes
the whole class of bugs where a stored position drifts from the
real queue. The deterministic entry id does the same for
duplicates: there is exactly one document a given person can
occupy in a given queue, so idempotency is a property of the key,
not of careful request handling.

The Cloud Run shape is deliberately boring on day 1: a stdlib
HTTP handler behind `handle_request`, no web framework. A
framework would earn its place with routing, auth middleware or
request validation at scale; three routes do not need one, and
keeping the transport a thin shell over a pure function means the
tests assert on the API contract directly. Day 4's Dockerfile
will run this same file.

Honest limits: nothing is deployed — no Cloud Run service, no
Firestore collection, no container image yet (day 4), and the
Firestore path is a seam tested against a stub client, not a live
call. There is no authentication: anyone who can reach the
service could join or cancel entries, which day 5's failure modes
will state plainly and a real clinic deployment would need to fix
before use. No patient has been contacted; the offer flow that
would notify the head of the queue is day 2, and even then the
notification itself stays behind a logging seam in this case.

## 2026-12-17 — Day 2: offer flow

Commit 2 of 5. When a slot frees up, reception offers it to the
head of the queue and nobody else: `POST /waitlist/<id>/offer`
with an optional `expires_in_minutes` (5 to 1440, default 120)
returns `409` naming the head if the entry is not first, because
offering down the list while the head still waits is how a
waitlist stops being fair. `POST /waitlist/<id>/accept` inside
the window marks the entry `booked`; `POST /waitlist/<id>/decline`
marks it `declined` and names the next person, so reception's
next call is in the same response. Expiry is lazy — there is no
background sweeper on a scale-to-zero service — so a lapsed offer
is applied when the entry is next touched: accepting late
returns `409`, marks the entry `expired`, and names who is next.
An offered patient can still cancel outright. `seed.py` seeds
three example patients against a locally running server and
walks offer, decline, offer, accept end to end.

Honest limits: still nothing deployed and no authentication, so
anyone who can reach the service could offer or accept on a
patient's behalf — stated plainly for day 5, and a real clinic
deployment needs auth first. No notification is sent; reception
still makes the call, the API only keeps the order and the
deadline. One active offer per service+date is day 3's fairness
rule; today two different queues can each hold an offer, and the
same queue cannot be offered past its head.

## 2026-12-18 — Day 3: expiry and fairness

Commit 3 of 5. Day 2 left a fairness hole: once the head is
offered, the next person becomes head of the *waiting* queue and
could be offered the same slot, so two people would each believe
the slot is theirs to take. Now at most one active offer exists
per service+date — offering anyone else in that queue returns
`409` naming who holds the offer, and the queue listing shows
the holder in an `offered` field alongside the waiting list.
Different services or dates are different slots, so they hold
their offers independently. The active offer must resolve first:
accept, decline or cancel frees the slot for the head of the
waiting queue, which is the same "who is next" answer in every
case, derived from join order rather than a stored pointer.

Expiry is now swept on every waitlist request, not only when the
expired entry itself is touched. A waiting or offered entry
whose preferred date has passed expires with
`expired_reason: preferred_date_passed` instead of sitting at the
head of a queue for a day that is gone; a lapsed offer expires
with `expired_reason: offer_lapsed` and frees the next person
immediately, so reception can offer them directly without first
prodding the lapsed entry. Booked, cancelled and declined
entries are history and the sweep never rewrites them. Rejoining
after a lapse is a fresh entry at the back of the queue — the
fair outcome, same as rejoining after cancelling. The sweep
rides on the `list_all` stream each request already makes, with
a write only for entries that actually expire, so it needs no
background worker and no new index at clinic volume.

Honest limits: still nothing deployed — no Cloud Run service,
container or Firestore collection (day 4) — and still no
authentication, so anyone who can reach the service could join,
offer or accept on a patient's behalf; a real clinic deployment
needs auth before use, and day 5 states this in the failure
modes. Expiry is lazy, so a stale entry only flips to `expired`
when a request next touches the store; between requests the
stored status can lag reality, which is the deliberate trade for
scale-to-zero. "Preferred date has passed" is judged on the
server's UTC date, so a Sydney clinic's day boundary is off by
the UTC offset until day 5's timezone discussion. No
notification is sent; reception still makes the call.

## 2026-12-19 — Day 4: Dockerfile, deploy.sh and IAM

Commit 4 of 5. The container is deliberately boring: `python:
3.12-slim`, the pinned Firestore client, the three runtime
modules, a non-root user, and `python main.py` listening on
`$PORT`. Tests and `seed.py` stay out of the image via
`.dockerignore`. `deploy.sh` follows the same pattern as the
earlier cases — strict mode, config from the environment only,
`--dry-run` printing every `gcloud` command and running none —
and deploys to Sydney with `--min-instances=0`, because a clinic
waitlist is idle most of the day and scale-to-zero is the whole
cost story day 5 will price. `--max-instances=5`, 256Mi and one
CPU bound the worst case; concurrency is 10, and `serve()` now
uses a threading HTTP server (with a lock on the in-memory store)
so concurrent requests to one instance are not serialised behind
a single Firestore stream.

Two fail-fast decisions carry the day. First, env config is
validated at startup in `config.py`: `PORT` must be a real port,
`WAITLIST_COLLECTION` and `GCP_PROJECT` must have the right
shape, and `WAITLIST_USE_LOCAL` accepts only known values — the
old `== "1"` check meant a typo like `yes` silently selected
Firestore locally, and the reverse typo in production would have
meant an in-memory store losing every entry on scale-to-zero.
`deploy.sh` mirrors this, validating its own inputs and failing
before printing or running any command, and never sets
`WAITLIST_USE_LOCAL` at all. Second, the deployed service is
private by default: there is still no app-level authentication
and the queue listing carries names and emails, so
`--no-allow-unauthenticated` plus `roles/run.invoker` grants is
the honest default, with `ALLOW_UNAUTHENTICATED=1` as an explicit,
warned demo opt-in. The runtime service account gets exactly
`roles/datastore.user` and nothing else.

Honest limits: still nothing deployed — `deploy.sh` has only run
in `--dry-run`, no image has been built, no Cloud Run service or
Firestore collection exists, and the Dockerfile has not been
built locally or by Cloud Build, so the first real deploy may
still surface build or API-enablement issues the dry-run tests
cannot see. There is no app-level authentication, so even the
private default only controls who can reach the API, not who can
offer or accept once they can; a real clinic deployment needs
auth before use. No notification is sent; reception still makes
the call. Day 5 closes the case with cost notes at clinic volume
and the failure modes.
