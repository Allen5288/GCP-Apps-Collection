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
private by default. It has not: nothing is deployed.

## Status: in progress, 4/5

Nothing is deployed. No image has been built, no Cloud Run service
exists, and no Firestore collection has been created; `deploy.sh`
has only ever run in `--dry-run`, which prints the gcloud commands
and executes none. The code runs locally against an in-memory
store and is tested that way (81 tests, including threaded races,
a fake-Firestore retry, config validation and dry-run deploy
assertions); the Firestore store is code-only, with the client
imported lazily so tests need no GCP libraries or credentials.

## Files (days 1-4)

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
- `requirements.txt` — one pinned dependency
  (`google-cloud-firestore==2.19.0`, same as the earlier cases),
  imported lazily.
- `tests/` — pure-rule tests and API tests through
  `handle_request`, day-3 transaction tests (threaded
  checkout/reservation races, return-vs-checkout race, version
  bump bookkeeping, rollback, fake-Firestore retry), and day-4
  config + deploy tests (every config branch; `deploy.sh
  --dry-run` output asserted, including a trap `gcloud` proving
  dry-run executes nothing): 81 in total.

## API (days 1-4, unchanged on day 4)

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

## Honest limits (day 4)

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
- Listing streams the whole `hires` (and now `reservations`)
  collection to derive status, so reads follow retained history —
  the cost shape day 5 models.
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
- Day 4 (this commit): deploy wiring — Dockerfile, `deploy.sh`
  (Sydney, scale-to-zero, private by default, least-privilege
  runtime account, `--dry-run`), fail-fast env config. NOT RUN
  against a real project; dry-run only.
- Day 5: cost notes with a tested estimator at library volume,
  failure modes, case finished.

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
