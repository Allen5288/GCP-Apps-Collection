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
                             │  GET    /health
                             └──> Firestore collection `waitlist`
                                  (one document per entry;
                                   queue order derived on read)
```

## Files (day 2 of 5 — offer flow)

- `waitlist.py` — the pure rules, no GCP imports: the service
  allowlist, `validate_join` (name, email, service, preferred date
  not in the past), the deterministic `entry_id`, `build_entry`,
  and the queue maths (`queue_for`, `with_positions`,
  `position_of`).
- `main.py` — `handle_request(method, path, body, store)` is the
  whole API surface, stdlib-only, so tests need no server; running
  the file serves it with `http.server` on `$PORT` (default 8080)
  for local use. `InMemoryStore` is the fake; `FirestoreStore` is
  the real client, imported lazily. `WAITLIST_USE_LOCAL=1` forces
  the in-memory store.
- `requirements.txt` — only `google-cloud-firestore==2.19.0`, the
  same pin as the 00 and 03 cases; imported lazily, so tests never
  need it installed.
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
python -m pytest tests/ -v   # 28 tests, no GCP credentials needed

WAITLIST_USE_LOCAL=1 python main.py   # serves on :8080
curl -X POST localhost:8080/waitlist -H 'Content-Type: application/json' \
  -d '{"name":"Sam Lee","email":"sam@example.com","service":"physio","preferred_date":"2026-12-20"}'
curl 'localhost:8080/waitlist?service=physio&preferred_date=2026-12-20'
```

## 5-day plan

- **Day 1 — scaffold:** pure waitlist rules, the
  HTTP handler with join/list/cancel/health, Firestore seam with
  in-memory fake, 21 tests, README with the plan.
- **Day 2 (this commit) — offer flow:** done, see the dated
  section below.
- **Day 3 — expiry and fairness:** stale entries (preferred date
  passed) drop out of the queue; one active offer per
  service+date; the rules for who is next when an offer lapses.
- **Day 4 — Dockerfile + deploy.sh + IAM:** a slim Python
  container listening on `$PORT`, `gcloud run deploy` in Sydney
  (`australia-southeast1`) with `--min-instances=0` (scale to
  zero), a least-privilege runtime service account
  (`roles/datastore.user` only), `--dry-run` mode and tests.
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
