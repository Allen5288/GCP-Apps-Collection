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
email) is a second function subscribed to the topic (day 3): it
delivers through a sender seam — a logging sender by default, a
real provider behind an interface — and flips the reminder
document `pending` → `sent` / `failed`, so a redelivered Pub/Sub
message never contacts a patient twice.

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
  reminder keeps the scan fast and lets the sender retry on its own.
  The Firestore reminder document is the dedupe on both sides: the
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
                                        └──> Firestore collection
                                             reminders (dedupe)
Pub/Sub topic ──> Cloud Function (2nd gen, event) deliver_booking_reminder
                       │  already sent/failed? → ack, no-op
                       │  send via sender seam (log / provider)
                       │  transient error → raise, Pub/Sub redelivers
                       │  poison / permanent → mark failed, ack
                       └──> Firestore reminders: pending → sent/failed
```

## Files (day 5 of 5 — cost notes, case finished)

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
- `sender.py` — the delivery logic (day 3), no GCP imports:
  `deliver_reminder` (validate → dedupe on the reminder key → send
  → flip the document `pending` → `sent` / `failed`),
  `handle_pubsub_event` / `decode_pubsub_event` (base64 JSON out of
  the CloudEvent), `format_message` and `channel_for` (`@` →
  email, otherwise SMS), and the `MessageSender` seam:
  `LoggingSender` (the default — logs, sends nothing to anyone)
  and `ProviderSender` (a real SMS/email provider injected behind
  `send_sms` / `send_email`, error names mapped to
  transient/permanent; no provider wired in this case, and
  selecting it unconfigured raises instead of faking success).
  Retry semantics: transient failures raise so Pub/Sub redelivers,
  poison payloads and permanent failures are acked, and the
  reminder key is passed to the provider as its idempotency key.
- `main.py` — the `send_booking_reminders` HTTP entry point, the
  `deliver_booking_reminder` Pub/Sub entry point (thin wiring into
  `sender.py`, in `main.py` because Cloud Functions looks for
  entry points there), and the seams. `BookingStore`
  (`list_upcoming` / `reminder_exists` / `record_reminder`, plus
  the sender's `get_reminder` / `update_reminder`):
  `InMemoryStore` is the fake used by tests and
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
  makes the local dedupe real), and the sender shares that store,
  so locally the same documents flip to `sent`. Seed it with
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
  need them installed. Day 3 adds no dependency: the sender is
  stdlib-only and the provider seam imports no SDK.
- `tests/test_reminders.py` — 32 tests for the pure rules.
- `tests/test_main.py` — 11 tests for the handler, with the
  in-memory fakes and injected stub clients for the Firestore and
  Pub/Sub surfaces. No GCP credentials, no network.
- `tests/test_seed.py` — 9 tests for the seed: ten bookings with
  unique ids, times relative to `now`, the expected decision for
  every booking, seven listed as upcoming, realistic contact data,
  JSON round-trip, the dry-run table and totals, determinism for a
  fixed `now`, and the `--out` CLI.
- `tests/test_sender.py` — 26 tests for the sender: delivery flips
  `pending` → `sent` with channel/provider/message ids recorded,
  redelivery of a `sent` or `failed` key is a no-op, a missing
  document (message beat the scan's record) is recorded then sent,
  transient failures raise for redelivery and count attempts,
  permanent failures mark `failed` and ack, eight poison payloads
  are dropped, a failed mark-sent propagates, the provider seam
  routes by channel and maps errors, malformed Pub/Sub events are
  acked, and scan → publish → deliver works end to end. No GCP
  credentials, no network, nobody contacted.
- `tests/test_smoke.py` — 8 tests for the end-to-end flow: the
  seeded scan sends each due window once with the payload matching
  the recorded reminder, the second run sends nothing, the
  default local store seeds from file and dedupes across calls,
  bad/missing seed files fail loudly, the real Functions
  Framework server (skipped when it is not installed) returns the
  same summaries over HTTP, and the standalone
  `scripts/smoke_test.py` computes its expected summaries
  (regression test for the `main`-module shadowing bug).
- `cost_estimate.py` — the day 5 estimator, stdlib-only: exact
  monthly volumes from the architecture (96 scans/day, two
  windows, two dedupe gets per listed booking per scan) times
  caller-supplied rates and free allowances. Every default rate
  is an assumption to verify, execution seconds are assumed not
  measured, and vCPU-time is excluded — see the day 5 section.
  `python cost_estimate.py --bookings-per-day 200` prints a report.
- `tests/test_cost_estimate.py` — 16 tests pinning the volume
  arithmetic: the scan floor, the 288-reads-per-booking rescan
  cost, late bookings scanned fewer times, reads spilling past
  the assumed free quota first, retries, and invalid inputs.
- `.gitignore` — `__pycache__/`, `*.pyc`, `.venv/`, `.pytest_cache/`,
  plus `seed_bookings.json` — the generated seed file goes stale
  within a day, so it is never committed.

## Run it locally

```bash
cd "03 - CloudFunctions-BookingReminders"
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
python -m pytest tests/ -v   # 108 tests, no GCP credentials needed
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
- **Day 2 — seed data + local smoke test:** a seed
  bookings file (ten realistic clinic bookings across the windows
  and statuses), a local run under the Functions Framework against
  the fakes, and a `--dry-run`-style summary print so the scan can
  be eyeballed before it ever touches GCP. Suite grows to 60 tests.
