"""Studio class booking API — Cloud Run entry point (day 2).

Cloud Run will run this as a container listening on $PORT and
scaling to zero between requests (deploy wiring is day 4). The
transport stays thin and stdlib-only: ``handle_request`` is the
whole API surface (method, path, JSON body in; status, JSON-able
dict out), so tests exercise it with no server, no credentials
and no network. Running this file directly serves it with
``http.server`` for local poking.

Storage is a seam with three collections, ``classes``,
``bookings`` and ``waitlist``: ``InMemoryStore`` for tests/local runs,
``FirestoreStore`` for the real collections (client imported
lazily, so importing this module never needs GCP libraries or
credentials). Set ``CLASSBOOKING_USE_LOCAL=1`` to force the
in-memory store; ``GCP_PROJECT`` configures Firestore.

Day 2 adds the waitlist: join a full class, position derived
from join order, leave at any time. Promotion is direct, not an
offer with an expiry window: when a cancellation frees a spot,
the head of the queue is booked into it in the same request.
That suits a single studio where the member asked to be next in
line; the trade-off is they may not notice straight away, so an
offer window can still replace this if no-shows show up. Day 3
makes the capacity check transactional — until then the
read-then-write race noted below still applies to promotion too.
"""

from __future__ import annotations

import json
import os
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
    parse_starts_at,
    sorted_classes,
    spots_left,
    validate_booking,
    validate_class,
    waitlist_position,
    with_availability,
    with_positions,
)

COLLECTIONS = ("classes", "bookings", "waitlist")


class InMemoryStore:
    """Dict-backed store; one per process, like Firestore locally.

    Guarded by a lock because serve() uses ThreadingHTTPServer:
    concurrent local requests must not interleave a get/put pair.
    """

    def __init__(self) -> None:
        self._docs: dict[str, dict[str, dict]] = {name: {} for name in COLLECTIONS}
        self._lock = threading.Lock()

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


