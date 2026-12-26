"""Community tool library hire desk — Cloud Run entry point (day 2).

Day 2 of 5: reservations on top of the day-1 hire desk. Nothing is deployed: no image, no Cloud Run service,
no Firestore collection. The transport is stdlib-only, like the
earlier cases in this collection: ``handle_request`` is the whole
API surface (method, path, JSON body in; status, JSON-able dict
out), so tests exercise it with no server, no credentials and no
network. Running this file directly serves it with ``http.server``
for local poking.

Storage is a seam over three collections, ``tools``, ``hires``
and ``reservations``:
``InMemoryStore`` for tests/local runs, ``FirestoreStore`` for the
real collections (client imported lazily, so importing this module
never needs GCP libraries or credentials). Collections are
prefixed ``toolhire_`` by default so they cannot collide with the
earlier cases in the same project.

Honest limit, unchanged from day 1 and now covering reservations
too: checkout and reservation are read-check-write without a
transaction, so two desks acting at the same instant could both
pass the overlap check. Closing that race transactionally is day 3
of the plan, the same order the class booking case used.
Deterministic ids already make retried requests safe; they do not
stop two different members racing.
"""

from __future__ import annotations

import json
import os
import threading
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from hire import (
    ValidationError,
    active_hire_for,
    build_hire,
    build_reservation,
    build_tool,
    hire_view,
    parse_instant,
    reservation_conflict,
    reservation_view,
    sorted_hires,
    sorted_reservations,
    sorted_tools,
    validate_hire,
    validate_reservation,
    validate_tool,
    with_status,
)

COLLECTIONS = ("tools", "hires", "reservations")
DEFAULT_PREFIX = "toolhire_"


class InMemoryStore:
    """Dict-backed store; one per process, like Firestore locally."""

    def __init__(self) -> None:
        self._docs: dict[str, dict[str, dict]] = {name: {} for name in COLLECTIONS}
        self._lock = threading.RLock()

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
    """Firestore-backed store; client imported lazily on first use.

    Not exercised by the tests and not run against a real project.
    Day 4 adds the deploy wiring and fail-fast env validation;
    until then a missing GCP_PROJECT simply selects the in-memory
    store in ``default_store`` — convenient locally, and exactly
    the silent fallback day 4 removes before anything deploys.
    """

    def __init__(self, project: str, prefix: str = DEFAULT_PREFIX) -> None:
        self._project = project
        self._prefix = prefix
        self._client = None

    def _collection(self, name: str):
        if self._client is None:
            from google.cloud import firestore  # lazy: tests never import this

            self._client = firestore.Client(project=self._project)
        return self._client.collection(f"{self._prefix}{name}")

    def get(self, collection: str, doc_id: str) -> dict | None:
        snapshot = self._collection(collection).document(doc_id).get()
        return snapshot.to_dict() if snapshot.exists else None

    def put(self, collection: str, doc: dict) -> None:
        self._collection(collection).document(doc["id"]).set(doc)

    def list_all(self, collection: str) -> list[dict]:
        return [snap.to_dict() for snap in self._collection(collection).stream()]


def default_store():
    if os.environ.get("TOOLHIRE_USE_LOCAL") == "1" or not os.environ.get("GCP_PROJECT"):
        return InMemoryStore()
    prefix = os.environ.get("TOOLHIRE_COLLECTION_PREFIX", DEFAULT_PREFIX)
    return FirestoreStore(os.environ["GCP_PROJECT"], prefix)


def _error(status: int, message: str) -> tuple[int, dict]:
    return status, {"error": message}