- **Day 3 — the sender:** a second function
  subscribed to `booking-reminders` that sends the message
  (logging sender first, SMS/email provider behind a seam), with
  redelivery safety — the reminder document flips `pending` →
  `sent` / `failed`, a redelivered Pub/Sub message for an
  already-finished key is a no-op, transient failures raise so
  Pub/Sub redelivers, and poison is acked. Suite grows to 86
  tests.
- **Day 4 — deploy.sh + Scheduler + IAM:** the deploy
  script (least-privilege runtime service account, Scheduler job
  every 15 minutes with an OIDC token, authenticated HTTP trigger,
  sender `--retry`), `--dry-run` mode and tests, same pattern as
  the ImageResize day 4. Suite grows to 92 tests.
- **Day 5 (this commit) — cost notes + finish:** cost at clinic
  volume (Scheduler + invocations + Firestore reads/writes +
  Pub/Sub publishes, with the free-tier arithmetic and a tested
  estimator), failure modes (missed scan, clock skew, concurrent
  scans racing the dedupe read), and the case is finished.
  Suite grows to 108 tests.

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

## 2026-12-13 — Day 3: the sender

Day 3 is delivery, and delivery is where at-least-once messaging
bites. Pub/Sub will redeliver: a slow ack, a crash after sending,
a deploy mid-flight. So the sender is built around the reminder
key the scan already recorded — `<bookingId>__<window>` is the
Firestore document id, the payload's dedupe key, and now also the
idempotency key handed to the provider. A redelivery whose
document already says `sent` or `failed` acks without contacting
the patient again, which is the whole point: the clinic's worst
outcome is not a late reminder, it is two texts saying the same
thing, or a "see you soon" for an appointment already dealt with.

The retry split is the second decision. Transient failures — a
provider 503, Firestore unavailable while marking `sent` — raise
out of the event function, because returning normally would ack
the message and lose the reminder; raising is how you ask Pub/Sub
to redeliver. Poison is the opposite: a payload whose reminder
key disagrees with its own booking and window, an unparseable
time, nobody to send to — redelivering that a hundred times
changes nothing, so it is logged and acked. Permanent send
failures (a bad number) sit with poison: mark the document
`failed` with the reason, ack, and let a human look at the audit
trail. Attempts are counted on the document either way.

Two honest edges. The scan publishes before it records, so the
message can arrive before the reminder document exists; the
sender records the payload itself in that case (payload and
document are the same dict by construction), rather than failing
a good reminder over a race. And if the send succeeds but marking
`sent` fails, the redelivery sends again — no ordering of two
systems closes that gap, which is exactly why the provider seam
takes an idempotency key: a real provider that honours it makes
the resend a no-op on their side too.

Honest limits: the default sender only logs. There is no SMS or
email provider account, no credentials, and no patient has been
contacted; `ProviderSender` is the interface and the error
mapping, tested against a fake provider, and selecting it with
nothing wired raises `SenderNotConfigured` (transient, so the
message is kept for redelivery) instead of pretending a log line
was a text. Still no real GCP project, topic subscription,
Scheduler job or deploy — the event shape is tested with a fake
CloudEvent matching the Functions Framework contract, not a live
delivery. That wiring is day 4.

## 2026-12-14 — Day 4: deploy.sh + Scheduler + IAM

