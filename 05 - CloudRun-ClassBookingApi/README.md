# 05 - CloudRun-ClassBookingApi

Class booking for a yoga/pilates studio, on Cloud Run +
Firestore. The studio runs sessions with a fixed number of mats
or reformers; a member books a spot, a full class turns people
away cleanly, and cancelling frees the spot for someone else.
Since day 2 a full class has a waitlist: join the queue, see
your position, and a cancellation books the head of the queue
into the freed spot straight away.

## Status: day 2 of 5, in progress

Nothing is deployed. There is no Dockerfile or deploy script
yet (day 4), no Cloud Run service, and no Firestore collection
has been created. The code runs locally against an in-memory
store and is tested that way.

## Files (day 2)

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
  `tests/test_waitlist.py` — 26 tests.

## API (day 2)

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
- **Known race, stated now:** the capacity check is
  read-then-write, so two simultaneous bookings for the last
  spot can both pass, and promotion has the same shape. Day 3
  makes the check transactional in Firestore; until then this
  is a single-studio-volume API, not a flash-sale system.

## Run it locally

```bash
CLASSBOOKING_USE_LOCAL=1 python3 main.py   # listens on $PORT, default 8080
python3 -m pytest tests/ -q
```

## 5-day plan

1. **Day 1:** domain + HTTP layer — create/list
   classes, book with capacity and duplicate guards, cancel
   freeing the spot, store seam with in-memory fake, tests.
2. **Day 2 (this commit):** waitlist for full classes — join
   when full, position derived from join order, leave any time,
   cancellation promotes the head directly.
3. **Day 3:** transactional capacity check — the last-spot race
   (booking and promotion alike) is closed with a Firestore
   transaction; revisit an offer expiry window if direct
   promotion causes no-shows.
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
