"""Community food pantry stock desk -- Cloud Run entry point (day 3).

Day 3 of 5: allocation is transactional. Every mutating request
runs inside ``store.transact(...)``, so the stock check, the
allocation write and a ``stock_version`` bump on each lot the
hamper touches commit together or not at all. Two desks racing
for the last tins can no longer both pass the check -- locally a
lock serialises them, in Firestore the version bump makes the
losing transaction retry and re-decide against fresh data
(usually a clean 409 naming the shortage). Day 2 made a hamper a
basket of items planned all-or-nothing, judged expiry on the
pantry's local date (``PANTRY_TIMEZONE``, default
``Australia/Sydney``), and added collect and write-off; day 1
built the core underneath: donation lots in, FEFO allocation
out, remaining quantity and expiry status derived from the
records on every read (see pantry.py). Nothing is deployed: no
image built, no Cloud Run service, no Firestore collection. The
transport is stdlib-only, like the earlier cases in this
collection: ``handle_request`` is the whole API surface (method,
path, JSON body in; status, JSON-able dict out), so tests
exercise it with no server, no credentials and no network.
Running this file directly serves it with ``http.server``.

Storage is a seam over two collections, ``lots`` and
``allocations``: ``InMemoryStore`` for tests/local runs,
``FirestoreStore`` for the real collections (client imported
lazily, so importing this module never needs GCP libraries or
credentials). Collections are prefixed ``pantry_`` by default so
they cannot collide with the earlier cases in the same project.

Local mode must be asked for explicitly
(``PANTRY_USE_LOCAL=1 python3 main.py``): the tool hire case spent
its day 4 removing a silent in-memory fall-back when an env var
was missing, so this case does not reintroduce one. Day 4 will
add the full fail-fast config validation and deploy wiring; the
timezone is already validated the same way, because a mistyped
timezone silently judging expiry on the wrong date is exactly
the failure day 2 exists to remove.
"""

from __future__ import annotations

import copy
import json
import os
import sys
import threading
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from pantry import (
    DEFAULT_TIMEZONE,
    ValidationError,
    allocation_matches,
    allocation_view,
    build_allocation,
    build_lot,
    bump_stock_version,
    local_today,
    lot_matches,
    lot_view,
    parse_timezone,
    plan_basket,
    sorted_allocations,
    sorted_lots,
    stock_summary,
    validate_allocation,
    validate_lot,
    validate_write_off,
)

COLLECTIONS = ("lots", "allocations")
DEFAULT_PREFIX = "pantry_"
LOT_STATUSES = ("available", "expiring_soon", "expired", "depleted",
                "written_off")
ALLOCATION_STATUSES = ("active", "collected", "cancelled")


class InMemoryStore:
    """Dict-backed store; one per process, like Firestore locally.

    Guarded by a re-entrant lock because serve() uses
    ThreadingHTTPServer. ``transact`` holds the lock for the
    whole read-check-write sequence -- that is what makes the
    stock check atomic locally, the same guarantee a Firestore
    transaction gives in production -- and rolls the dicts back
    if the work raises, so a half-promised basket can never be
    left behind.
    """

    def __init__(self) -> None:
        self._docs: dict[str, dict[str, dict]] = {name: {} for name in COLLECTIONS}
        self._lock = threading.RLock()

    def transact(self, work):
        """Run ``work(store)`` atomically; return its result."""
        with self._lock:
            snapshot = copy.deepcopy(self._docs)
            try:
                return work(self)
            except BaseException:
                self._docs = snapshot
                raise

    def get(self, collection: str, doc_id: str) -> dict | None:
        with self._lock:
            doc = self._docs[collection].get(doc_id)
            return dict(doc) if doc else None

    def put(self, collection: str, doc: dict) -> None:
        with self._lock:
            self._docs[collection][doc["id"]] = dict(doc)

    def list_all(self, collection: str) -> list[dict]:
        with self._lock:
            return [dict(d) for d in self._docs[collection].values()]


