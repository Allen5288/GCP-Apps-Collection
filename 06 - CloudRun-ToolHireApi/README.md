# 06 - CloudRun-ToolHireApi

Hire desk for a community tool library, on Cloud Run + Firestore.
The library lends drills, ladders and garden gear to members for a
few days at a time; the desk needs to know what is on the shelf,
who has what, and what is overdue — without a spreadsheet that two
volunteers edit at once. Day 1 builds the core: catalogue, checkout,
return, and overdue/late-fee figures derived from the hire records
on every read. Day 2 adds reservations: book a tool ahead for a
date range, with overlap checks against active hires and existing
reservations. Day 3 makes checkout, return and reservation
transactional, so the same tool cannot go to two members at once
when two desks act at the same instant. Day 4 adds the deploy
wiring — Dockerfile, `deploy.sh` and fail-fast env config — so
the service could go to Cloud Run in Sydney, scale-to-zero and
private by default. It has not: nothing is deployed. Day 5
closes the case with a tested cost estimator and failure modes:
at library volume the money is Firestore reads from streaming
whole collections, not Cloud Run compute.

## Status: finished, 5/5

Nothing is deployed. No image has been built, no Cloud Run service
exists, and no Firestore collection has been created; `deploy.sh`
has only ever run in `--dry-run`, which prints the gcloud commands
and executes none. The code runs locally against an in-memory
store and is tested that way (92 tests, including threaded races,
a fake-Firestore retry, config validation, dry-run deploy
assertions and the day-5 cost estimator); the Firestore store is
code-only, with the client imported lazily so tests need no GCP
libraries or credentials. Day 5 adds no API behaviour: it models
what the existing request paths would cost and names how they
fail, so the case closes with its limits stated, not hidden.

## Files (days 1-5)

- `hire.py` — pure rules, no GCP imports: tool/hire/reservation
  validation, deterministic ids, half-open window overlap, and
  availability, overdue, late fee and reservation status all
  derived from the records on every read (never stored flags, so
  the shelf list cannot disagree with who actually has the tool).
  Day 3 adds `hire_version` on the tool document plus its bump
  helper — the transaction contention anchor, stripped from API
  payloads so it never becomes a stored availability flag.
- `main.py` — stdlib-only HTTP layer, same pattern as the earlier
  cases. `handle_request(method, path, body, store)` is the whole
  API surface, so tests need no server or credentials. Storage is
  a seam over three collections (`tools`, `hires`, `reservations`,
  prefixed
  `toolhire_` when deployed): `InMemoryStore` for tests/local,
  `FirestoreStore` for the real collections. Day 3 runs every
  mutating request inside `store.transact(...)`: locally a lock
  plus rollback, in Firestore a real transaction with buffered
  writes (all reads before all writes) anchored on the
  `hire_version` bump. Day 4 chooses the store from validated
  config (`default_store(config)`), cached process-wide.
- `config.py` — day-4 fail-fast env validation, pure and
  GCP-free: `PORT`, `TOOLHIRE_USE_LOCAL` (only `1`/`true` or
  `0`/`false`/unset — a typo like `yes` stops startup naming the
  variable), `TOOLHIRE_COLLECTION_PREFIX` (default `toolhire_`,
  also when empty, never the bare generic names) and
  `GCP_PROJECT` (optional, validated when set). This removes the
  days 1-3 silent fall-back where a missing `GCP_PROJECT` quietly
  meant the in-memory store.
- `Dockerfile` / `.dockerignore` — slim `python:3.12-slim`,
  dependencies layer first, only `config.py`, `main.py` and
  `hire.py` copied (tests stay out), non-root `appuser`, listens
  on `$PORT`. Not built yet.
- `deploy.sh` — day-4 deploy wiring, NOT RUN against a real
  project (see Deploy below).
- `cost_estimate.py` — day-5 monthly cost estimator, stdlib only
  and GCP-free: exact read/write volume per request path from
  `main.py`, Cloud Run compute as an upper bound at the
  `deploy.sh` sizing (1 CPU / 256Mi, scale-to-zero), multiplied
  by caller-supplied rates. Every default rate and free
  allowance is a labelled assumption to verify, not a quote and
  not a bill (see Cost below). Not copied into the image; it is
  a planning tool, run from the repo.
- `requirements.txt` — one pinned dependency
  (`google-cloud-firestore==2.19.0`, same as the earlier cases),
  imported lazily.
