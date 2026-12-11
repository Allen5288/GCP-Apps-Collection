# BookingReminders on GCP — Cloud Functions (2nd gen), Scheduler trigger

The physio clinic (the same clinic as the AI Apps Physio Clinic
Assistant and the Azure Functions booking-reminders case) loses
money on no-shows: an empty 45-minute slot is an hour of a
physio's time nobody pays for, and a patient who forgets is not a
patient who cancelled — the slot cannot be rebooked. A nudge 24
hours before, and again 2 hours before, fixes most of that: the
patient either turns up or cancels in time for someone else to
take the slot. This case is that nudge, on Google Cloud: a Cloud
Scheduler job calls an HTTP function every 15 minutes, the
function scans Firestore `bookings` for appointments in the next
24 hours, and for each one due a reminder it publishes one message
to the `booking-reminders` Pub/Sub topic and records the reminder
in Firestore so it is never sent twice. The actual sending (SMS /
email) is a second function subscribed to the topic — day 3.

## Why this shape

The reminder is a derived decision about a booking, not a second
booking: the patient books once, and the system derives the nudges.
Making the booking API send reminders would couple a fast user
request to a scan over every upcoming appointment; making a human
send them does not scale past a dozen bookings a day. A scheduled
scan keeps the rule in one place — confirmed booking inside 24
hours, get a reminder — and the function only ever runs when the
clock says so.

Two design points worth knowing up front:

- **Publish, don't send.** Sending (SMS/email) is slow, flaky and
  third-party. Doing it inside the scan would make one bad phone
  number fail the run for every other patient and would tie the
  schedule to the sender's latency. Publishing one message per
  reminder keeps the scan fast and lets the sender retry on its own
  (day 3). The Firestore reminder document is the dedupe: the
  handler checks it before publishing, so a Scheduler retry or a
  re-run after a crash resends nothing.
- **One reminder per window, smallest window wins.** A booking 90
  minutes away sits inside both the 24h and the 2h windows. Sending
  both would spam the patient with two messages saying nearly the
  same thing, and the 24h one would be a lie. The 2h reminder is
  the truthful one, so it wins. Each window is sent at most once
  per booking — the reminder key is `<bookingId>__<window>`.

## Architecture

```
Cloud Scheduler (every 15 min) ──>  Cloud Function (2nd gen, HTTP)
                                        │  list bookings starting
                                        │  in the next 24h
                                        │  per booking: due? already
                                        │  sent? → publish one
                                        │  message + record reminder
                                        ├──> Pub/Sub topic
                                        │    booking-reminders
                                        │    (sender subscribes, day 3)
                                        └──> Firestore collection
                                             reminders (dedupe)
```

## Files (day 2 of 5 — seed + smoke test)

- `reminders.py` — the pure rules, no GCP imports: the two windows
  (24h, 2h), `parse_time` (ISO 8601 → aware UTC, naive read as
  UTC), `reminder_due` (smallest window that applies, exact
  boundaries inclusive, starting-now is not due), `should_remind`
  (confirmed only; cancelled / completed / other statuses,
  missing or bad fields, too-early, in-the-past and already-sent
  all skip with a reason), `reminder_key`
  (`<bookingId>__<window>`, rejects ids with slashes),
  `build_reminder` (one dict for both the Firestore document and
  the Pub/Sub payload, so the two can never disagree).
- `main.py` — the `send_booking_reminders` HTTP entry point and the
  two seams. `BookingStore` (`list_upcoming` / `reminder_exists` /
  `record_reminder`): `InMemoryStore` is the fake used by tests and
  local runs, `FirestoreStore` is the real client, imported lazily
  — its query is a range on `start_time` only, with status filtered
  in Python, so no composite index is needed (see the docstring).
  `ReminderPublisher` (`publish`): `LocalPublisher` records
  messages in memory, `PubSubPublisher` is the real client, also
  lazy. `run_reminders` is the scan itself: a bad booking is
  skipped with its reason, a publish/record failure for one booking
  is counted as an error and the scan continues — one bad row never
  fails the run for every other patient, and a failed reminder is
  not recorded, so the next run retries it. Set
  `BOOKING_REMINDERS_USE_LOCAL=1` to run against the fakes; the
  local store is one per process, so a second call in the same
  process sees the first call's recorded reminders (that is what
  makes the local dedupe real). Seed it with
  `BOOKING_REMINDERS_SEED_FILE=seed_bookings.json`, loaded once
  when the store is first built — see `seed.py`.
