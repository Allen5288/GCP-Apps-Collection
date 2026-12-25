# 06 - CloudRun-ToolHireApi

Hire desk for a community tool library, on Cloud Run + Firestore.
The library lends drills, ladders and garden gear to members for a
few days at a time; the desk needs to know what is on the shelf,
who has what, and what is overdue — without a spreadsheet that two
volunteers edit at once. Day 1 builds the core: catalogue, checkout,
return, and overdue/late-fee figures derived from the hire records
on every read.

## Status: in progress, 1/5

Nothing is deployed. No image has been built, no Cloud Run service
exists, and no Firestore collection has been created. The code runs
locally against an in-memory store and is tested that way (22
tests); the Firestore store is code-only, with the client imported
lazily so tests need no GCP libraries or credentials.

## Files (day 1)

- `hire.py` — pure rules, no GCP imports: tool/hire validation,
  deterministic ids, and availability, overdue and late fee all
  derived from hire records on every read (never stored flags, so
  the shelf list cannot disagree with who actually has the tool).
- `main.py` — stdlib-only HTTP layer, same pattern as the earlier
  cases. `handle_request(method, path, body, store)` is the whole
  API surface, so tests need no server or credentials. Storage is
  a seam over two collections (`tools`, `hires`, prefixed
  `toolhire_` when deployed): `InMemoryStore` for tests/local,
  `FirestoreStore` for the real collections.
- `requirements.txt` — one pinned dependency
  (`google-cloud-firestore==2.19.0`, same as the earlier cases),
  imported lazily.
- `tests/` — pure-rule tests and API tests through
  `handle_request`: 22 in total.

## API (day 1)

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
  hiring the tool twice.
- `GET /hires` — hires in due order with derived `status`
  (`active` / `overdue` / `returned`), `late_days` and
  `late_fee_cents` (started days past due × the tool's daily
  rate). Optional `?status=active|overdue|returned` — the overdue
  list is the desk's morning chase-up list.
- `POST /hires/{id}/return` — marks the tool back (optional
  `returned_at`, defaults to now; cannot be before checkout).
  Idempotent: returning twice returns the first return, late fee
  included, and the tool is immediately hireable again.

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

## Honest limits (day 1)

- Checkout is read-check-write without a transaction: two desks
  checking out the same tool at the same instant could both pass
  the availability check. Deterministic ids stop a retried
  checkout, not two different members racing. Day 3 closes this.
- No authentication: anyone who can reach the service can hire and
  return tools. App-level auth (or keeping the service private)
  comes before a real library, as with the earlier cases.
- Listing streams the whole `hires` collection to derive status,
  so reads follow retained history — the cost shape day 5 models.
- Deposits are recorded per tool but no payment is taken or held;
  late fees are figures for the desk, not charges.

## Plan (5 days)

- Day 1 (this commit): catalogue, checkout/return, derived
  availability/overdue/late fee, idempotent ids, tests.
- Day 2: reservations — book a tool ahead for a date range, with
  overlap checks against active hires and existing reservations.
- Day 3: transactional checkout/return so the same tool cannot go
  to two members at once (version bump on the tool document, the
  pattern from the class booking case).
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
