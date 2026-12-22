# 05 - CloudRun-ClassBookingApi

Class booking for a yoga/pilates studio, on Cloud Run +
Firestore. The studio runs sessions with a fixed number of mats
or reformers; a member books a spot, a full class turns people
away cleanly, and cancelling frees the spot for someone else.
Since day 2 a full class has a waitlist: join the queue, see
your position, and a cancellation books the head of the queue
into the freed spot straight away. Since day 3 the capacity
check is transactional, so two members racing for the last
spot cannot both get it.

## Status: day 3 of 5, in progress

Nothing is deployed. There is no Dockerfile or deploy script
yet (day 4), no Cloud Run service, and no Firestore collection
has been created. The code runs locally against an in-memory
store and is tested that way.

## Files (day 3)

- `booking.py` — pure rules, no GCP imports: class/booking/
  waitlist validation, deterministic ids, spots-left and waitlist
  position both derived on every read (never stored counters).
- `main.py` — stdlib-only HTTP layer. `handle_request(method,
  path, body, store)` is the whole API surface, so tests need no
  server or credentials. Storage is a seam over three collections
  (`classes`, `bookings`, `waitlist`): `InMemoryStore` for tests/local,
  `FirestoreStore` with a lazily imported client for the real
  collections. `CLASSBOOKING_USE_LOCAL=1` forces local;
  `GCP_PROJECT` configures Firestore.
- `tests/test_booking.py`, `tests/test_main.py`,
  `tests/test_waitlist.py`, `tests/test_transactions.py` —
  32 tests, including threaded last-spot races and a fake
  Firestore client that simulates a transaction retry.

## API (day 3, unchanged from day 2)

- `GET /health` — `{"status": "ok", "service": "class-booking-api"}`
- `POST /classes` — `{title, instructor, starts_at, capacity,
  duration_minutes?}`. `starts_at` must be ISO 8601 with a
  timezone offset and in the future; it is stored in UTC.
  Capacity 1–100, duration 15–240 (default 60). Creating the
  same title+instructor+start twice returns the existing
  session (200) instead of a duplicate.
- `GET /classes` — sessions in start order with `booked_count`
  and `spots_left`; optional `?date=YYYY-MM-DD` filters on the
  UTC date of `starts_at` (a Sydney-morning class is the
  previous UTC date — noted, and a timezone-aware listing is a
  later-day fix, not a silent surprise).
- `GET /classes/{id}` — one session with availability.
- `GET /classes/{id}/bookings` — active bookings in booking
  order, plus `spots_left`.
- `POST /classes/{id}/bookings` — `{name, email}`. 201 when
  booked; 409 when the class is full (with
  `waitlist_available: true`) or has already started; booking
  again with the same email returns the existing booking (200)
  and never takes a second spot. A free spot goes to the
  waitlist head before any direct booking can take it.
- `DELETE /bookings/{id}` — cancel; idempotent. The freed spot
  promotes the head of the waitlist in the same request, and
  the response lists who was `promoted`. A cancelled member can
  rebook the same class later.
- `POST /classes/{id}/waitlist` — `{name, email}`, for a full
  class. 201 with your `position` (1 = head of the queue);
  joining again returns the same entry and position (200);
  already booked is a 409, and joining while spots are free is
  a 409 telling you to book directly.
- `GET /classes/{id}/waitlist` — the queue in join order with
  positions, plus `spots_left`. Class responses also carry
  `waitlist_count`.
- `DELETE /waitlist/{id}` — leave the queue; idempotent, and
  everyone behind moves up. Rejoining later goes to the back.

## Design choices worth knowing

- **Spots left is derived, not counted.** It is capacity minus
  active bookings, computed on every read. Cancellation needs
  no counter update, so there is nothing to drift.
- **Deterministic ids.** A class id hashes title+instructor+
  start; a booking id hashes class+email. Retries and
  double-taps land on the same document.
