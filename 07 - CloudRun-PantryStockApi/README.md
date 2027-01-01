# 07 - CloudRun-PantryStockApi

Stock desk for a community food pantry, on Cloud Run + Firestore.
Donations arrive as lots — 40 tins of baked beans expiring in
March, 12 kg of rice expiring in June — and volunteers pack
hampers from whatever is on the shelf. The desk needs to know what
is usable today, what must be used this week, and what has already
expired, without promising the same tins to two hampers. Day 1
built the core: record lots, allocate to a hamper
first-expiry-first-out (FEFO), and derive remaining quantity and
expiry status from the records on every read. Day 2 makes a hamper
a basket of items, judges expiry on the pantry's local date, and
closes the loop at both ends: collecting a hamper when it is handed
over, and writing off expired lots so waste leaves the shelf view
deliberately. Day 3 makes allocation transactional, so two desks
allocating the last tins at the same instant cannot both promise
them.

## Status: day 3 of 5

Nothing is deployed. No image has been built, no Cloud Run service
exists, and no Firestore collection has been created. The code runs
locally against an in-memory store and is tested that way (46
tests); the Firestore store is code-only, with the client imported
lazily so tests need no GCP libraries or credentials, and its
transaction path is tested against a fake client that mimics
retry-after-concurrent-edit, not against a real project.

## Files (day 3)

- `pantry.py` — pure rules, no GCP imports: lot/allocation
  validation (including the basket form, with duplicate
  item+unit entries merged), deterministic ids from the
  delivery-note and hamper ticket references, FEFO planning for a
  whole basket, pantry-local date calculation from an IANA
  timezone name, and remaining quantity, expiry status and the
  per-item stock summary all derived from the lot and allocation
  records on every read (never stored counters, so the shelf count
  cannot disagree with what has been promised). Each lot also
  carries an internal `stock_version` (day 3), bumped inside the
  transaction whenever an allocation touching that lot changes;
  it is stripped from every lot view and never used to compute
  quantity — it exists only as the contention anchor that makes
  two racing desks collide on the lot document.
- `main.py` — stdlib-only HTTP layer, same pattern as the earlier
  cases. `handle_request(method, path, body, store)` is the whole
  API surface, so tests need no server or credentials. Every POST
  runs inside `store.transact(...)`: a lock plus rollback locally,
  a real Firestore transaction in production, with writes buffered
  until the handler has decided (Firestore requires reads before
  writes). Storage is
  a seam over two collections (`lots`, `allocations`, prefixed
  `pantry_` when deployed): `InMemoryStore` for tests/local,
  `FirestoreStore` for the real collections. Local mode must be
  asked for explicitly (`PANTRY_USE_LOCAL=1`); a mistyped value
  stops startup naming the variable, instead of the silent
  in-memory fall-back the tool hire case removed on its day 4.
  `PANTRY_TIMEZONE` is validated the same way.
- `requirements.txt` — one pinned dependency
  (`google-cloud-firestore==2.19.0`, same as the earlier cases),
  imported lazily. Timezone handling is stdlib `zoneinfo`.
- `tests/` — pure-rule tests (FEFO order, expired lots never
  allocated, usable through the expiry date, derived remaining,
  summary split, basket planning, local-date boundaries, collected
  and written-off derivation), API tests through
  `handle_request` (idempotent references, all-or-nothing 409 with
  shortages named, cancel/collect/write-off flows, explicit store
  and timezone choice, day-1 records reading back), and day-3
  transaction tests (real threads racing for the last tins, a
  basket race, cancel/collect races, version bumps once per
  touched lot and never on a no-change outcome, day-2 lots without
  a version, rollback, and a fake Firestore client proving the
  retry re-decides on fresh data): 46 in total.

## API (day 3)

- `GET /health` — `{"status": "ok", "service": "pantry-stock-api",
  "timezone": ..., "local_date": ...}`, so a volunteer can see
  which calendar the desk is judging expiry by.
- `POST /lots` — `{reference, item, category, quantity, unit,
  expiry_date, donor?}`. `reference` is the delivery-note number
  and the idempotency key: entering the same delivery twice
  returns the existing lot (200), while the same reference with
  different details is a 409, so a data-entry clash is caught
  instead of silently doubling stock. `expiry_date` is a strict
  `YYYY-MM-DD` date; a date already past is recorded (the waste
  stays visible) but can never be allocated.
- `GET /lots` — lots in FEFO order (earliest expiry first), each
  with derived `remaining_quantity`, `allocated_quantity`,
  `written_off_quantity`, `days_to_expiry` and `status`
  (`available` / `expiring_soon` within 7 days / `expired` /
  `depleted` / `written_off`). Optional `?item=` and `?status=`
  filters.