- `seed.py` — the seed bookings (day 2): ten fictional clinic
  bookings timed relative to a reference `now`, so the seed never
  goes stale — 20h and exactly-24h away (due 24h), 1h and
  exactly-2h away (due 2h), 30h away (too early), cancelled,
  completed and pending (skipped with a reason), in the past and
  missing `start_time` (never listed). `seed_bookings(now)` builds
  them, `seed_store(store, now)` loads them into a store,
  `write_seed_file(path, now)` writes them as JSON for the smoke
  test, and `python seed.py` (or `--dry-run`) prints a table of
  what one scan would do, so the scan can be eyeballed before it
  ever touches GCP. `--now` anchors the seed for repeatable runs.
- `scripts/smoke_test.py` — the local smoke test (day 2): starts
  the real Functions Framework server as a subprocess, seeded from
  the JSON file, calls the HTTP entry point twice over
  `http://127.0.0.1:<port>/`, and compares both summaries with an
  in-process run of the same seed — first scan sends 4, skips 3,
  errors 0; second scan sends 0, skips 7. Exit 0 is a pass; exit 2
  means functions-framework is not installed. No GCP project,
  credentials or network.
- `requirements.txt` — functions-framework pinned to 3.8.2, the
  same version as the 00 and 02 cases; google-cloud-firestore
  2.19.0 and google-cloud-pubsub 2.25.2, the same pins as the 00
  case. Both GCP libraries are imported lazily, so the tests never
  need them installed.
- `tests/test_reminders.py` — 32 tests for the pure rules.
- `tests/test_main.py` — 11 tests for the handler, with the
  in-memory fakes and injected stub clients for the Firestore and
  Pub/Sub surfaces. No GCP credentials, no network.
- `tests/test_seed.py` — 9 tests for the seed: ten bookings with
  unique ids, times relative to `now`, the expected decision for
  every booking, seven listed as upcoming, realistic contact data,
  JSON round-trip, the dry-run table and totals, determinism for a
  fixed `now`, and the `--out` CLI.
- `tests/test_smoke.py` — 8 tests for the end-to-end flow: the
  seeded scan sends each due window once with the payload matching
  the recorded reminder, the second run sends nothing, the
  default local store seeds from file and dedupes across calls,
  bad/missing seed files fail loudly, the real Functions
  Framework server (skipped when it is not installed) returns the
  same summaries over HTTP, and the standalone
  `scripts/smoke_test.py` computes its expected summaries
  (regression test for the `main`-module shadowing bug).
- `.gitignore` — `__pycache__/`, `*.pyc`, `.venv/`, `.pytest_cache/`,
  plus `seed_bookings.json` — the generated seed file goes stale
  within a day, so it is never committed.

## Run it locally

```bash
cd "03 - CloudFunctions-BookingReminders"
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
python -m pytest tests/ -v   # 60 tests, no GCP credentials needed
```

Dry-run the scan against the seed, before anything is served:

```bash
python seed.py
# BookingReminders dry run — seed relative to <now>
# bk-seed-24h ... send 24h, bk-seed-2h ... send 2h, ...
# would send 4, skip 3, errors 0
```

Smoke-test the function under the real Functions Framework:

```bash
python scripts/smoke_test.py
# server up on http://127.0.0.1:<port>/ ...
# scan 1: {'sent': 4, 'skipped': 3, 'errors': 0, ...}
# scan 2: {'sent': 0, 'skipped': 7, 'errors': 0, ...}
# PASS — first scan sent 4 reminders, second scan sent 0 ...
```

The script writes a fresh seed file to a temp file itself; pass
`--seed-file seed_bookings.json` to use your own (write it just
before the run with `python seed.py --out seed_bookings.json`, so
its start times are fresh). Or run the server by hand:

```bash
python seed.py --out seed_bookings.json
BOOKING_REMINDERS_USE_LOCAL=1 BOOKING_REMINDERS_SEED_FILE=seed_bookings.json \
  functions-framework --target send_booking_reminders --port 8080
curl http://127.0.0.1:8080/   # twice: second call sends 0
```

## 5-day plan

- **Day 1 — scaffold:** pure reminder rules, HTTP entry point,
  Firestore + Pub/Sub seams with in-memory fakes, 43 tests, README
  with the plan.
- **Day 2 (this commit) — seed data + local smoke test:** a seed
  bookings file (ten realistic clinic bookings across the windows
  and statuses), a local run under the Functions Framework against
  the fakes, and a `--dry-run`-style summary print so the scan can
  be eyeballed before it ever touches GCP. Suite grows to 60 tests.
- **Day 3 — the sender:** a second function subscribed to
  `booking-reminders` that sends the message (logging sender first,
  SMS/email provider behind a seam), with redelivery safety — the
  reminder document flips `pending` → `sent`, and a redelivered
  Pub/Sub message for an already-`sent` key is a no-op.