Day 4 is the wiring that makes the previous three days a system:
one script deploys both functions from this directory, creates the
topic and the runtime service account if missing, and creates (or
updates) the Cloud Scheduler job that calls the scan every 15
minutes. Three decisions carry it. First, the HTTP scan is not
public — `--no-allow-unauthenticated`, and the only invoker granted
is the runtime service account, which is the identity Scheduler
presents via OIDC. A reminder scan anyone can trigger is a spam
button with a URL. Second, the sender deploys with `--retry`:
day 3's sender raises on transient failures precisely so Pub/Sub
redelivers, and without `--retry` that raise only logs — the code
and the deploy flag are two halves of the same decision. Third,
IAM stays least-privilege and stated in the script rather than
left to gcloud side effects: `roles/datastore.user` (Firestore has
no per-collection IAM for server clients, so this is the narrowest
predefined document read/write role), `roles/pubsub.publisher` on
the one topic rather than the project, and `roles/run.invoker` for
the Scheduler identity. No Owner, no Editor, no `allUsers`.

`--dry-run` prints every gcloud command and runs none, and
`tests/test_deploy.py` asserts on that output: authenticated scan,
sender `--retry`, 15-minute Sydney schedule with OIDC, and the
absence of broad roles. The script does not enable APIs or create
the Firestore database — preflight fails naming the missing API
instead of failing mid-deploy.

Honest limits: the script has not been run against a real GCP
project — no topic, Scheduler job, or function exists yet, and the
OIDC audience/URL shape is asserted from the documented gen2 form,
not from a live deploy. The sender stays on the logging default;
`REMINDER_SENDER` is deliberately not set by the script.

## 2026-12-15 — Day 5: cost notes + failure modes + case finished

### What it costs at clinic volume (assumptions — verify pricing)

Nothing here is a measured bill. `deploy.sh` has not been run
against a real project, so there is no deployed function, no
execution-time metric and no invoice to calibrate against. What
can be stated exactly is the *volume* each meter sees, because
that follows from the architecture; the prices multiplied into
those volumes are assumptions to verify against current Google
Cloud pricing for `australia-southeast1` (Sydney, a Tier 2
region) before quoting anyone. `cost_estimate.py` does this
arithmetic with the rates and free allowances as replaceable
inputs, and its tests pin the volumes.

Assumed inputs: 30-day month; every booking confirmed, made at
least 24 hours ahead, and reminded in both windows; 256Mi
functions (the `deploy.sh` default) running an assumed 1 s per
scan and 0.5 s per sender delivery (not measured); ~1 KiB
Pub/Sub payloads; no retries. Assumed rates/free allowances, all
to verify: function requests $0.40/million after 2M free,
memory-time $0.0000025/GiB-second after 360,000 GiB-seconds
free, Firestore reads $0.03/100k after 50,000/day free, writes
$0.09/100k after 20,000/day free, Pub/Sub ~$40/TiB after
10 GiB free, Scheduler $0.10/job-month after 3 jobs free.
vCPU-time is excluded — the vCPU allocated to a 256Mi gen2
function is platform-set — so totals understate slightly; at
these volumes it cannot change the conclusion. SMS/email
provider charges are also excluded: no provider is wired, and
per-message provider pricing would dwarf everything below.

The volume story has one surprise. The scan floor is set by the
clock, not the clinic: Scheduler fires 96 times a day, 2,880
scans a month, even with zero bookings. But the meter that
actually moves is Firestore reads. A booking enters the scan's
24-hour query window a day before it starts and is re-read on
every scan until it starts — up to 96 list reads — and
`run_reminders` also does two `reminder_exists` document gets
(one per window) for every listed booking on every scan. One
booking therefore costs up to 96 × (1 + 2) = 288 reads before
its appointment, plus one sender get per reminder. Invocations
are trivial by comparison.

| Bookings/day | Reminders/mo | Function requests | GiB-seconds | Firestore reads | Writes | Assumed cost |
| --- | --- | --- | --- | --- | --- | --- |
| 10 | 600 | 3,480 | 795 | 87,000 | 1,200 | $0 (inside assumed free tier) |
| 40 | 2,400 | 5,280 | 1,020 | 348,000 | 4,800 | $0 |
| 200 | 12,000 | 14,880 | 2,220 | 1,740,000 | 24,000 | ~$0.07/mo |
| 1,000 | 60,000 | 62,880 | 8,220 | 8,700,000 | 120,000 | ~$2.16/mo |

(Produced with `python cost_estimate.py --bookings-per-day N`;
Pub/Sub volume is 0.002 GiB/month at 40 bookings/day, nowhere
near its assumed free allowance, and one Scheduler job sits
inside its assumed free three.)

