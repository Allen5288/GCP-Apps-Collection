"""Clinic waitlist API — Cloud Run entry point (day 4: deploy wiring).

Cloud Run runs the Dockerfile container, which listens on $PORT
and scales to zero between requests (deploy.sh). Environment
config is validated at startup by config.load_config, so a bad
PORT or WAITLIST_USE_LOCAL stops the container with a named error
instead of serving wrongly. The transport stays thin and stdlib-only:
``handle_request`` is the whole API surface (method, path, query,
JSON body in; status, JSON-able dict out), so tests exercise it
with no server, no credentials and no network. Running this file
directly serves it with ``http.server`` for local poking.

Storage is a seam: ``InMemoryStore`` for tests/local runs,
``FirestoreStore`` for the real collection (client imported lazily,
so importing this module never needs GCP libraries or credentials).
Set ``WAITLIST_USE_LOCAL=1`` to force the in-memory store;
``WAITLIST_COLLECTION`` and ``GCP_PROJECT`` configure Firestore
(see config.py). deploy.sh never sets WAITLIST_USE_LOCAL, so a
deployed service cannot quietly run on the in-memory store.

Day 3 sweeps expiry lazily at the start of each waitlist request:
entries whose preferred date has passed and offers whose window
has lapsed are marked expired before the request is judged, so a
stale head never blocks the queue and a lapsed offer frees the
next person without anyone touching the lapsed entry. At most one
active offer per service+date is enforced on the offer route.
"""

from __future__ import annotations

import json
import threading
from datetime import datetime, timezone
from urllib.parse import parse_qs, urlparse

from config import Config, ConfigError, load_config
from waitlist import (
    EXPIRED_OFFER_LAPSED,
    EXPIRED_PREFERRED_DATE_PASSED,
    SERVICES,
    ValidationError,
    active_offer,
    build_entry,
    expire_entry,
    is_stale,
    make_offer,
    next_waiting,
    offer_expired,
    position_of,
    queue_for,
    sweep_expired,
    validate_join,
    validate_offer,
    with_positions,
)


class InMemoryStore:
    """Dict-backed store; one per process, like Firestore locally.

    Guarded by a lock because serve() uses ThreadingHTTPServer:
    concurrent local requests must not interleave a get/put pair.
    """

    def __init__(self) -> None:
        self._entries: dict[str, dict] = {}
        self._lock = threading.Lock()

    def get(self, entry_id: str) -> dict | None:
        with self._lock:
            entry = self._entries.get(entry_id)
            return dict(entry) if entry else None

    def put(self, entry: dict) -> None:
        with self._lock:
            self._entries[entry["id"]] = dict(entry)

    def list_all(self) -> list[dict]:
        with self._lock:
            return [dict(e) for e in self._entries.values()]


class FirestoreStore:
    """Firestore ``waitlist`` collection, one document per entry.

    ``list_all`` streams the collection and filters in Python
    (see waitlist.queue_for): at single-clinic volume that avoids
    needing a composite index on service+preferred_date+status.
    If the clinic ever holds thousands of waiting entries, add the
    index and push the filter into the query. The day 3 sweep
    rides on the same ``list_all``: one stream per request, then
    a ``put`` only for entries that actually expire.
    """

    def __init__(
        self,
        client=None,
        collection: str = "waitlist",
        project: str | None = None,
    ) -> None:
        if client is None:  # lazy: tests inject a stub instead
            from google.cloud import firestore

            # project=None lets the client discover it (on Cloud
            # Run, the service's own project); deploy.sh sets
            # GCP_PROJECT explicitly so the target is never a guess.
            client = firestore.Client(project=project)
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


