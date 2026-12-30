# 07 - CloudRun-PantryStockApi

Stock desk for a community food pantry, on Cloud Run + Firestore.
Donations arrive as lots — 40 tins of baked beans expiring in
March, 12 kg of rice expiring in June — and volunteers pack
hampers from whatever is on the shelf. The desk needs to know what
is usable today, what must be used this week, and what has already
expired, without promising the same tins to two hampers. Day 1
builds the core: record lots, allocate to a hamper
first-expiry-first-out (FEFO), and derive remaining quantity and
expiry status from the records on every read.

## Status: day 1 of 5

Nothing is deployed. No image has been built, no Cloud Run service
exists, and no Firestore collection has been created. The code runs
locally against an in-memory store and is tested that way (20
tests); the Firestore store is code-only, with the client imported
lazily so tests need no GCP libraries or credentials.

## Files (day 1)

- `pantry.py` — pure rules, no GCP imports: lot/allocation
  validation, deterministic ids from the delivery-note and hamper
  ticket references, FEFO allocation planning, and remaining
  quantity, expiry status and the per-item stock summary all
  derived from the lot and allocation records on every read
  (never stored counters, so the shelf count cannot disagree with
  what has been promised).
- `main.py` — stdlib-only HTTP layer, same pattern as the earlier
  cases. `handle_request(method, path, body, store)` is the whole
  API surface, so tests need no server or credentials. Storage is
  a seam over two collections (`lots`, `allocations`, prefixed
  `pantry_` when deployed): `InMemoryStore` for tests/local,
  `FirestoreStore` for the real collections. Local mode must be
  asked for explicitly (`PANTRY_USE_LOCAL=1`); a mistyped value
  stops startup naming the variable, instead of the silent
  in-memory fall-back the tool hire case removed on its day 4.
- `requirements.txt` — one pinned dependency
  (`google-cloud-firestore==2.19.0`, same as the earlier cases),
  imported lazily.
- `tests/` — pure-rule tests (FEFO order, expired lots never
  allocated, usable through the expiry date, derived remaining,
  summary split) and API tests through `handle_request`
  (idempotent references, all-or-nothing 409 with usable quantity,
  cancel frees stock, explicit store choice): 20 in total.

## API (day 1)

- `GET /health` — `{"status": "ok", "service": "pantry-stock-api"}`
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
  `days_to_expiry` and `status` (`available` / `expiring_soon`
  within 7 days / `expired` / `depleted`). Optional `?item=` and
  `?status=` filters.
- `GET /lots/{id}` — one lot with its derived figures.
- `GET /stock` — the morning view, per item+unit: `usable_quantity`,
  `expiring_soon_quantity`, `expired_quantity`,
  `allocated_quantity`, `lot_count`. Expired stock is reported
  separately and never counted as usable.
- `POST /allocations` — `{reference, item, unit, quantity,
  recipient_name, note?}`. `reference` is the hamper ticket and
  the idempotency key: a retry returns the existing allocation
  (200) instead of promising the food twice; the same ticket with
  different details is a 409. Lines are picked FEFO across lots
  matching item and unit (case-insensitive — 10 kg of rice and 10
  bags of rice are different stock), skipping expired and
  depleted lots. Allocation is all-or-nothing: if usable stock
  cannot cover the whole request, nothing is promised and the 409
  carries `requested_quantity` and `usable_quantity`.
- `GET /allocations` — in ticket order with derived `status`
  (`active` / `cancelled`); optional `?status=` filter.
- `GET /allocations/{id}` — one allocation, lines included (each
  line snapshots the lot id, quantity and expiry date, so the
  packing list says which expiry the hamper carries).
- `POST /allocations/{id}/cancel` — idempotent. No stock is put
  back by hand: remaining quantity is derived from active lines,
  so cancelling frees the food at once, and the same ticket can
  be re-issued afterwards.

A lot is usable through its expiry date and expired the day
after. Dates are compared against the UTC date of the request;
a pantry in Sydney packing on a local morning near midnight UTC
could see a lot flip a few hours early or late — day 2 takes a
pantry timezone into the rules instead of assuming UTC.

## Run locally

```bash
PANTRY_USE_LOCAL=1 python3 main.py   # $PORT (default 8080), in-memory
python3 -m pytest tests/ -q
```

Without `PANTRY_USE_LOCAL=1` the Firestore store is selected
(collections prefixed `pantry_`, override with
`PANTRY_COLLECTION_PREFIX`; `GCP_PROJECT` names the project or the
client library discovers it). The Firestore path is untested
against a real project.

## Honest limits (day 1)

- Allocation is not transactional yet: the read-check-write
  sequence is not atomic, so two desks allocating the last tins
  at the same instant can both pass the check and over-promise.
  Day 3 closes this, as the class booking and tool hire cases
  did; deterministic ticket ids already stop a single desk's
  retry from double-promising.
- Expiry is judged on the UTC date, not the pantry's local date
  (see above). Day 2 fixes this with an explicit timezone.
- No authentication: anyone who can reach the service can record
  lots and allocate food, and allocation listings carry recipient
  names. Day 4 keeps the deployed service private by default, but
  app-level auth comes before a real pantry, as with the earlier
  cases.
- Listing streams whole collections to derive quantities, so
  Firestore reads follow retained history. Day 5 models what that
  costs at pantry volume; per-item queries and archiving finished
  allocations are the likely fix order, as in the earlier cases.
- One item per allocation: a real hamper is a basket of items.
  Day 2 adds multi-item hampers, all-or-nothing across the whole
  basket, plus collected/write-off handling for expired stock.

## Plan (5 days)

- Day 1 (this commit): lots, FEFO allocation, derived
  remaining/expiry/stock summary, idempotent references, tests.
- Day 2: multi-item hamper basket (all-or-nothing across items),
  pantry-local expiry date, collect an allocation, write off
  expired lots so waste leaves the shelf view deliberately.
- Day 3: transactional allocation so two desks cannot promise the
  same food at once (version bump on each touched lot document,
  the pattern from the earlier cases).
- Day 4: deploy wiring — Dockerfile, `deploy.sh` (Sydney,
  scale-to-zero, private by default, least-privilege runtime
  account, `--dry-run`), fail-fast env config. NOT RUN against a
  real project; dry-run only.
- Day 5: cost notes with a tested estimator at pantry volume,
  failure modes, case finished.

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
