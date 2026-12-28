"""Studio class booking API — Cloud Run entry point (day 4).

Cloud Run runs this as a container listening on $PORT and scaling
to zero between requests (Dockerfile + deploy.sh, day 4; nothing
has actually been deployed). The
transport stays thin and stdlib-only: ``handle_request`` is the
whole API surface (method, path, JSON body in; status, JSON-able
dict out), so tests exercise it with no server, no credentials
and no network. Running this file directly serves it with
``http.server`` for local poking.

Storage is a seam with three collections, ``classes``,
``bookings`` and ``waitlist``: ``InMemoryStore`` for tests/local runs,
``FirestoreStore`` for the real collections (client imported
lazily, so importing this module never needs GCP libraries or
credentials). Environment config is validated at startup by
config.load_config, so a bad PORT / CLASSBOOKING_USE_LOCAL /
collection prefix stops the container naming the variable instead
of silently selecting the wrong store (see config.py). deploy.sh
never sets CLASSBOOKING_USE_LOCAL, so a deployed service always
uses Firestore, with collections prefixed ``classbooking_`` so
they cannot collide with other cases in the same project.

Day 2 adds the waitlist: join a full class, position derived
from join order, leave at any time. Promotion is direct, not an
offer with an expiry window: when a cancellation frees a spot,
the head of the queue is booked into it in the same request.
That suits a single studio where the member asked to be next in
line; the trade-off is they may not notice straight away, so an
offer window can still replace this if no-shows show up.

Day 3 closes the read-then-write race from days 1-2: every
mutating request runs inside ``store.transact(...)``, so the
capacity check, the booking write, waitlist promotion and the
class document's ``booking_version`` bump commit together or
not at all. Two members racing for the last spot can no longer
both pass the check — locally a lock serialises them, in
Firestore the version bump makes the losing transaction retry
and re-decide against fresh data (usually a clean 409).
"""

from __future__ import annotations

import copy
import json
import threading
from datetime import datetime, timezone
from urllib.parse import parse_qs, urlparse

from booking import (
    ValidationError,
    active_bookings,
    active_waitlist,
    build_booking,
    build_class,
    build_waitlist_entry,
    bump_booking_version,
    parse_starts_at,
    sorted_classes,
    spots_left,
    validate_booking,
    validate_class,
    waitlist_position,
    with_availability,
    with_positions,
)

from config import Config, ConfigError, load_config

COLLECTIONS = ("classes", "bookings", "waitlist")