def _sweep(store, now: datetime) -> None:
    """Persist lazy expiry: stale dates and lapsed offers."""
    for updated in sweep_expired(store.list_all(), now=now):
        store.put(updated)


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
        # Sweep first: a lapsed offer held by this same person
        # expires here, so rejoining is a fresh entry at the back
        # rather than an idempotent return of the offered entry.
        _sweep(store, now)
        entry = build_entry(cleaned, now=now)
        existing = store.get(entry["id"])
        if existing and existing.get("status") == "waiting":
            # Idempotent re-join: same person, same queue, same place.
            return 200, _public(existing, position_of(store.list_all(), existing))
        # A cancelled/booked/expired entry with the same id rejoins
        # fresh: new joined_at puts them at the back, where they belong.
        store.put(entry)
        return 201, _public(entry, position_of(store.list_all(), entry))

    if method == "GET" and path == "/waitlist":
        service = query.get("service")
        preferred_date = query.get("preferred_date")
        if service not in SERVICES:
            return 400, {"error": f"service must be one of: {', '.join(SERVICES)}"}
        if not preferred_date:
            return 400, {"error": "preferred_date query parameter is required"}
        _sweep(store, now)
        entries = store.list_all()
        queue = with_positions(queue_for(entries, service, preferred_date))
        offered = active_offer(entries, service, preferred_date, now=now)
        return 200, {"service": service, "preferred_date": preferred_date,
                     "waiting": queue, "count": len(queue),
                     "offered": _public(offered, None) if offered else None}

    if method == "DELETE" and path.startswith("/waitlist/"):
        entry_id = path.removeprefix("/waitlist/")
        if not entry_id or "/" in entry_id:
            return 404, {"error": "not found"}
        _sweep(store, now)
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
    # Day 3 adds: stale entries expire, one active offer per
    # service+date, and a lapsed offer frees the next person.
    if method == "POST" and path.startswith("/waitlist/"):
        parts = path.removeprefix("/waitlist/").split("/")
        if len(parts) != 2 or parts[1] not in ("offer", "accept", "decline"):
            return 404, {"error": "not found"}
        entry_id, action = parts
        existing = store.get(entry_id)
        if existing is None:
            return 404, {"error": "waitlist entry not found"}
        # Lazy expiry of the target first, with a specific answer:
        # a stale entry or a lapsed offer is out of the queue
        # before any action is judged against it, and the
        # response names who is next.
        if is_stale(existing, today=now.date()):
            expired = expire_entry(
                existing, now=now, reason=EXPIRED_PREFERRED_DATE_PASSED)
            store.put(expired)
            _sweep(store, now)
            nxt = next_waiting(store.list_all(), expired)
            return 409, {"error": "preferred date has passed",
                         "entry": _public(expired, None),
                         "next": _public(nxt, 1) if nxt else None}
        if offer_expired(existing, now=now):
            expired = expire_entry(existing, now=now, reason=EXPIRED_OFFER_LAPSED)
            store.put(expired)
            _sweep(store, now)
            nxt = next_waiting(store.list_all(), expired)
            return 409, {"error": "offer has expired", "entry": _public(expired, None),
                         "next": _public(nxt, 1) if nxt else None}
        # Then sweep everyone else, so a lapsed offer elsewhere in
        # this queue frees the head before this action is judged.
        _sweep(store, now)
        existing = store.get(entry_id)
        if action == "offer":
            if existing.get("status") != "waiting":
                return 409, {"error": f"entry is {existing.get('status')}, not waiting"}
            offered = active_offer(
                store.list_all(), existing["service"],
                existing["preferred_date"], now=now)
            if offered is not None:
                return 409, {
                    "error": "an offer is already active for this service and date",
                    "offered": _public(offered, None),
                }
            head = next_waiting(store.list_all(), existing)
            if head is None or head["id"] != entry_id:
                return 409, {"error": "only the head of the queue can be offered a slot",
                             "next": _public(head, 1) if head else None}
            try:
                minutes = validate_offer(body)
            except ValidationError as exc:
                return 400, {"error": str(exc)}
            offered_entry = make_offer(existing, now=now, minutes=minutes)
            store.put(offered_entry)
            return 200, _public(offered_entry, None)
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


def default_store(config: Config | None = None):
    """The process-wide store, built from validated config.

    Tests pass their own store to handle_request and never touch
    this; serve() passes the config it validated at startup.
    """
    global _default_store
    if _default_store is None:
        cfg = config or load_config()
        if cfg.use_local:
            _default_store = InMemoryStore()
        else:
            _default_store = FirestoreStore(
                collection=cfg.collection, project=cfg.project
            )
    return _default_store


# Largest request body the local server will read (bytes).
MAX_BODY = 64 * 1024


def serve(port: int | None = None) -> None:  # pragma: no cover - manual run
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    # Validate env config first: a bad PORT / WAITLIST_USE_LOCAL /
    # WAITLIST_COLLECTION / GCP_PROJECT fails here, naming the
    # variable, before anything listens.
    config = load_config()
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
        def log_message(self, *args): pass

    # Threading: Cloud Run may send concurrent requests to one
    # instance (deploy.sh sets --concurrency), and a single-threaded
    # HTTPServer would serialise them behind one Firestore stream.
    ThreadingHTTPServer(("0.0.0.0", port or config.port), Handler).serve_forever()


if __name__ == "__main__":  # pragma: no cover
    try:
        serve()
    except ConfigError as exc:
        raise SystemExit(f"config error: {exc}") from None