- `tests/` — pure-rule tests and API tests through
  `handle_request`, day-3 transaction tests (threaded
  checkout/reservation races, return-vs-checkout race, version
  bump bookkeeping, rollback, fake-Firestore retry), and day-4
  config + deploy tests (every config branch; `deploy.sh
  --dry-run` output asserted, including a trap `gcloud` proving
  dry-run executes nothing), and day-5 cost tests (volume
  arithmetic for one of each request, retained-history growth,
  caller-supplied rates): 92 in total.

## API (days 1-5, unchanged on days 4-5)

- `GET /health` — `{"status": "ok", "service": "tool-hire-api"}`
- `POST /tools` — `{name, category, daily_rate_cents?,
  deposit_cents?}`. Money is integer cents; rates are the
  library's own figures, supplied per tool. Adding the same
  name+category twice returns the existing tool (200) instead of
  a duplicate.
- `GET /tools` — catalogue in category/name order, each tool with
  derived `status` (`available` / `on_hire`), `current_hire_id`,
  `due_at` and `overdue`. Optional `?status=available|on_hire`.
- `GET /tools/{id}` — one tool with its derived status.
- `POST /hires` — `{tool_id, member_name, member_contact?,
  due_at}`. `due_at` must be ISO 8601 with a timezone offset, in
  the future and within 28 days. A tool already on hire is a clean
  409. The hire id is deterministic (tool + member + due instant),
  so a retried checkout returns the existing hire (200) instead of
  hiring the tool twice. A checkout whose window overlaps someone
  else's reservation is a 409 — a walk-in cannot steal a booked
  tool; the reserver picking up (early is fine) fulfils their
  reservation with this hire.
- `GET /hires` — hires in due order with derived `status`
  (`active` / `overdue` / `returned`), `late_days` and
  `late_fee_cents` (started days past due × the tool's daily
  rate). Optional `?status=active|overdue|returned` — the overdue
  list is the desk's morning chase-up list.
- `POST /hires/{id}/return` — marks the tool back (optional
  `returned_at`, defaults to now; cannot be before checkout).
  Idempotent: returning twice returns the first return, late fee
  included, and the tool is immediately hireable again.

- `POST /reservations` — `{tool_id, member_name, member_contact?,
  starts_at, ends_at}`. The window is half-open
  `[starts_at, ends_at)`: back-to-back bookings (one ends 09:00,
  the next starts 09:00) do not clash. At most 28 days long,
  starting within 90 days, timezone offsets required. Overlap
  with an existing reservation, or with an active hire's window
  up to its due instant, is a clean 409; a reservation starting
  at/after the due instant is fine while the tool is still out,
  but a hire already overdue blocks every later window until it
  is returned, because the return time is unknown. Deterministic
  id (tool + member + window), so a retry returns the existing
  reservation (200), and re-booking after cancelling revives it.
- `GET /reservations` — in start order with derived `status`
  (`upcoming` / `current` / `expired` / `cancelled` /
  `fulfilled`); optional `?tool_id=` and `?status=` filters.
- `GET /reservations/{id}` — one reservation with derived status.
- `POST /reservations/{id}/cancel` — idempotent; cancelling frees
  the window at once. A fulfilled or already-ended reservation
  cannot be cancelled (409).

Every mutating endpoint above runs in one transaction anchored
on the tool document: the overlap check, the write and the
`hire_version` bump commit together or not at all, so a racing
second desk re-decides on fresh data and gets a clean 409 (or
the idempotent 200 for its own retry). Requests that change
nothing — retries, conflicts, idempotent return/cancel — do not
bump the version, so they add no contention.

## Run locally

```bash
TOOLHIRE_USE_LOCAL=1 python3 main.py   # $PORT (default 8080), in-memory
python3 -m pytest tests/ -q
python3 cost_estimate.py               # library / grown / large scenarios
```

Local runs now say so explicitly: without `TOOLHIRE_USE_LOCAL=1`
the Firestore store is selected (collections prefixed `toolhire_`,
override with `TOOLHIRE_COLLECTION_PREFIX`; `GCP_PROJECT` names
the project or the client library discovers it). A mistyped value
for any of these stops startup with a named `config error:` and
exit 1, instead of silently serving from the wrong store. The
Firestore path is still untested against a real project.

## Deploy (day 4 wiring — NOT RUN)

```bash
PROJECT_ID=my-gcp-project bash deploy.sh --dry-run   # prints, runs nothing
PROJECT_ID=my-gcp-project bash deploy.sh             # the real thing
```