class InMemoryStore:
    """Dict-backed store; one per process, like Firestore locally.

    Guarded by a re-entrant lock because serve() uses
    ThreadingHTTPServer. ``transact`` holds the lock for the
    whole read-check-write sequence — that is what makes the
    capacity check atomic locally, the same guarantee a
    Firestore transaction gives in production — and rolls the
    dicts back if the work raises, so a half-applied booking
    plus promotion can never be left behind.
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
    """Transactional view of the three collections.

    Reads go through the Firestore transaction and are cached,
    so repeated reads in one request see one snapshot. Writes
    are buffered and only flushed to the transaction after the
    handler has decided: Firestore requires all reads before
    all writes, and buffering keeps that true even though the
    handler logic interleaves reads and writes (promotion
    writes, then the capacity check reads again — the overlay
    below answers that read from the buffer, not the network).
    If the handler raises, nothing is flushed and the
    transaction commits empty.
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
    """Firestore ``classes`` + ``bookings`` + ``waitlist``, one doc each.

    ``list_all`` streams a collection and filters in Python: at
    single-studio volume that avoids composite indexes. If the
    studio ever holds thousands of sessions, push the date filter
    into the query.

    Day 3: mutating requests run in a real Firestore
    transaction (``transact``). Every booking/waitlist change
    also bumps the class document's ``booking_version`` inside
    the same transaction. That bump is the contention anchor:
    a query read alone would not notice a brand-new booking
    document created by a rival transaction, but both rivals
    read and write the class document, so Firestore aborts and
    retries one of them and it re-decides on fresh data. The
    price is that bookings for one popular class serialise on
    that document — the right trade at studio volume, and the
    reason spots_left stays derived rather than a counter.
    """

    def __init__(self, client=None, project: str | None = None,
                 transactional=None, collection_prefix: str = "") -> None:
        if client is None:  # lazy: tests inject a stub instead
            from google.cloud import firestore

            client = firestore.Client(project=project)
            transactional = transactional or firestore.transactional
        self._client = client
        self._transactional = transactional
        # Day 4: deploy.sh sets a prefix (classbooking_) so the
        # generic names below cannot collide with other cases
        # sharing one project — the waitlist case already owns a
        # bare `waitlist` collection. Locally the prefix is empty.
        self._collections = {
            name: client.collection(f"{collection_prefix}{name}")
            for name in COLLECTIONS
        }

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
        tx view and return a value — no outside side effects.
        The handler functions in this module satisfy that.
        """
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


def _touch_class(tx, class_doc) -> None:
    """Bump booking_version: the transaction contention anchor.

    Call once per mutating request that changed bookings or the
    waitlist for this class. A request that changed nothing
    (duplicate booking, full-class 409 with no promotion) does
    not touch, so read-only outcomes add no contention.
    """
    if class_doc is not None:
        tx.put("classes", bump_booking_version(class_doc))


def _promote_waitlist(store, doc, *, now):
    """Book the head of the queue into each free spot; return promotions.

    Direct promotion (see module docstring): the freed spot goes
    to the longest-waiting member immediately, so active bookings
    never exceed capacity and nobody can jump the queue by booking
    in the gap. A class that has already started promotes nobody.
    """
    promoted = []
    if parse_starts_at(doc["starts_at"]) <= now:
        return promoted
    while spots_left(doc, store.list_all("bookings")) > 0:
        queue = active_waitlist(store.list_all("waitlist"), doc["id"])
        if not queue:
            break
        head = queue[0]
        booking = build_booking(doc, {"name": head["name"], "email": head["email"]}, now=now)
        existing = store.get("bookings", booking["id"])
        if existing and existing.get("status") == "booked":
            # Already holds a spot (should not happen via the API);
            # drop them from the queue rather than double-book.
            store.put("waitlist", {**head, "status": "promoted",
                                   "promoted_at": now.astimezone(timezone.utc).isoformat(),
                                   "booking_id": existing["id"]})
            continue
        store.put("bookings", booking)
        store.put("waitlist", {**head, "status": "promoted",
                               "promoted_at": now.astimezone(timezone.utc).isoformat(),
                               "booking_id": booking["id"]})
        promoted.append(booking)
    return promoted


def _availability(store, doc):
    payload = with_availability(doc, store.list_all("bookings"))
    payload["waitlist_count"] = len(active_waitlist(store.list_all("waitlist"), doc["id"]))
    return payload


def handle_request(method, raw_path, body, store, *, now=None):
    now = now or datetime.now(timezone.utc)
    parsed = urlparse(raw_path)
    path = parsed.path.rstrip("/") or "/"
    query = {k: v[0] for k, v in parse_qs(parsed.query).items()}

    if method == "GET" and path == "/health":
        return 200, {"status": "ok", "service": "class-booking-api"}

    if method == "POST" and path == "/classes":
        try:
            cleaned = validate_class(body, now=now)
        except ValidationError as exc:
            return 400, {"error": str(exc)}
        doc = build_class(cleaned, now=now)

        def create(tx):
            existing = tx.get("classes", doc["id"])
            if existing:  # idempotent re-create of the same session
                return 200, _availability(tx, existing)
            tx.put("classes", doc)
            return 201, _availability(tx, doc)

        return store.transact(create)

    if method == "GET" and path == "/classes":
        on_date = query.get("date")
        if on_date is not None:
            try:
                datetime.strptime(on_date, "%Y-%m-%d")
            except ValueError:
                return 400, {"error": "date must be YYYY-MM-DD"}
        classes = [_availability(store, c)
                   for c in sorted_classes(store.list_all("classes"), on_date=on_date)]
        return 200, {"classes": classes, "count": len(classes)}

    if method == "GET" and path.startswith("/classes/"):
        parts = path.removeprefix("/classes/").split("/")
        doc = store.get("classes", parts[0]) if parts[0] else None
        if doc is None:
            return 404, {"error": "class not found"}
        if len(parts) == 1:
            return 200, _availability(store, doc)
        if len(parts) == 2 and parts[1] == "waitlist":
            queue = with_positions(active_waitlist(store.list_all("waitlist"), doc["id"]))
            return 200, {"class_id": doc["id"], "waitlist": queue, "count": len(queue),
                         "spots_left": spots_left(doc, store.list_all("bookings"))}
        if len(parts) == 2 and parts[1] == "bookings":
            bookings = active_bookings(store.list_all("bookings"), doc["id"])
            return 200, {"class_id": doc["id"], "bookings": bookings,
                         "count": len(bookings),
                         "spots_left": spots_left(doc, store.list_all("bookings"))}
        return 404, {"error": "not found"}

    if method == "POST" and path.startswith("/classes/") and path.endswith("/bookings"):
        class_id_value = path.removeprefix("/classes/").removesuffix("/bookings")
        if not class_id_value or "/" in class_id_value:
            return 404, {"error": "not found"}
        try:
            cleaned = validate_booking(body)
        except ValidationError as exc:
            return 400, {"error": str(exc)}

        def book(tx):
            # Whole check-and-book in one transaction: the class
            # read, capacity check, promotion and booking write
            # commit together, so the last spot is sold once.
            doc = tx.get("classes", class_id_value)
            if doc is None:
                return 404, {"error": "class not found"}
            if parse_starts_at(doc["starts_at"]) <= now:
                return 409, {"error": "class has already started"}
            booking = build_booking(doc, cleaned, now=now)
            existing = tx.get("bookings", booking["id"])
            if existing and existing.get("status") == "booked":
                # Duplicate guard: same person, same class, same
                # booking; a retried request never takes a
                # second spot, and changes nothing.
                return 200, existing
            # Any free spot belongs to the queue first (e.g. left
            # by a cancellation before this code path existed);
            # only then may a direct booking take what remains.
            promoted = _promote_waitlist(tx, doc, now=now)
            existing = tx.get("bookings", booking["id"])
            if existing and existing.get("status") == "booked":
                _touch_class(tx, doc)
                return 200, existing  # just promoted from the waitlist
            if spots_left(doc, tx.list_all("bookings")) <= 0:
                if promoted:  # promotion still commits with the 409
                    _touch_class(tx, doc)
                return 409, {"error": "class is full", "spots_left": 0,
                             "waitlist_available": True}
            # A cancelled booking with the same id rebooks fresh.
            tx.put("bookings", booking)
            _touch_class(tx, doc)
            return 201, booking

        return store.transact(book)

    if method == "POST" and path.startswith("/classes/") and path.endswith("/waitlist"):
        class_id_value = path.removeprefix("/classes/").removesuffix("/waitlist")
        if not class_id_value or "/" in class_id_value:
            return 404, {"error": "not found"}
        try:
            cleaned = validate_booking(body)
        except ValidationError as exc:
            return 400, {"error": str(exc)}

        def join(tx):
            # Joining races with cancellation/promotion for the
            # same class, so it takes the same transaction and
            # the same booking_version anchor.
            doc = tx.get("classes", class_id_value)
            if doc is None:
                return 404, {"error": "class not found"}
            if parse_starts_at(doc["starts_at"]) <= now:
                return 409, {"error": "class has already started"}
            entry = build_waitlist_entry(doc, cleaned, now=now)
            booked = tx.get("bookings", build_booking(doc, cleaned, now=now)["id"])
            if booked and booked.get("status") == "booked":
                return 409, {"error": "already booked for this class"}
            existing = tx.get("waitlist", entry["id"])
            if existing and existing.get("status") == "waiting":
                position = waitlist_position(tx.list_all("waitlist"), doc["id"], entry["id"])
                return 200, {**existing, "position": position}  # duplicate guard
            promoted = _promote_waitlist(tx, doc, now=now)
            if spots_left(doc, tx.list_all("bookings")) > 0 and not active_waitlist(
                    tx.list_all("waitlist"), doc["id"]):
                if promoted:  # promotion still commits with the 409
                    _touch_class(tx, doc)
                return 409, {"error": "spots are available, book directly",
                             "spots_left": spots_left(doc, tx.list_all("bookings"))}
            # Rejoining after leaving/promotion starts fresh at the back.
            tx.put("waitlist", entry)
            _touch_class(tx, doc)
            position = waitlist_position(tx.list_all("waitlist"), doc["id"], entry["id"])
            return 201, {**entry, "position": position}

        return store.transact(join)

    if method == "DELETE" and path.startswith("/waitlist/"):
        entry_id = path.removeprefix("/waitlist/")
        if not entry_id or "/" in entry_id:
            return 404, {"error": "not found"}
        def leave(tx):
            existing = tx.get("waitlist", entry_id)
            if existing is None:
                return 404, {"error": "waitlist entry not found"}
            if existing.get("status") != "waiting":
                return 200, existing  # already left/promoted; idempotent
            left = {**existing, "status": "left",
                    "left_at": now.astimezone(timezone.utc).isoformat()}
            tx.put("waitlist", left)
            _touch_class(tx, tx.get("classes", existing["class_id"]))
            return 200, left

        return store.transact(leave)

    if method == "DELETE" and path.startswith("/bookings/"):
        booking_id_value = path.removeprefix("/bookings/")
        if not booking_id_value or "/" in booking_id_value:
            return 404, {"error": "not found"}
        def cancel(tx):
            # Cancel + promote is one transaction: the freed spot
            # and the head-of-queue booking land together, so no
            # direct booking can slip into the gap and the spot
            # is never both free and promised.
            existing = tx.get("bookings", booking_id_value)
            if existing is None:
                return 404, {"error": "booking not found"}
            if existing.get("status") != "booked":
                return 200, existing  # already cancelled; idempotent
            cancelled = {**existing, "status": "cancelled",
                         "cancelled_at": now.astimezone(timezone.utc).isoformat()}
            tx.put("bookings", cancelled)
            doc = tx.get("classes", existing["class_id"])
            promoted = _promote_waitlist(tx, doc, now=now) if doc else []
            _touch_class(tx, doc)
            return 200, {**cancelled, "promoted": promoted}

        return store.transact(cancel)

    return 404, {"error": "not found"}


_default_store = None


def default_store(config: Config | None = None):
    """The process-wide store, built from validated config.

    A bad env var raises ConfigError here, at startup, naming the
    variable — never a silent fall-back to the wrong store.
    """
    global _default_store
    if _default_store is None:
        cfg = config or load_config()
        if cfg.use_local:
            _default_store = InMemoryStore()
        else:
            _default_store = FirestoreStore(
                project=cfg.project,
                collection_prefix=cfg.collection_prefix,
            )
    return _default_store


# Largest request body the local server will read (bytes).
MAX_BODY = 64 * 1024


def serve(port: int | None = None) -> None:  # pragma: no cover - manual run
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    config = load_config()  # fail fast, before listening
    store = default_store(config)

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

        def do_GET(self): self._reply("GET")
        def do_POST(self): self._reply("POST")
        def do_DELETE(self): self._reply("DELETE")

    ThreadingHTTPServer(
        ("0.0.0.0", port or config.port), Handler
    ).serve_forever()


if __name__ == "__main__":  # pragma: no cover
    import sys

    try:
        serve()
    except ConfigError as exc:
        print(f"config error: {exc}", file=sys.stderr)
        raise SystemExit(1) from None
