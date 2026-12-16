"""Clinic waitlist API — Cloud Run entry point (day 2: offer flow).

Cloud Run runs a container that listens on $PORT; day 4 adds the
Dockerfile and deploy.sh. Day 1 keeps the transport thin and
stdlib-only: ``handle_request`` is the whole API surface (method,
path, query, JSON body in; status, JSON-able dict out), so tests
exercise it with no server, no credentials and no network. Running
this file directly serves it with ``http.server`` for local poking.

Storage is a seam: ``InMemoryStore`` for tests/local runs,
``FirestoreStore`` for the real collection (client imported lazily,
so importing this module never needs GCP libraries or credentials).
Set ``WAITLIST_USE_LOCAL=1`` to force the in-memory store.
"""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from urllib.parse import parse_qs, urlparse

from waitlist import (
    SERVICES,
    ValidationError,
    build_entry,
    make_offer,
    next_waiting,
    offer_expired,
    position_of,
    queue_for,
    validate_join,
    validate_offer,
    with_positions,
)


class InMemoryStore:
    """Dict-backed store; one per process, like Firestore locally."""

    def __init__(self) -> None:
        self._entries: dict[str, dict] = {}

    def get(self, entry_id: str) -> dict | None:
        entry = self._entries.get(entry_id)
        return dict(entry) if entry else None

    def put(self, entry: dict) -> None:
        self._entries[entry["id"]] = dict(entry)

    def list_all(self) -> list[dict]:
        return [dict(e) for e in self._entries.values()]


class FirestoreStore:
    """Firestore ``waitlist`` collection, one document per entry.

    ``list_all`` streams the collection and filters in Python
    (see waitlist.queue_for): at single-clinic volume that avoids
    needing a composite index on service+preferred_date+status.
    If the clinic ever holds thousands of waiting entries, add the
    index and push the filter into the query.
    """

    def __init__(self, client=None, collection: str = "waitlist") -> None:
        if client is None:  # lazy: tests inject a stub instead
            from google.cloud import firestore

            client = firestore.Client()
        self._collection = client.collection(collection)

    def get(self, entry_id: str) -> dict | None:
        snapshot = self._collection.document(entry_id).get()
        return snapshot.to_dict() if snapshot.exists else None

    def put(self, entry: dict) -> None:
        self._collection.document(entry["id"]).set(entry)

    def list_all(self) -> list[dict]:
        return [doc.to_dict() for doc in self._collection.stream()]


def _public(entry: dict, position: int | None) -> dict:
    return {**entry, "position": position}


def handle_request(
    method: str,
    raw_path: str,
    body: object,
    store,
    *,
    now: datetime | None = None,
) -> tuple[int, dict]:
    now = now or datetime.now(timezone.utc)
    parsed = urlparse(raw_path)
    path = parsed.path.rstrip("/") or "/"
    query = {k: v[0] for k, v in parse_qs(parsed.query).items()}

    if method == "GET" and path == "/health":
        return 200, {"status": "ok", "service": "waitlist-api"}

    if method == "POST" and path == "/waitlist":
        try:
            cleaned = validate_join(body, today=now.date())
        except ValidationError as exc:
            return 400, {"error": str(exc)}
        entry = build_entry(cleaned, now=now)
        existing = store.get(entry["id"])
        if existing and existing.get("status") == "waiting":
            # Idempotent re-join: same person, same queue, same place.
            return 200, _public(existing, position_of(store.list_all(), existing))
        # A cancelled/booked entry with the same id rejoins fresh:
        # new joined_at puts them at the back, where they belong.
        store.put(entry)
        return 201, _public(entry, position_of(store.list_all(), entry))

    if method == "GET" and path == "/waitlist":
        service = query.get("service")
        preferred_date = query.get("preferred_date")
        if service not in SERVICES:
            return 400, {"error": f"service must be one of: {', '.join(SERVICES)}"}
        if not preferred_date:
            return 400, {"error": "preferred_date query parameter is required"}
        queue = with_positions(queue_for(store.list_all(), service, preferred_date))
        return 200, {"service": service, "preferred_date": preferred_date,
                     "waiting": queue, "count": len(queue)}

    if method == "DELETE" and path.startswith("/waitlist/"):
        entry_id = path.removeprefix("/waitlist/")
        if not entry_id or "/" in entry_id:
            return 404, {"error": "not found"}
        existing = store.get(entry_id)
        if existing is None:
            return 404, {"error": "waitlist entry not found"}
        if existing.get("status") not in ("waiting", "offered"):
            return 200, _public(existing, None)  # already out; idempotent
        cancelled = {**existing, "status": "cancelled",
                     "cancelled_at": now.astimezone(timezone.utc).isoformat()}
        store.put(cancelled)
        return 200, _public(cancelled, None)

    # Day 2 offer flow: offer -> accept (booked) / decline /
    # expire, each step moving reception to the next person.
    if method == "POST" and path.startswith("/waitlist/"):
        parts = path.removeprefix("/waitlist/").split("/")
        if len(parts) != 2 or parts[1] not in ("offer", "accept", "decline"):
            return 404, {"error": "not found"}
        entry_id, action = parts
        existing = store.get(entry_id)
        if existing is None:
            return 404, {"error": "waitlist entry not found"}
        # Lazy expiry first: a lapsed offer is out of the queue
        # before any action is judged against it.
        if offer_expired(existing, now=now):
            expired = {**existing, "status": "expired",
                       "expired_at": now.astimezone(timezone.utc).isoformat()}
            store.put(expired)
            nxt = next_waiting(store.list_all(), expired)
            return 409, {"error": "offer has expired", "entry": _public(expired, None),
                         "next": _public(nxt, 1) if nxt else None}
        if action == "offer":
            if existing.get("status") != "waiting":
                return 409, {"error": f"entry is {existing.get('status')}, not waiting"}
            head = next_waiting(store.list_all(), existing)
            if head is None or head["id"] != entry_id:
                return 409, {"error": "only the head of the queue can be offered a slot",
                             "next": _public(head, 1) if head else None}
            try:
                minutes = validate_offer(body)
            except ValidationError as exc:
                return 400, {"error": str(exc)}
            offered = make_offer(existing, now=now, minutes=minutes)
            store.put(offered)
            return 200, _public(offered, None)
        # accept / decline both need a live offer.
        if existing.get("status") != "offered":
            return 409, {"error": f"entry is {existing.get('status')}, not offered"}
        if action == "accept":
            booked = {**existing, "status": "booked",
                      "booked_at": now.astimezone(timezone.utc).isoformat()}
            store.put(booked)
            return 200, _public(booked, None)
        declined = {**existing, "status": "declined",
                    "declined_at": now.astimezone(timezone.utc).isoformat()}
        store.put(declined)
        nxt = next_waiting(store.list_all(), declined)
        return 200, {"entry": _public(declined, None),
                     "next": _public(nxt, 1) if nxt else None}

    return 404, {"error": "not found"}


_default_store = None


def default_store():
    global _default_store
    if _default_store is None:
        if os.environ.get("WAITLIST_USE_LOCAL") == "1":
            _default_store = InMemoryStore()
        else:
            _default_store = FirestoreStore()
    return _default_store


def serve(port: int | None = None) -> None:  # pragma: no cover - manual run
    from http.server import BaseHTTPRequestHandler, HTTPServer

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
        def log_message(self, *args): pass

    HTTPServer(("0.0.0.0", port or int(os.environ.get("PORT", "8080"))), Handler).serve_forever()


if __name__ == "__main__":  # pragma: no cover
    serve()