`deploy.sh` builds the Dockerfile via Cloud Build (`--source .`)
and deploys `tool-hire-api` to Cloud Run in Sydney
(`australia-southeast1`): `--min-instances 0` scale-to-zero,
`--max-instances 5`, 256Mi / 1 CPU, concurrency 10, 30s timeout,
env `GCP_PROJECT` + `TOOLHIRE_COLLECTION_PREFIX=toolhire_`, and
`TOOLHIRE_USE_LOCAL` deliberately never set, so a deployed
service cannot quietly run in-memory. It creates the runtime
service account `tool-hire-api-runner` if missing and grants it
exactly one role, `roles/datastore.user` — Firestore document
read/write, nothing broader (Firestore has no per-collection IAM,
so that is the narrowest predefined fit). The service is private
by default (`--no-allow-unauthenticated`): the API has no
app-level auth and hire/reservation listings carry member names
and contacts, so only identities granted `roles/run.invoker` can
call it; `ALLOW_UNAUTHENTICATED=1` flips that for a demo, with a
warning. Bad config (missing/invalid `PROJECT_ID`, region,
prefix, instance counts) fails before any command is printed or
run. The script does not enable APIs or create the Firestore
database — enable Cloud Run, Cloud Build, Artifact Registry and
Firestore first, with Firestore in Native mode in the same
region; a non-dry-run preflights those APIs and names any that
are missing. No real project id or secret is baked in.

## Cost (day 5 — modelled, not billed)

`cost_estimate.py` counts the Firestore reads and writes each
request path in `main.py` actually makes, then applies assumed
rates. Nothing is deployed, so there is no bill to compare
against and no measured request duration; treat every dollar
figure as "under these stated assumptions", never as a quote.

Assumed rates and free allowances (USD, December 2026, following
the earlier cases in this collection — verify against current
`australia-southeast1` pricing before quoting anyone): Cloud Run
$0.40 per million requests, $0.000024 per vCPU-second,
$0.0000025 per GiB-second, with 2M requests, 180k vCPU-seconds
and 360k GiB-seconds free per month; Firestore $0.03 per 100k
reads and $0.09 per 100k writes, with 50k reads/day and 20k
writes/day free. Compute is an upper bound (requests × an
assumed 0.2 s at 1 CPU / 256Mi, no concurrency sharing;
`--min-instances 0` means idle time costs nothing). Egress,
Artifact Registry storage and Cloud Build minutes are excluded.

Where the reads go, per request (`T`/`H`/`R` = documents in the
tools/hires/reservations collections, history included, because
listing streams whole collections and status is derived in
Python):

| Request | Reads | Writes |
|---|---|---|
| `GET /tools` (catalogue) | `T + H + R` | 0 |
| `POST /hires` (checkout) | `2 + H + R` | 2 (3 if it fulfils a reservation) |
| `POST /reservations` | `2 + H + R` | 2 |
| `GET /tools/{id}` | `1 + H + R` | 0 |
| `GET /hires` (overdue list) | `T + H` | 0 |
| `GET /reservations` | `R` | 0 |
| Return / cancel reservation | 2 | 2 |
| Create tool (new) | 1 | 1 |

Three scenarios, same estimator (`python3 cost_estimate.py
--scenario library|grown|large`):

| Scenario | Traffic | Docs `T/H/R` (avg) | Reads/day | Writes/day | Assumed cost |
|---|---|---|---|---|---|
| One library | 137.5 req/day: 20 checkouts, 18 returns, 8 reservations, 40 catalogue views | 250/300/120 | 55,669.5 | 98.5 | **$0.0510/month** |
| Same library, ~5 months later | identical | 300/3,300/1,320 | 464,269.5 | 98.5 | **$3.7284/month** |
| Five branches, shared collections | 5× traffic | 1,250/1,500/600 | 1,389,547.5 | 492.5 | **$12.0559/month** |

The finding is the shape, not the cents. Firestore reads bind
first and it is not close: even the single library is already at
111% of the assumed 50k reads/day free quota, while writes use
0.5% of theirs and Cloud Run uses 0.2% of its free requests and
0.5% of its free vCPU-seconds — scale-to-zero compute is
effectively free at this volume, and every billable cent above
is reads. The catalogue view alone is 48% of the library's
reads (40 views/day × 670 documents), because deriving each
tool's status streams every hire and reservation ever recorded.
And because nothing is ever deleted, the same library at the
same traffic costs ~73× more five months later on retained
history alone. A return, by contrast, costs 2 reads however
large history grows — it streams nothing.