- `GET /lots/{id}` — one lot with its derived figures.
- `POST /lots/{id}/write-off` — `{reason?}`, idempotent. Only an
  expired lot with stock remaining can be written off (409
  otherwise, so fresh food cannot be hidden by writing it off).
  The lot's status becomes `written_off`: it leaves the expired
  view, and its remaining quantity moves to
  `written_off_quantity` in the summary, so waste removed on
  purpose stops inflating the expired figure while the total
  thrown away stays visible for donor reporting.
- `GET /stock` — the morning view, per item+unit: `usable_quantity`,
  `expiring_soon_quantity`, `expired_quantity`,
  `written_off_quantity`, `allocated_quantity`, `lot_count`.
  Expired and written-off stock are reported separately and never
  counted as usable.
- `POST /allocations` — `{reference, recipient_name, note?,
  items: [{item, unit, quantity}, ...]}` for a basket (up to 20
  entries; duplicate item+unit entries merge), or the day-1
  `{item, unit, quantity}` single-item form, which normalises to a
  one-item basket. Sending both forms is a 400. `reference` is the
  hamper ticket and the idempotency key: a retry returns the
  existing allocation (200) instead of promising the food twice;
  the same ticket with a different basket is a 409. Each item is
  picked FEFO across lots matching item and unit
  (case-insensitive — 10 kg of rice and 10 bags of rice are
  different stock), skipping expired, written-off and depleted
  lots. Planning is all-or-nothing across the whole basket: if
  any item cannot be covered in full, nothing is promised and the
  409 carries `shortages`, one entry per short item with
  `requested_quantity` and `usable_quantity` (single-item
  requests also keep the day-1 top-level
  `requested_quantity`/`usable_quantity` fields).
- `GET /allocations` — in ticket order with derived `status`
  (`active` / `collected` / `cancelled`) and the basket as
  `items`; optional `?status=` filter. Allocations stored on
  day 1 (top-level item/unit/quantity, no `items`) read back as a
  one-item basket.
- `GET /allocations/{id}` — one allocation, basket and lines
  included (each line snapshots the item, unit, lot id, quantity
  and expiry date, so the packing list says which expiry the
  hamper carries).
- `POST /allocations/{id}/cancel` — idempotent. No stock is put
  back by hand: remaining quantity is derived from non-cancelled
  lines, so cancelling frees the food at once, and the same ticket
  can be re-issued afterwards. A collected allocation cannot be
  cancelled (409): the food has been handed over.
- `POST /allocations/{id}/collect` — idempotent; marks the hamper
  handed over. Collected lines keep counting against their lots,
  so collected food is never promised again. A cancelled
  allocation cannot be collected (409).

Every POST above is transactional (day 3): the check, the write
and a `stock_version` bump on each lot the request touches commit
together or not at all. Two desks racing for the last tins
serialise on those lot documents — one hamper is promised, the
other retries against fresh data and gets the shortage 409 naming
what is actually usable. Outcomes that change nothing (a retried
ticket, a shortage, an idempotent cancel/collect/write-off) write
nothing and bump nothing, so they add no contention. The version
itself is internal and never appears in a response.

A lot is usable through its expiry date and expired the day
after, judged on the pantry's local date: `PANTRY_TIMEZONE`
(default `Australia/Sydney`) names the IANA timezone, and a
mistyped value stops startup naming the variable instead of
silently judging expiry on the wrong calendar. Sydney is ahead of
UTC, so a lot expiring 31 December is expired from local midnight
into 1 January, hours before the UTC date rolls over — day 1
judged that lot usable for most of the local New Year's morning.

## Run locally

```bash
PANTRY_USE_LOCAL=1 python3 main.py   # $PORT (default 8080), in-memory
PANTRY_TIMEZONE=Australia/Perth PANTRY_USE_LOCAL=1 python3 main.py
python3 -m pytest tests/ -q
```

Without `PANTRY_USE_LOCAL=1` the Firestore store is selected
(collections prefixed `pantry_`, override with
`PANTRY_COLLECTION_PREFIX`; `GCP_PROJECT` names the project or the
client library discovers it). The Firestore path is untested
against a real project.

## Honest limits (day 3)