- **Day 4 — deploy.sh + Scheduler + IAM:** the deploy script
  (least-privilege runtime service account, Scheduler job every 15
  minutes with an OIDC token, HTTP trigger), `--dry-run` mode and
  tests, same pattern as the ImageResize day 4.
- **Day 5 — cost notes + finish:** cost at clinic volume
  (Scheduler + invocations + Firestore reads/writes + Pub/Sub
  publishes, with the free-tier arithmetic), failure modes
  (missed scan, clock skew, Firestore eventual consistency on the
  dedupe read), and the case is finished.

## 2026-12-11 — Day 1: scaffold

Day 1 is the decision, not the delivery: which bookings are due a
reminder, and which window. The three ideas that carry the rest of
the case are already in place. First, the rules are pure — a
booking dict and a "now" in, a decision out — so all 32 rule tests
run with no credentials and the same code can be reasoned about
without a GCP project in the room. Second, storage and publishing
are seams, not dependencies: the handler only ever calls
`list_upcoming` / `reminder_exists` / `record_reminder` and
`publish`, so the Firestore and Pub/Sub clients are lazy imports
and the tests use fakes plus stubbed-client tests that prove the
real classes work against the stub surface. Third, failure is
per-booking, not per-run: a bad row is skipped with a reason, a
failed publish is counted and retried next run, and nothing in the
scan can fail every other patient's reminder.

Two deliberate choices to revisit, not to hide. The Firestore
query filters status in Python instead of in the query, because a
status + `start_time`-range query needs a composite index
Firestore does not create by itself — at clinic volume (a day's
bookings) the in-memory filter is cheaper than the index setup,
but if the clinic ever books thousands a day the query should
gain the index and filter in Firestore. And the scan has no
catch-up: a missed Scheduler run means a booking whose window
passed unnoticed stays unreminded until its next window (24h →
2h), because "due" is judged against the live clock. Day 5's
failure-modes notes will say so with numbers.

Honest limits: no real GCP project, no Firestore collection, no
Pub/Sub topic, no Scheduler job, no real deploy — the Firestore
and Pub/Sub paths are seams with in-memory fakes plus
stubbed-client tests, not live calls. No message has been sent to
any patient; the sender does not exist yet (day 3). The
functions-framework import in `main.py` degrades to a no-op
decorator when the library is not installed, so tests run without
it — the deployed function always has it (requirements.txt), and
day 2's smoke test will run under the real framework.

## 2026-12-12 — Day 2: seed + local smoke test

Day 2 is the first time the function runs as a server rather than
as a unit under test. The seed is the key decision: ten bookings
timed relative to `now`, not fixed dates, because a fixed seed
would be in the past within a day and the smoke test would quietly
test nothing. Every decision the scan can make is in there — both
windows, both exact boundaries, too-early, cancelled, completed,
pending, in the past, missing `start_time` — so the expected
summary (sent 4, skipped 3, errors 0) is a real assertion about
the rules, not a count of whatever happened to be in the file.

The second decision is the one-per-process local store. The first
version of `_default_store` built a fresh empty `InMemoryStore` on
every call, which meant every HTTP request started from nothing
and the dedupe could never be observed through the server — the
smoke test's second call would have re-sent everything and proved
nothing. Caching the store per process is the honest local analogue
of Firestore: the deployed function persists reminders in a
collection; the local function persists them in the process. The
seed file is loaded once, when that store is first built, and a bad
seed file raises instead of silently scanning empty.

What the smoke test actually proves: the handler, the seed, the
per-process store and the Functions Framework wiring agree — the
server's first scan returns the same summary the in-process scan
computes, and its second scan sends nothing. The standalone script
(`scripts/smoke_test.py`) computes the expected summaries from the
rules rather than hard-coding them, so it checks the server
against the code, not against numbers typed into the script. The
pytest server test does the same check inside the suite and skips
cleanly when functions-framework is not installed.

Honest limits: still no real GCP project, no Firestore collection,
no Pub/Sub topic, no Scheduler job, no real deploy — the smoke
test runs the real framework, but against the in-memory fakes, so
no message has been published to a real topic and no patient has
been contacted. The sender still does not exist (day 3). The seed
patients are fictional; the phone numbers and emails are invented
(`@example.com`, `+61 400 100 0xx`).

## Deploy

Not yet — day 4 adds `deploy.sh`. The intended shape, for the
record: `send-booking-reminders` (gen2, Python 3.12, Sydney
region), HTTP trigger, invoked by a Cloud Scheduler job every 15
minutes with an OIDC token for the runtime service account; the
sender function (day 3) subscribes to the `booking-reminders`
topic. No real project id, topic or collection name is baked in —
`BOOKINGS_COLLECTION`, `REMINDERS_COLLECTION`, `REMINDERS_TOPIC`
and `GCP_PROJECT` all come from the environment.