class _FirestoreTx:
    """Transactional view of the two collections.

    Reads go through the Firestore transaction and are cached,
    so repeated reads in one request see one snapshot. Writes
    are buffered and only flushed to the transaction after the
    handler has decided: Firestore requires all reads before
    all writes, and buffering keeps that true even though the
    handler logic interleaves reads and writes. If the handler
    raises, nothing is flushed and the transaction commits
    empty.
    """

    def __init__(self, store: "FirestoreStore", transaction) -> None:
        self._store = store
        self._transaction = transaction
        self._cache: dict[str, dict[str, dict]] = {name: {} for name in COLLECTIONS}
        self._listed: set[str] = set()
        self._writes: dict[tuple[str, str], dict] = {}

    def get(self, collection: str, doc_id: str) -> dict | None:
        buffered = self._writes.get((collection, doc_id))
        if buffered is not None:
            return dict(buffered)
        if doc_id in self._cache[collection]:
            doc = self._cache[collection][doc_id]
            return dict(doc) if doc else None
        ref = self._store._collections[collection].document(doc_id)
        snapshot = next(iter(self._transaction.get(ref)), None)
        doc = snapshot.to_dict() if snapshot is not None and snapshot.exists else None
        self._cache[collection][doc_id] = doc
        return dict(doc) if doc else None

    def put(self, collection: str, doc: dict) -> None:
        self._writes[(collection, doc["id"])] = dict(doc)

    def list_all(self, collection: str) -> list[dict]:
        if collection not in self._listed:
            ref = self._store._collections[collection]
            for snapshot in ref.stream(transaction=self._transaction):
                if snapshot.exists:
                    doc = snapshot.to_dict()
                    self._cache[collection][doc["id"]] = doc
            self._listed.add(collection)
        merged = {doc_id: doc for doc_id, doc in self._cache[collection].items() if doc}
        for (name, doc_id), doc in self._writes.items():
            if name == collection:
                merged[doc_id] = doc
        return [dict(d) for d in merged.values()]

    def flush(self) -> None:
        for (collection, doc_id), doc in self._writes.items():
            ref = self._store._collections[collection].document(doc_id)
            self._transaction.set(ref, doc)


class FirestoreStore:
    """Firestore-backed store; client imported lazily on first use.

    Not exercised against a real project; the tests inject a
    fake client. The prefix keeps this case's collections apart
    from the earlier cases sharing one project; day 4 wires the
    deploy (Dockerfile, deploy.sh, fail-fast config) around it.

    Day 3: mutating requests run in a real Firestore
    transaction (``transact``). Every allocation change also
    bumps ``stock_version`` on each lot it touches, inside the
    same transaction. Those bumps are the contention anchors:
    a query read alone would not notice a brand-new allocation
    document created by a rival transaction, but both rivals
    read and write the same lot documents, so Firestore aborts
    and retries one of them and it re-decides on fresh data.
    The price is that hampers drawing on one popular lot
    serialise on that document -- the right trade at pantry
    volume, and the reason remaining quantity stays derived
    rather than a stored counter. A basket touching several
    lots bumps each touched lot once, however many lines draw
    on it.
    """

    def __init__(self, client=None, project: str | None = None,
                 transactional=None, prefix: str = DEFAULT_PREFIX) -> None:
        self._client = client
        self._project = project
        self._transactional = transactional
        self._prefix = prefix
        self._collections_cache = None

    @property
    def _collections(self):
        if self._collections_cache is None:
            if self._client is None:  # lazy: tests inject a stub instead
                from google.cloud import firestore

                self._client = firestore.Client(project=self._project)
                self._transactional = self._transactional or firestore.transactional
            self._collections_cache = {
                name: self._client.collection(f"{self._prefix}{name}")
                for name in COLLECTIONS
            }
        return self._collections_cache

    def get(self, collection: str, doc_id: str) -> dict | None:
        snapshot = self._collections[collection].document(doc_id).get()
        return snapshot.to_dict() if snapshot.exists else None

    def put(self, collection: str, doc: dict) -> None:
        self._collections[collection].document(doc["id"]).set(doc)

    def list_all(self, collection: str) -> list[dict]:
        return [doc.to_dict() for doc in self._collections[collection].stream()]

    def transact(self, work):
        """Run ``work(tx)`` in a Firestore transaction.

        ``work`` may run more than once if a concurrent edit
        forces a retry, so it must only read/write through the
        tx view and return a value -- no outside side effects.
        The handler functions in this module satisfy that.
        """
        collections = self._collections  # ensure client + decorator exist
        transactional = self._transactional
        if transactional is None:  # injected client, real decorator
            from google.cloud import firestore

            transactional = firestore.transactional

        @transactional
        def run(transaction):
            tx = _FirestoreTx(self, transaction)
            result = work(tx)
            tx.flush()
            return result

        return run(self._client.transaction())