- **Direct promotion, not an offer window.** A cancellation
  books the queue head into the freed spot immediately instead
  of holding it for them to accept. That keeps the capacity
  invariant simple (active bookings never exceed capacity, no
  reserved-but-empty mats) and suits a studio where the member
  asked to be next; the risk is they do not notice in time, so
  an offer expiry can replace this if no-shows show up. Nobody
  is promoted into a class that has already started.
- **Transactional capacity check (day 3).** Every mutating
  request — book, cancel-and-promote, join/leave the waitlist,
  create a class — runs inside `store.transact(...)`. Locally
  that holds a lock for the whole read-check-write sequence
  and rolls back on error; in Firestore it is a real
  transaction whose writes are buffered until the handler has
  decided, because Firestore requires all reads before all
  writes. Each change also bumps an internal `booking_version`
  on the class document inside the same transaction. That bump
  is the contention anchor: a bookings query alone would not
  notice a brand-new booking document from a rival
  transaction, but both rivals read and write the class
  document, so Firestore retries one and it re-decides on
  fresh data — the loser of a last-spot race gets a clean 409
  with `waitlist_available`, and a cancellation's promotion
  cannot be queue-jumped by a simultaneous direct booking.
  Requests that change nothing (duplicate booking, full-class
  409) do not bump the version, so they add no contention.
  The trade-off: bookings for one popular class serialise on
  its document. That is the right price at studio volume; a
  flash-sale system would shard the counter instead, and
  spots-left would stop being purely derived.

## Run it locally

```bash
CLASSBOOKING_USE_LOCAL=1 python3 main.py   # listens on $PORT, default 8080
python3 -m pytest tests/ -q
```

## 5-day plan

1. **Day 1:** domain + HTTP layer — create/list
   classes, book with capacity and duplicate guards, cancel
   freeing the spot, store seam with in-memory fake, tests.
2. **Day 2:** waitlist for full classes — join
   when full, position derived from join order, leave any time,
   cancellation promotes the head directly.
3. **Day 3 (this commit):** transactional capacity check —
   the last-spot race (booking and promotion alike) is closed
   with a Firestore transaction anchored on the class
   document. The offer-expiry revisit stays parked: there is
   no no-show data yet, and direct promotion is what the
   transaction now makes safe.
4. **Day 4:** deploy wiring — slim Dockerfile, `deploy.sh`
   (Sydney, scale-to-zero, private by default, least-privilege
   runtime account, `--dry-run`), fail-fast env validation.
5. **Day 5:** cost notes with a tested estimator at studio
   volume, failure modes, case finished.

## 2026-12-21 — day 1

New case started after the WaitlistApi case finished. Domain
rules and the HTTP surface land together with 17 tests covering
validation (capacity bounds, timezone-required start times,
past sessions), the capacity guard, the duplicate-booking
guard, cancellation freeing a spot, and idempotent class
creation. Nothing deployed; no GCP resources exist yet.

## 2026-12-22 — day 2

Waitlist lands: join a full class with a derived position,
duplicate and already-booked guards, leave/rejoin, and direct
head-of-line promotion when a booking is cancelled, so the
queue moves up and capacity is never exceeded. 9 new tests
(26 total). Nothing deployed; no GCP resources exist yet.

## 2026-12-23 — day 3

Transactional capacity check: every mutating request runs in
`store.transact(...)` — a lock plus rollback locally, a real
Firestore transaction with buffered writes in production —
and each booking/waitlist change bumps the class document's
internal `booking_version` as the contention anchor, so the
loser of a last-spot race retries and gets a clean 409
instead of a second booking. Cancel-and-promote is atomic,
so a simultaneous direct booking cannot queue-jump. 6 new
tests (32 total): threaded races for the last spot and for
cancel-vs-book, version-bump rules, rollback, and a fake
Firestore client proving the retry re-decides on fresh data.
Not verified against a real Firestore project or emulator —
the Firestore transaction path is still code-only, as is the
rest of the deploy story until day 4. Nothing deployed; no
GCP resources exist yet.