- Contention is per lot, on purpose: hampers drawing on one
  popular lot serialise on that lot document, and a basket
  touching several lots can be aborted by a change to any of
  them, then retries and re-decides. That is the right trade at
  pantry volume (a handful of desks), but it is a real ceiling —
  a warehouse allocating the same lot hundreds of times a second
  would need sharded counters or a queue instead. The Firestore
  transaction path is also only fake-tested: the fake proves the
  retry logic re-decides on fresh data, it does not prove
  behaviour against a real project, which nothing here touches.
- No authentication: anyone who can reach the service can record
  lots, allocate food, collect hampers and write off stock, and
  allocation listings carry recipient names. Day 4 keeps the
  deployed service private by default, but app-level auth comes
  before a real pantry, as with the earlier cases.
- Listing streams whole collections to derive quantities, so
  Firestore reads follow retained history — collected allocations
  and written-off lots are retained on purpose for reporting, so
  history only grows. Day 5 models what that costs at pantry
  volume; per-item queries and archiving finished allocations are
  the likely fix order, as in the earlier cases.
- One timezone for the whole service: a pantry group running
  sites in two states would need the timezone per site, not per
  deployment. The rules already take the timezone as a value, so
  that is a wiring change, not a rules change.
- Write-off is whole-lot only: partly spoiled stock (half a lot
  damaged, half fine) cannot be split yet. Recording the damaged
  part as its own expired lot on arrival covers the common case;
  a partial write-off quantity is the natural extension if a real
  pantry needs it.

## Plan (5 days)

- Day 1 (done): lots, FEFO allocation, derived
  remaining/expiry/stock summary, idempotent references, tests.
- Day 2 (done): multi-item hamper basket (all-or-nothing
  across items), pantry-local expiry date, collect an allocation,
  write off expired lots so waste leaves the shelf view
  deliberately.
- Day 3 (this commit): transactional allocation so two desks
  cannot promise the same food at once (version bump on each
  touched lot document, the pattern from the earlier cases).
- Day 4: deploy wiring — Dockerfile, `deploy.sh` (Sydney,
  scale-to-zero, private by default, least-privilege runtime
  account, `--dry-run`), fail-fast env config. NOT RUN against a
  real project; dry-run only.
- Day 5: cost notes with a tested estimator at pantry volume,
  failure modes, case finished.

## 2027-01-02 — day 3: transactional allocation

The read-check-write race is closed: every mutating request runs
inside `store.transact(...)` — a lock with rollback locally, a
Firestore transaction in production — and an allocation change
bumps an internal `stock_version` on each lot it touches, once
per lot, in the same transaction. That bump is the point: a
query read alone would not notice a rival's brand-new allocation
document, but both rivals write the same lot documents, so
Firestore aborts one, it retries on fresh data, and the loser
gets a clean shortage 409 instead of a double promise. Cancel,
collect and write-off take the same path, so a cancel racing an
allocation either frees the food in time or the allocation is
told the truth; no-change outcomes (retried ticket, shortage,
idempotent transitions) bump nothing. Remaining quantity is
still derived, never stored — the version is an anchor, not a
counter — and day-2 lots without a version read as version 0, so
no migration is needed. 46 tests, including real-thread races and
a fake Firestore retry; nothing deployed.

## 2027-01-01 — day 2: hamper baskets and local expiry

A real hamper is a basket, so allocation now takes a list of items
and plans the whole basket before promising anything: every item
is checked, all shortages are named in one 409, and lines planned
for earlier items count as allocated while later items are
planned, so the same stock can never be promised twice inside one
hamper. Expiry moved from the UTC date to the pantry's local date
(`PANTRY_TIMEZONE`, default `Australia/Sydney`, validated at
startup), because Sydney's calendar rolls over hours before UTC
and a lot should expire at local midnight. Collecting a hamper
closes it: collected food keeps counting against its lots and
cannot be cancelled back onto the shelf. Writing off an expired
lot moves its remaining quantity out of the expired view into its
own reported column, so deliberate disposal and unnoticed waste
stop looking the same. Day-1 single-item requests and stored
records still work, normalised to one-item baskets. 36 tests;
nothing deployed.

## 2026-12-31 — day 1: stock desk core

New case after ToolHireApi finished (5/5). The pantry's problem is
not knowing what it owns, it is knowing what is still usable and
what has already been promised: remaining quantity is therefore
derived from allocation lines on every read, never stored, and
allocations pick first-expiry-first-out so food leaves in the
order it would otherwise be wasted. Expired lots are recorded but
never allocated, and an allocation that usable stock cannot cover
in full promises nothing and says how much there actually is.
Delivery-note and hamper-ticket references make retries safe
without merging two real deliveries of identical goods. 20 tests
pass locally against the in-memory store; nothing deployed.