So at single-clinic volume the GCP side is $0 under the assumed
free allowances, and reads are the first meter to spill — at
200 bookings/day they pass the assumed 50,000/day quota while
requests and memory-time are still two orders of magnitude
inside theirs. Two honest caveats on the free-tier arithmetic:
Firestore's quota is daily, so a clinic whose bookings cluster
(quiet Sundays, brutal Mondays) can spill on a busy day while
the monthly total looks safe; and the 288-reads figure is an
upper bound — a booking made 3 hours ahead is only scanned
~12 times. `cost_estimate.py --scans-per-booking` models that.

If reads ever mattered, the levers in order: check
`reminder_exists` only for the window that is actually due
instead of both windows on every scan (removes two-thirds of
the reads); store a `next_reminder_at` on the booking and query
only bookings whose next reminder is due (removes the rescan
almost entirely, at the cost of keeping that field correct on
every booking write and a composite index); or scan less often
(30 minutes halves reads and doubles worst-case reminder
lateness). None is worth doing at clinic volume — the current
shape keeps the rule in one pure function — but the first is a
small, safe change the day a second clinic joins.

### Failure modes, stated plainly

- **Missed scan.** There is no catch-up queue; "due" is judged
  against the live clock. A Scheduler/function outage that
  covers the 24h window still leaves the 2h reminder, which is
  the safety net working as designed. An outage covering the
  whole 2h window up to the appointment start loses that
  reminder entirely — a booking starting now is deliberately
  not due, so nothing sends late. The 15-minute cadence bounds
  ordinary lateness to 15 minutes; it does not bound an outage.
- **Clock skew and timezones.** The scan trusts the function's
  UTC clock and each booking's stored `start_time`. A naive
  timestamp (no offset) is read as UTC by `parse_time`, so a
  booking written as Sydney local time without an offset would
  be reminded 10–11 hours early or late depending on direction.
  The contract is: store ISO 8601 with an offset. Nothing in
  this case validates that the booking writer honours it.
- **Concurrent scans racing the dedupe read.** The dedupe is
  check-then-publish-then-record, which is not atomic. Two
  overlapping scans (a Scheduler retry while a slow scan is
  still running) can both see "not sent" and both publish. The
  sender then dedupes on the reminder document, and the
  provider seam passes the reminder key as its idempotency key,
  so the patient still gets one message — but only if the
  provider honours idempotency keys, and two concurrent sender
  deliveries of the same key can still both send before either
  marks `sent`. At 96 scans a day with sub-second scans this
  window is tiny; it is not zero, and a transactional
  create-if-absent on the reminder document is the fix if it
  ever matters.
- **Publish succeeds, record fails.** The scan counts an error
  and the next scan republishes; the sender records the payload
  itself if the document is missing, so the reminder is not
  lost — the ordering favours a possible duplicate (deduped
  downstream) over a silent loss.
- **The sender still only logs.** `REMINDER_SENDER` is unset by
  `deploy.sh` and no provider account exists behind this case,
  so a real deploy today would scan, publish, "deliver" to a log
  line and mark reminders `sent` without contacting anyone.
  Wiring a provider — and paying its per-message price, the
  real cost of this system — is the step between this case and
  a clinic using it.

### Case finished

Five commits: pure rules and seams, seed + local smoke test,
the redelivery-safe sender, `deploy.sh` with authenticated
Scheduler trigger and least-privilege IAM, and these cost notes
with a tested estimator. The suite is 108 tests (107 passing
plus the Functions Framework server test, which skips when the
framework is not installed). Honest limits, unchanged from day
4: the deploy script has not been run against a real GCP
project — no function, topic, Scheduler job or Firestore
collection exists yet, execution seconds and prices above are
assumptions to verify, and no patient has been contacted.

## Deploy

```bash
PROJECT_ID=my-gcp-project ./deploy.sh --dry-run   # print, run nothing
PROJECT_ID=my-gcp-project ./deploy.sh             # deploy for real
```

Two gen2 Python 3.12 functions in `australia-southeast1` (Sydney):
`send-booking-reminders` (HTTP, authenticated, Scheduler every 15
minutes with OIDC) and `deliver-booking-reminder` (Pub/Sub topic
`booking-reminders`, `--retry`). Enable Cloud Functions, Cloud Run,
Cloud Scheduler, Pub/Sub, Eventarc, Cloud Build and Firestore
first, and create Firestore in Native mode in the same region. No
real project id is baked in; `GCP_PROJECT` and `REMINDERS_TOPIC`
are set from the script's environment.
