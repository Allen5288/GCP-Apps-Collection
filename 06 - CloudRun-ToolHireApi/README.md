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
when two desks act at the same instant.

## Status: in progress, 3/5

Nothing is deployed. No image has been built, no Cloud Run service
exists, and no Firestore collection has been created. The code runs
locally against an in-memory store and is tested that way (45
tests, including threaded races and a fake-Firestore retry); the
Firestore store is code-only, with the client imported lazily so
tests need no GCP libraries or credentials.

## Files (days 1-3)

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
  `hire_version` bump.
- `requirements.txt` — one pinned dependency
  (`google-cloud-firestore==2.19.0`, same as the earlier cases),
  imported lazily.
- `tests/` — pure-rule tests and API tests through
  `handle_request`, plus day-3 transaction tests (threaded
  checkout/reservation races, return-vs-checkout race, version
  bump bookkeeping, rollback, fake-Firestore retry): 45 in total.

## API (days 1-3)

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
python3 main.py            # serves on $PORT (default 8080), in-memory store
python3 -m pytest tests/ -q
```

With `GCP_PROJECT` set (and `TOOLHIRE_USE_LOCAL` unset) the
Firestore store is selected, collections prefixed `toolhire_`
(override with `TOOLHIRE_COLLECTION_PREFIX`). That path is
untested against a real project; day 4 replaces the silent
fallback with fail-fast config validation before anything deploys.

## Honest limits (day 3)

- The transaction serialises changes per tool on its document:
  right at library volume, but a single very popular tool would
  see Firestore retries under heavy simultaneous demand. The
  Firestore path is proven only against a fake client that mimics
  the retry contract, not a real project.
- No authentication: anyone who can reach the service can hire and
  return tools. App-level auth (or keeping the service private)
  comes before a real library, as with the earlier cases.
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
- Day 3 (this commit): transactional checkout/return/reservation
  so the same tool cannot go to two members at once (version bump
  on the tool document, the pattern from the class booking case).
- Day 4: deploy wiring — Dockerfile, `deploy.sh` (Sydney,
  scale-to-zero, private by default, least-privilege runtime
  account, `--dry-run`), fail-fast env config. NOT RUN.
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