Fix order, if this ever runs for real: (1) scope the overlap
checks to the one tool (`where tool_id == ...` queries with
indexes) so checkout/reserve/detail stop reading every other
tool's history; (2) give the catalogue and overdue list an
active-only view (query unreturned hires, or archive returned
hires and finished reservations out of the hot collections —
which also answers the member-contact retention question
below); (3) only then look at caching the catalogue. Until (1)
and (2) land, do not point five branches at one set of
collections, and set a budget alert before the first deploy:
the estimator's free-tier maths assumes usage spread evenly
across days, so a weekend-only library spills over the daily
read quota sooner than the monthly average suggests.

## Failure modes (day 5)

- **Firestore unavailable or a transaction that keeps aborting:**
  the mutation does not half-apply — writes are buffered and
  flushed inside one transaction anchored on the tool's
  `hire_version` bump, so a rival desk re-decides on fresh data
  and gets a clean 409, and a retried checkout/reservation is
  idempotent by deterministic id. But there is no app-level
  retry, queue or JSON 500 handler: a store error outside
  contention propagates and the request simply fails, and the
  desk's fallback is paper. One very popular tool serialises
  every checkout/reserve/cancel on its document, so heavy
  simultaneous demand for that tool means Firestore retries and
  latency, not double-hires.
- **Cold start:** `--min-instances 0` is why idle compute is
  free, and the first request after a quiet spell pays for it
  in latency. Not measured (nothing deployed); if the desk
  finds it painful, `--min-instances 1` trades a small always-on
  cost for it — a deliberate choice, not a default.
- **Wrong store, quietly:** day 4 closed the silent in-memory
  fall-back, but `TOOLHIRE_COLLECTION_PREFIX` is still a sharp
  edge: change it and the service points at empty collections
  and looks like a brand-new library, with the real data
  orphaned under the old prefix. Treat the prefix as part of
  the data, and check the catalogue count after any deploy.
- **Identity is a name:** reservation fulfilment matches on
  member name (case-insensitive) because there are no member
  accounts. Two members with the same name, or a typo at
  booking time, can fulfil or block the wrong reservation.
  Member accounts/auth come before a real library, along with
  the app-level auth the private-by-default deploy currently
  substitutes for.
- **Late returns strand reservations:** a booking made for
  after a hire's due instant stands even if that hire runs
  late, and an overdue hire blocks every later reservation
  window until it is back. No reminder is sent to either
  member; the overdue list is the chase-up mechanism, and a
  human has to work it.
- **No backup, export or retention policy** is wired in
  `deploy.sh`, and hire/reservation documents carry member
  names and contacts forever. Before real members: scheduled
  Firestore export, a retention/archival rule for returned
  hires (which the cost model wants anyway), and a restore
  that has actually been tried.
- **Deploy itself is unproven:** image never built, `deploy.sh`
  dry-run only, Firestore path proven only against a fake
  client. First real deploy may surface API-enablement, quota
  or Firestore-location issues the dry run cannot, and the
  first real bill will differ from the estimator until its
  assumed rates, free allowances and 0.2 s request time are
  checked against reality.


## Honest limits (day 5, case close)

- The transaction serialises changes per tool on its document:
  right at library volume, but a single very popular tool would
  see Firestore retries under heavy simultaneous demand. The
  Firestore path is proven only against a fake client that mimics
  the retry contract, not a real project.
- No authentication: anyone who can reach the service can hire and
  return tools, and listings carry member names/contacts. Day 4
  keeps the deployed service private by default, but app-level
  auth comes before a real library, as with the earlier cases.
- The deploy wiring is unproven end to end: the image has not
  been built, `deploy.sh` has only run in `--dry-run` (asserted
  by tests), and no Cloud Run service or Firestore collection
  exists. First real deploy may still surface project-side issues
  (APIs, quotas, Firestore location) the dry run cannot.
- Listing streams whole collections to derive status, so reads
  follow retained history — modelled on day 5 above: reads bind
  first, the catalogue view is the expensive request, and
  per-tool queries plus archiving come before any multi-branch
  use. The estimator is only as good as its labelled
  assumptions; no rate, free allowance or request duration in
  it has been verified against a real project or bill.
- A reservation made before a hire's due instant, for after it,
  stands even if that hire later runs late: the desk chases the
  late return rather than the system silently cancelling the
  booking. No reminder is sent to either member yet.
- Deposits are recorded per tool but no payment is taken or held;
  late fees are figures for the desk, not charges.

## Plan (5 days)