def _touch_lots(tx, lines, lots=None) -> None:
    """Bump stock_version on each lot the lines draw on, once.

    The contention anchor for allocation changes (see
    FirestoreStore). Call once per mutating request that
    created, cancelled or collected an allocation; a request
    that changed nothing (retried ticket, shortage 409,
    idempotent cancel/collect) does not touch, so read-only
    outcomes add no contention. ``lots`` is the list already
    read for planning when the caller has it; otherwise each
    lot is read through the transaction.
    """
    by_id = {lot["id"]: lot for lot in lots} if lots else {}
    seen = set()
    for line in lines:
        lot_id = line["lot_id"]
        if lot_id in seen:
            continue
        seen.add(lot_id)
        lot = by_id.get(lot_id) or tx.get("lots", lot_id)
        if lot is not None:
            tx.put("lots", bump_stock_version(lot))


_default_store = None


def default_store():
    """The process-wide store, chosen explicitly, never silently.

    ``PANTRY_USE_LOCAL=1``/``true`` means in-memory; unset,
    ``0`` or ``false`` means Firestore (project from
    ``GCP_PROJECT`` when set, prefix from
    ``PANTRY_COLLECTION_PREFIX``). Anything else raises naming
    the variable, so a typo like ``yes`` stops startup instead
    of quietly serving from the wrong store.
    """
    global _default_store
    if _default_store is None:
        local = os.environ.get("PANTRY_USE_LOCAL", "").strip().lower()
        if local in ("1", "true"):
            _default_store = InMemoryStore()
        elif local in ("", "0", "false"):
            _default_store = FirestoreStore(
                project=os.environ.get("GCP_PROJECT") or None,
                prefix=os.environ.get("PANTRY_COLLECTION_PREFIX") or DEFAULT_PREFIX,
            )
        else:
            raise ValueError(
                "PANTRY_USE_LOCAL must be 1/true or 0/false, "
                f"got {os.environ['PANTRY_USE_LOCAL']!r}")
    return _default_store


def pantry_timezone() -> str:
    """The pantry's IANA timezone name, validated, never guessed.

    ``PANTRY_TIMEZONE`` defaults to ``Australia/Sydney``. A value
    that is not a real IANA name raises naming the variable, so a
    typo stops startup instead of judging expiry on a wrong date.
    """
    name = os.environ.get("PANTRY_TIMEZONE", "").strip() or DEFAULT_TIMEZONE
    try:
        parse_timezone(name)
    except ValidationError:
        raise ValueError(
            "PANTRY_TIMEZONE must be a valid IANA timezone name, "
            f"got {name!r}") from None
    return name


def _error(status: int, message: str) -> tuple[int, dict]:
    return status, {"error": message}