def handle_request(method: str, path: str, body=None, store=None, now=None):
    """The whole API surface. Returns (status, JSON-able dict)."""
    store = store if store is not None else default_store()
    now = now or datetime.now(timezone.utc)
    parsed = urlparse(path)
    parts = [p for p in parsed.path.split("/") if p]
    query = parse_qs(parsed.query)

    try:
        if method == "GET" and parts == ["health"]:
            return 200, {"status": "ok", "service": "tool-hire-api"}

        if method == "POST" and parts == ["tools"]:
            tool = build_tool(validate_tool(body), now)
            existing = store.get("tools", tool["id"])
            if existing:
                return 200, with_status(existing, store.list_all("hires"), now,
                                        store.list_all("reservations"))
            store.put("tools", tool)
            return 201, with_status(tool, [], now)

        if method == "GET" and parts == ["tools"]:
            hires = store.list_all("hires")
            reservations = store.list_all("reservations")
            tools = [with_status(t, hires, now, reservations)
                     for t in sorted_tools(store.list_all("tools"))]
            status = query.get("status", [None])[0]
            if status in ("available", "on_hire"):
                tools = [t for t in tools if t["status"] == status]
            elif status is not None:
                return _error(400, "status must be available or on_hire")
            return 200, {"tools": tools}

        if method == "GET" and len(parts) == 2 and parts[0] == "tools":
            tool = store.get("tools", parts[1])
            if not tool:
                return _error(404, "tool not found")
            return 200, with_status(tool, store.list_all("hires"), now,
                                    store.list_all("reservations"))

        if method == "POST" and parts == ["hires"]:
            fields = validate_hire(body, now)
            tool = store.get("tools", fields["tool_id"])
            if not tool:
                return _error(404, "tool not found")
            hire = build_hire(fields, now)
            existing = store.get("hires", hire["id"])
            if existing:
                return 200, hire_view(existing, tool, now)
            if active_hire_for(tool["id"], store.list_all("hires")):
                return _error(409, "tool is already on hire")
            # A walk-in checkout must not steal a booked window: if
            # [now, due_at) overlaps someone else's reservation it is
            # a 409. The reserver themselves may pick up (early is
            # fine); their reservation is then fulfilled by this hire
            # so it stops blocking on its own -- the hire blocks now.
            reservations = store.list_all("reservations")
            conflict = reservation_conflict(
                tool["id"], now, fields["due_at"], [], reservations, now)
            own = None
            if conflict:
                if conflict["member_name"].lower() != fields["member_name"].lower():
                    return _error(409, "tool is reserved for part of that window")
                own = store.get("reservations", conflict["id"])
            store.put("hires", hire)
            if own:
                store.put("reservations", {
                    **own, "fulfilled_at": now.isoformat(),
                    "fulfilled_hire_id": hire["id"]})
            return 201, hire_view(hire, tool, now)

        if method == "GET" and parts == ["hires"]:
            tools = {t["id"]: t for t in store.list_all("tools")}
            views = [hire_view(h, tools.get(h["tool_id"]), now)
                     for h in sorted_hires(store.list_all("hires"))]
            status = query.get("status", [None])[0]
            if status in ("active", "overdue", "returned"):
                views = [v for v in views if v["status"] == status]
            elif status is not None:
                return _error(400, "status must be active, overdue or returned")
            return 200, {"hires": views}

        if method == "POST" and len(parts) == 3 and parts[0] == "hires" and parts[2] == "return":
            hire = store.get("hires", parts[1])
            if not hire:
                return _error(404, "hire not found")
            tool = store.get("tools", hire["tool_id"])
            if hire.get("returned_at"):
                return 200, hire_view(hire, tool, now)  # idempotent return
            returned_at = now
            if isinstance(body, dict) and body.get("returned_at"):
                returned_at = parse_instant(body["returned_at"], "returned_at")
            if returned_at < parse_instant(hire["checked_out_at"], "checked_out_at"):
                raise ValidationError("returned_at cannot be before checkout")
            hire = {**hire, "returned_at": returned_at.isoformat()}
            store.put("hires", hire)
            return 200, hire_view(hire, tool, now)

        if method == "POST" and parts == ["reservations"]:
            fields = validate_reservation(body, now)
            tool = store.get("tools", fields["tool_id"])
            if not tool:
                return _error(404, "tool not found")
            reservation = build_reservation(fields, now)
            existing = store.get("reservations", reservation["id"])
            if existing and not existing.get("cancelled_at"):
                return 200, reservation_view(existing, now)
            conflict = reservation_conflict(
                tool["id"], fields["starts_at"], fields["ends_at"],
                store.list_all("hires"), store.list_all("reservations"), now)
            if conflict:
                what = "on hire" if conflict["kind"] == "hire" else "already reserved"
                return _error(409, f"tool is {what} for part of that window")
            # Re-booking the exact window after cancelling revives
            # the same deterministic document instead of a duplicate.
            store.put("reservations", reservation)
            return 201, reservation_view(reservation, now)

        if method == "GET" and parts == ["reservations"]:
            views = [reservation_view(r, now)
                     for r in sorted_reservations(store.list_all("reservations"))]
            tool_id = query.get("tool_id", [None])[0]
            if tool_id:
                views = [v for v in views if v["tool_id"] == tool_id]
            status = query.get("status", [None])[0]
            if status in ("upcoming", "current", "expired", "cancelled", "fulfilled"):
                views = [v for v in views if v["status"] == status]
            elif status is not None:
                return _error(400, "status must be upcoming, current, expired, "
                                   "cancelled or fulfilled")
            return 200, {"reservations": views}

        if method == "GET" and len(parts) == 2 and parts[0] == "reservations":
            reservation = store.get("reservations", parts[1])
            if not reservation:
                return _error(404, "reservation not found")
            return 200, reservation_view(reservation, now)

        if (method == "POST" and len(parts) == 3
                and parts[0] == "reservations" and parts[2] == "cancel"):
            reservation = store.get("reservations", parts[1])
            if not reservation:
                return _error(404, "reservation not found")
            if reservation.get("cancelled_at"):
                return 200, reservation_view(reservation, now)  # idempotent
            if reservation.get("fulfilled_at"):
                return _error(409, "reservation was already fulfilled by a hire")
            if parse_instant(reservation["ends_at"], "ends_at") <= now:
                return _error(409, "reservation has already ended")
            reservation = {**reservation, "cancelled_at": now.isoformat()}
            store.put("reservations", reservation)
            return 200, reservation_view(reservation, now)

        return _error(404, "not found")
    except ValidationError as exc:
        return _error(400, str(exc))


def serve() -> None:  # pragma: no cover - local poking only
    store = default_store()
    port = int(os.environ.get("PORT", "8080"))

    class Handler(BaseHTTPRequestHandler):
        def _reply(self, method: str) -> None:
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length) if length else b""
            try:
                body = json.loads(raw) if raw else None
            except json.JSONDecodeError:
                body = None
            status, payload = handle_request(method, self.path, body, store)
            data = json.dumps(payload).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self) -> None:
            self._reply("GET")

        def do_POST(self) -> None:
            self._reply("POST")

        def log_message(self, *args) -> None:
            pass

    ThreadingHTTPServer(("0.0.0.0", port), Handler).serve_forever()


if __name__ == "__main__":  # pragma: no cover
    serve()