- Day 1 (done, PR #33): catalogue, checkout/return, derived
  availability/overdue/late fee, idempotent ids, tests.
- Day 2 (done, PR #34): reservations — book a tool ahead for a date
  range, with overlap checks against active hires and existing
  reservations.
- Day 3 (done, PR #35): transactional checkout/return/reservation
  so the same tool cannot go to two members at once (version bump
  on the tool document, the pattern from the class booking case).
- Day 4 (done, PR #37): deploy wiring — Dockerfile, `deploy.sh`
  (Sydney, scale-to-zero, private by default, least-privilege
  runtime account, `--dry-run`), fail-fast env config. NOT RUN
  against a real project; dry-run only.
- Day 5 (this commit): cost notes with a tested estimator at
  library volume, failure modes, case finished.

## 2026-12-26 — day 1: hire desk core

New case after ClassBookingApi finished (PR #32). Catalogue,
checkout and return with derived status: a tool's availability is
computed from its hire records on every read, never stored, so
the shelf list and the hire ledger cannot drift apart. Overdue
and late fee are derived the same way, which makes the morning
chase-up list just `GET /hires?status=overdue`. 22 tests pass
locally against the in-memory store; nothing deployed.

## 2026-12-27 — day 2: reservations

Members can now book a tool ahead instead of hoping it is on the
shelf. Windows are half-open, so back-to-back bookings share the
boundary instant without clashing, and the overlap rule reuses the
day-1 derived picture rather than adding a stored calendar: an
active hire blocks up to its due instant, an overdue hire blocks
everything until it comes back, and cancelled or fulfilled
reservations block nothing. Checkout respects bookings too — a
walk-in cannot take a tool through someone else's window, while
the reserver picking up fulfils the reservation. Reservation
status is derived on read like everything else; only the cancel
and fulfil events are stored. 38 tests pass locally against the
in-memory store; nothing deployed.

## 2026-12-28 — day 3: transactional checkout

The day-1/2 race is closed: checkout, return, reservation and
cancel now run inside one transaction per request, anchored on a
`hire_version` bump on the tool document — the same pattern the
class booking case used for its last spot. A query read alone
would not notice a rival's brand-new hire document, but both
rivals write the tool document, so Firestore aborts and retries
one of them and it re-decides on fresh data, usually as a clean
409; locally a lock plus rollback gives the same guarantee.
Availability stays derived from the hire records — the version is
only a contention anchor and is stripped from API payloads.
45 tests pass locally (38 existing + 7 new: threaded races, a
return-vs-checkout race, version bookkeeping, rollback and a
fake-Firestore retry); nothing deployed.

## 2026-12-29 — day 4: deploy wiring

The service can now be deployed, on paper: a slim Dockerfile
(non-root, tests excluded, `$PORT`-aware), a `deploy.sh` that
deploys to Cloud Run in Sydney scale-to-zero and private by
default with a runtime account holding only
`roles/datastore.user`, and `config.py` validating every env var
at startup. The important change is the failure mode: days 1-3
silently fell back to the in-memory store when `GCP_PROJECT` was
missing, which on Cloud Run would mean hires vanishing on
scale-to-zero while `/health` stayed green; now local mode must
be asked for explicitly (`TOOLHIRE_USE_LOCAL=1`), a typo stops
the container naming the variable, and `deploy.sh` never sets
that variable at all. 81 tests pass locally (45 existing + 36
new config/deploy tests, including a trap `gcloud` proving
`--dry-run` executes nothing); `bash -n deploy.sh` passes and a
local `TOOLHIRE_USE_LOCAL=1` run answers `/health`. Nothing is
deployed and no image has been built.

## 2026-12-30 — day 5: cost notes and failure modes (case finished)

The case closes by pricing what days 1-4 built.
`cost_estimate.py` counts reads and writes per request path
exactly as `main.py` makes them — catalogue `T + H + R`,
checkout and reserve `2 + H + R`, return just 2 — and applies
labelled assumed rates and free allowances, because nothing is
deployed and there is no bill to measure. One library at
137.5 requests/day models at $0.0510/month, and every billable
cent is Firestore reads: whole-collection streams already put
it at 111% of the assumed daily read quota while writes and
scale-to-zero Cloud Run sit under 1% of theirs. The same
library five months later, same traffic, models at
$3.7284/month on retained history alone, and five branches
sharing collections at $12.0559/month — so the fix order is
per-tool queries, then an active-only/archive view for the
catalogue and overdue list, before any real or multi-branch
use. Failure modes are written down with it: transaction
aborts re-decide rather than double-hire but store errors fail
the request outright, cold starts are the price of
scale-to-zero, a changed collection prefix looks like an empty
library, member identity is only a name, and there is no
backup, retention policy or app-level auth yet. 92 tests pass
locally (81 existing + 11 new cost tests); no API behaviour
changed, nothing deployed, and the deploy path remains
dry-run-only. Case finished, 5/5.