class FirestoreStore:
    """Firestore ``classes`` + ``bookings`` + ``waitlist``, one doc each.

    ``list_all`` streams a collection and filters in Python: at
    single-studio volume that avoids composite indexes. If the
    studio ever holds thousands of sessions, push the date filter
    into the query. Note the capacity check in handle_request is
    read-then-write; two simultaneous bookings for the last spot
    can both pass it. Day 3 makes that check transactional.
    """

    def __init__(self, client=None, project: str | None = None) -> None:
        if client is None:  # lazy: tests inject a stub instead
            from google.cloud import firestore

            client = firestore.Client(project=project)
        self._collections = {name: client.collection(name) for name in COLLECTIONS}

    def get(self, collection: str, doc_id: str) -> dict | None:
        snapshot = self._collections[collection].document(doc_id).get()
        return snapshot.to_dict() if snapshot.exists else None

    def put(self, collection: str, doc: dict) -> None:
        self._collections[collection].document(doc["id"]).set(doc)

    def list_all(self, collection: str) -> list[dict]:
        return [doc.to_dict() for doc in self._collections[collection].stream()]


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
        existing = store.get("classes", doc["id"])
        if existing:  # idempotent re-create of the same session
            return 200, _availability(store, existing)
        store.put("classes", doc)
        return 201, _availability(store, doc)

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
        doc = store.get("classes", class_id_value)
        if doc is None:
            return 404, {"error": "class not found"}
        try:
            cleaned = validate_booking(body)
        except ValidationError as exc:
            return 400, {"error": str(exc)}
        if parse_starts_at(doc["starts_at"]) <= now:
            return 409, {"error": "class has already started"}
        booking = build_booking(doc, cleaned, now=now)
        existing = store.get("bookings", booking["id"])
        if existing and existing.get("status") == "booked":
            # Duplicate guard: same person, same class, same booking;
            # a retried request never takes a second spot.
            return 200, existing
        # Any free spot belongs to the queue first (e.g. left by a
        # cancellation before this code path existed); only then
        # may a direct booking take what remains.
        _promote_waitlist(store, doc, now=now)
        existing = store.get("bookings", booking["id"])
        if existing and existing.get("status") == "booked":
            return 200, existing  # just promoted from the waitlist
        bookings = store.list_all("bookings")
        if spots_left(doc, bookings) <= 0:
            return 409, {"error": "class is full", "spots_left": 0,
                         "waitlist_available": True}
        # A cancelled booking with the same id rebooks fresh.
        store.put("bookings", booking)
        return 201, booking

    if method == "POST" and path.startswith("/classes/") and path.endswith("/waitlist"):
        class_id_value = path.removeprefix("/classes/").removesuffix("/waitlist")
        if not class_id_value or "/" in class_id_value:
            return 404, {"error": "not found"}
        doc = store.get("classes", class_id_value)
        if doc is None:
            return 404, {"error": "class not found"}
        try:
            cleaned = validate_booking(body)
        except ValidationError as exc:
            return 400, {"error": str(exc)}
        if parse_starts_at(doc["starts_at"]) <= now:
            return 409, {"error": "class has already started"}
        entry = build_waitlist_entry(doc, cleaned, now=now)
        booked = store.get("bookings", build_booking(doc, cleaned, now=now)["id"])
        if booked and booked.get("status") == "booked":
            return 409, {"error": "already booked for this class"}
        existing = store.get("waitlist", entry["id"])
        if existing and existing.get("status") == "waiting":
            position = waitlist_position(store.list_all("waitlist"), doc["id"], entry["id"])
            return 200, {**existing, "position": position}  # duplicate guard
        _promote_waitlist(store, doc, now=now)
        if spots_left(doc, store.list_all("bookings")) > 0 and not active_waitlist(
                store.list_all("waitlist"), doc["id"]):
            return 409, {"error": "spots are available, book directly",
                         "spots_left": spots_left(doc, store.list_all("bookings"))}
        # Rejoining after leaving/promotion starts fresh at the back.
        store.put("waitlist", entry)
        position = waitlist_position(store.list_all("waitlist"), doc["id"], entry["id"])
        return 201, {**entry, "position": position}

    if method == "DELETE" and path.startswith("/waitlist/"):
        entry_id = path.removeprefix("/waitlist/")
        if not entry_id or "/" in entry_id:
            return 404, {"error": "not found"}
        existing = store.get("waitlist", entry_id)
        if existing is None:
            return 404, {"error": "waitlist entry not found"}
        if existing.get("status") != "waiting":
            return 200, existing  # already left/promoted; idempotent
        left = {**existing, "status": "left",
                "left_at": now.astimezone(timezone.utc).isoformat()}
        store.put("waitlist", left)
        return 200, left

    if method == "DELETE" and path.startswith("/bookings/"):
        booking_id_value = path.removeprefix("/bookings/")
        if not booking_id_value or "/" in booking_id_value:
            return 404, {"error": "not found"}
        existing = store.get("bookings", booking_id_value)
        if existing is None:
            return 404, {"error": "booking not found"}
        if existing.get("status") != "booked":
            return 200, existing  # already cancelled; idempotent
        cancelled = {**existing, "status": "cancelled",
                     "cancelled_at": now.astimezone(timezone.utc).isoformat()}
        store.put("bookings", cancelled)
        doc = store.get("classes", existing["class_id"])
        promoted = _promote_waitlist(store, doc, now=now) if doc else []
        return 200, {**cancelled, "promoted": promoted}

    return 404, {"error": "not found"}


_default_store = None


def default_store():
    global _default_store
    if _default_store is None:
        if os.environ.get("CLASSBOOKING_USE_LOCAL") == "1":
            _default_store = InMemoryStore()
        else:
            _default_store = FirestoreStore(project=os.environ.get("GCP_PROJECT"))
    return _default_store


def serve(port: int | None = None) -> None:  # pragma: no cover - manual run
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    store = default_store()

    class Handler(BaseHTTPRequestHandler):
        def _reply(self, method: str) -> None:
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length) if length else b""
            try:
                body = json.loads(raw) if raw else None
            except json.JSONDecodeError:
                body = None
            status, payload = handle_request(method, self.path, body, store)
            data = json.dumps(payload).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self): self._reply("GET")
        def do_POST(self): self._reply("POST")
        def do_DELETE(self): self._reply("DELETE")

    port = port or int(os.environ.get("PORT", "8080"))
    ThreadingHTTPServer(("0.0.0.0", port), Handler).serve_forever()


if __name__ == "__main__":  # pragma: no cover
    serve()