def _handle_post(tx, parts, body, now, today):
    """Every mutating route, run inside ``store.transact``.

    ``tx`` is the transactional view (the store itself locally,
    a _FirestoreTx in production). The handler may be retried
    after a concurrent edit, so it only reads and writes
    through ``tx`` and returns a value. Allocation changes bump
    ``stock_version`` on each touched lot in the same
    transaction; outcomes that change nothing (idempotent
    retries, shortage/conflict 409s) write nothing and bump
    nothing, so they add no contention.
    """
    if parts == ["lots"]:
        fields = validate_lot(body, today)
        lot = build_lot(fields, now)
        existing = tx.get("lots", lot["id"])
        if existing:
            if not lot_matches(existing, fields):
                return _error(
                    409, "reference already used for a different lot")
            return 200, lot_view(existing, tx.list_all("allocations"), today)
        tx.put("lots", lot)
        return 201, lot_view(lot, [], today)

    if (len(parts) == 3 and parts[0] == "lots"
            and parts[2] == "write-off"):
        fields = validate_write_off(body)
        lot = tx.get("lots", parts[1])
        if not lot:
            return _error(404, "lot not found")
        allocations = tx.list_all("allocations")
        view = lot_view(lot, allocations, today)
        if lot.get("written_off_at"):
            return 200, view  # idempotent: already written off
        if view["remaining_quantity"] <= 0:
            return _error(409, "lot has no remaining stock to write off")
        if not view["expired"]:
            return _error(409, "only expired lots can be written off")
        # The write-off and the version bump are one write of
        # the lot document, so a rival allocation that read the
        # lot before the write-off aborts, retries, and replans
        # without it instead of overwriting the write-off.
        lot = {**bump_stock_version(lot),
               "written_off_at": now.isoformat(),
               "write_off_reason": fields["reason"]}
        tx.put("lots", lot)
        return 200, lot_view(lot, allocations, today)

    if parts == ["allocations"]:
        fields = validate_allocation(body)
        existing = tx.get(
            "allocations", build_allocation(fields, [], now)["id"])
        if existing:
            if existing.get("cancelled_at"):
                # A cancelled ticket can be re-issued: fall
                # through and plan a fresh allocation under the
                # same deterministic id.
                pass
            elif not allocation_matches(existing, fields):
                return _error(
                    409, "reference already used for a different allocation")
            else:
                # Active or already collected: a retry returns
                # the existing hamper, never a second one.
                return 200, allocation_view(existing)
        lots = tx.list_all("lots")
        lines, shortages = plan_basket(
            fields, lots, tx.list_all("allocations"), today)
        if shortages:
            payload = {
                "error": "not enough usable stock",
                "shortages": shortages,
            }
            if len(fields["items"]) == 1:
                # Day-1 shape for single-item callers.
                payload["requested_quantity"] = shortages[0]["requested_quantity"]
                payload["usable_quantity"] = shortages[0]["usable_quantity"]
            return 409, payload
        allocation = build_allocation(fields, lines, now)
        tx.put("allocations", allocation)
        _touch_lots(tx, lines, lots)
        return 201, allocation_view(allocation)

    if (len(parts) == 3 and parts[0] == "allocations"
            and parts[2] == "cancel"):
        allocation = tx.get("allocations", parts[1])
        if not allocation:
            return _error(404, "allocation not found")
        if allocation.get("collected_at"):
            return _error(
                409, "collected allocation cannot be cancelled")
        if allocation.get("cancelled_at"):
            return 200, allocation_view(allocation)  # idempotent
        allocation = {**allocation, "cancelled_at": now.isoformat()}
        tx.put("allocations", allocation)
        # No stock to put back by hand: remaining is derived
        # from non-cancelled lines, so cancelling frees it. The
        # version bumps are what make a rival allocation that
        # already read the shelf retry and see the freed food.
        _touch_lots(tx, allocation.get("lines", []))
        return 200, allocation_view(allocation)

    if (len(parts) == 3 and parts[0] == "allocations"
            and parts[2] == "collect"):
        allocation = tx.get("allocations", parts[1])
        if not allocation:
            return _error(404, "allocation not found")
        if allocation.get("cancelled_at"):
            return _error(
                409, "cancelled allocation cannot be collected")
        if allocation.get("collected_at"):
            return 200, allocation_view(allocation)  # idempotent
        allocation = {**allocation, "collected_at": now.isoformat()}
        tx.put("allocations", allocation)
        # The food has left the shelf: collected lines keep
        # counting against their lots, so nothing returns. The
        # bumps keep a racing cancel/allocation honest about
        # which state committed first.
        _touch_lots(tx, allocation.get("lines", []))
        return 200, allocation_view(allocation)

    return _error(404, "not found")


def handle_request(method: str, path: str, body=None, store=None, now=None):
    """The whole API surface. Returns (status, JSON-able dict).

    Reads go straight to the store; every POST runs inside
    ``store.transact`` so its read-check-write sequence is
    atomic (a lock locally, a Firestore transaction in
    production).
    """
    store = store if store is not None else default_store()
    now = now or datetime.now(timezone.utc)
    tz_name = pantry_timezone()
    today = local_today(now, tz_name)
    parsed = urlparse(path)
    parts = [p for p in parsed.path.split("/") if p]
    query = parse_qs(parsed.query)

    try:
        if method == "POST":
            return store.transact(
                lambda tx: _handle_post(tx, parts, body, now, today))

        if method == "GET" and parts == ["health"]:
            return 200, {"status": "ok", "service": "pantry-stock-api",
                         "timezone": tz_name, "local_date": today.isoformat()}

        if method == "GET" and parts == ["lots"]:
            allocations = store.list_all("allocations")
            lots = [lot_view(lot, allocations, today)
                    for lot in sorted_lots(store.list_all("lots"))]
            item = query.get("item", [None])[0]
            if item:
                lots = [lot for lot in lots if lot["item"].lower() == item.lower()]
            status = query.get("status", [None])[0]
            if status in LOT_STATUSES:
                lots = [lot for lot in lots if lot["status"] == status]
            elif status is not None:
                return _error(400, "status must be " + ", ".join(LOT_STATUSES))
            return 200, {"lots": lots}

        if method == "GET" and len(parts) == 2 and parts[0] == "lots":
            lot = store.get("lots", parts[1])
            if not lot:
                return _error(404, "lot not found")
            return 200, lot_view(lot, store.list_all("allocations"), today)

        if method == "GET" and parts == ["stock"]:
            return 200, {"stock": stock_summary(
                store.list_all("lots"), store.list_all("allocations"), today)}

        if method == "GET" and parts == ["allocations"]:
            views = [allocation_view(a)
                     for a in sorted_allocations(store.list_all("allocations"))]
            status = query.get("status", [None])[0]
            if status in ALLOCATION_STATUSES:
                views = [v for v in views if v["status"] == status]
            elif status is not None:
                return _error(400, "status must be " +
                              ", ".join(ALLOCATION_STATUSES))
            return 200, {"allocations": views}

        if method == "GET" and len(parts) == 2 and parts[0] == "allocations":
            allocation = store.get("allocations", parts[1])
            if not allocation:
                return _error(404, "allocation not found")
            return 200, allocation_view(allocation)

        return _error(404, "not found")
    except ValidationError as exc:
        return _error(400, str(exc))


# Largest request body the local server will read (bytes).
MAX_BODY = 64 * 1024


def serve(port: int | None = None) -> None:  # pragma: no cover - manual run
    pantry_timezone()  # fail fast on a mistyped timezone, before listening
    store = default_store()  # explicit store choice, before listening
    port = port or int(os.environ.get("PORT", "8080"))

    class Handler(BaseHTTPRequestHandler):
        def _send(self, status: int, payload: dict) -> None:
            data = json.dumps(payload).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Security-Policy", "default-src 'none'")
            self.send_header("Referrer-Policy", "no-referrer")
            self.end_headers()
            self.wfile.write(data)

        def _reply(self, method: str) -> None:
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                length = -1
            if length < 0:
                self._send(400, {"error": "invalid Content-Length"})
                return
            if length > MAX_BODY:
                self._send(413, {"error": f"request body exceeds {MAX_BODY} bytes"})
                return
            raw = self.rfile.read(length) if length else b""
            try:
                body = json.loads(raw) if raw else None
            except (json.JSONDecodeError, UnicodeDecodeError):
                self._send(400, {"error": "request body must be valid JSON"})
                return
            status, payload = handle_request(method, self.path, body, store)
            self._send(status, payload)

        def do_GET(self) -> None:
            self._reply("GET")

        def do_POST(self) -> None:
            self._reply("POST")

        def log_message(self, *args) -> None:
            pass

    ThreadingHTTPServer(("0.0.0.0", port), Handler).serve_forever()


if __name__ == "__main__":  # pragma: no cover
    try:
        serve()
    except ValueError as exc:
        print(f"config error: {exc}", file=sys.stderr)
        raise SystemExit(1) from None
