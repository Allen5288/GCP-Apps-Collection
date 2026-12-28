"""Community tool library hire desk — Cloud Run entry point (day 4).

Day 4 of 5: deploy wiring on top of the day-1 hire desk, day-2
reservations and day-3 transactional checkout. Still nothing is
deployed: no image built, no Cloud Run service, no Firestore
collection, and ``deploy.sh`` has only ever run in ``--dry-run``.
The transport is stdlib-only, like the earlier cases in this
collection: ``handle_request`` is the whole API surface (method,
path, JSON body in; status, JSON-able dict out), so tests
exercise it with no server, no credentials and no network.
Running this file directly serves it with ``http.server``;
``config.load_config`` validates the environment first, so a bad
``PORT`` / ``TOOLHIRE_USE_LOCAL`` / prefix stops startup naming
the variable instead of silently falling back to the wrong store
(the days 1-3 behaviour day 4 removes). Local runs say so:
``TOOLHIRE_USE_LOCAL=1 python3 main.py``.

Storage is a seam over three collections, ``tools``, ``hires``
and ``reservations``: ``InMemoryStore`` for tests/local runs,
``FirestoreStore`` for the real collections (client imported
lazily, so importing this module never needs GCP libraries or
credentials). Collections are prefixed ``toolhire_`` by default
so they cannot collide with the earlier cases in the same
project.

Day 3 closes the read-check-write race from days 1-2: every
mutating request runs inside ``store.transact(...)``, so the
overlap check, the hire/reservation write and the tool
document's ``hire_version`` bump commit together or not at all.
Two desks racing for the same tool can no longer both pass the
check — locally a lock serialises them, in Firestore the version
bump makes the losing transaction retry and re-decide against
fresh data (usually a clean 409). Deterministic ids still make
retried requests safe; the transaction stops two different
members racing, which ids alone never could.
"""

from __future__ import annotations

import copy
import json
import sys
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
    bump_hire_version,
    hire_view,
    parse_instant,
    reservation_conflict,
    reservation_conflicts,
    reservation_view,
    sorted_hires,
    sorted_reservations,
    sorted_tools,
    validate_hire,
    validate_reservation,
    validate_tool,
    with_status,
)

from config import Config, ConfigError, load_config

COLLECTIONS = ("tools", "hires", "reservations")
DEFAULT_PREFIX = "toolhire_"


class InMemoryStore:
    """Dict-backed store; one per process, like Firestore locally.

    Guarded by a re-entrant lock because serve() uses
    ThreadingHTTPServer. ``transact`` holds the lock for the
    whole read-check-write sequence — that is what makes the
    overlap check atomic locally, the same guarantee a
    Firestore transaction gives in production — and rolls the
    dicts back if the work raises, so a half-applied checkout
    plus reservation fulfilment can never be left behind.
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
    fake client. Day 4 wires it for deployment (Dockerfile,
    ``deploy.sh``, fail-fast ``config.py``): the store is chosen
    from validated config in ``default_store``, never by a
    silent fall-back when an env var is missing or mistyped.

    Day 3: mutating requests run in a real Firestore
    transaction (``transact``). Every hire/reservation change
    also bumps the tool document's ``hire_version`` inside the
    same transaction. That bump is the contention anchor: a
    query read alone would not notice a brand-new hire document
    created by a rival transaction, but both rivals read and
    write the tool document, so Firestore aborts and retries one
    of them and it re-decides on fresh data. The price is that
    changes for one popular tool serialise on that document —
    the right trade at library volume, and the reason
    availability stays derived rather than a stored flag.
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
        tx view and return a value — no outside side effects.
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


def _touch_tool(tx, tool) -> None:
    """Bump hire_version: the transaction contention anchor.

    Call once per mutating request that changed hires or
    reservations for this tool. A request that changed nothing
    (retried checkout, overlap 409, idempotent return/cancel)
    does not touch, so read-only outcomes add no contention.
    """
    if tool is not None:
        tx.put("tools", bump_hire_version(tool))


_default_store = None


def default_store(config: Config | None = None):
    """The process-wide store, built from validated config.

    A bad env var raises ConfigError here, at startup, naming
    the variable — never a silent fall-back to the wrong store.
    Firestore unless TOOLHIRE_USE_LOCAL explicitly says local;
    on Cloud Run deploy.sh sets GCP_PROJECT and the prefix and
    never sets TOOLHIRE_USE_LOCAL.
    """
    global _default_store
    if _default_store is None:
        cfg = config or load_config()
        if cfg.use_local:
            _default_store = InMemoryStore()
        else:
            _default_store = FirestoreStore(
                project=cfg.project,
                prefix=cfg.collection_prefix,
            )
    return _default_store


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

            def create(tx):
                existing = tx.get("tools", tool["id"])
                if existing:
                    return 200, with_status(existing, tx.list_all("hires"), now,
                                            tx.list_all("reservations"))
                tx.put("tools", tool)
                return 201, with_status(tool, [], now)

            return store.transact(create)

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
            hire = build_hire(fields, now)

            def checkout(tx):
                # Whole check-and-checkout in one transaction: the
                # overlap check, the hire write, any reservation
                # fulfilment and the hire_version bump commit
                # together, so the same tool cannot go to two
                # members at once.
                tool = tx.get("tools", fields["tool_id"])
                if not tool:
                    return _error(404, "tool not found")
                existing = tx.get("hires", hire["id"])
                if existing:
                    return 200, hire_view(existing, tool, now)
                if active_hire_for(tool["id"], tx.list_all("hires")):
                    return _error(409, "tool is already on hire")
                # A walk-in checkout must not steal a booked window:
                # if [now, due_at) overlaps someone else's reservation
                # it is a 409. The reserver themselves may pick up
                # (early is fine); their reservation is then fulfilled
                # by this hire so it stops blocking on its own -- the
                # hire blocks now.
                reservations = tx.list_all("reservations")
                conflicts = reservation_conflicts(
                    tool["id"], now, fields["due_at"], [], reservations, now)
                own = None
                for conflict in conflicts:
                    if conflict["member_name"].lower() != fields["member_name"].lower():
                        return _error(409, "tool is reserved for part of that window")
                if conflicts:
                    # Only the reserver's own (first) booking is consumed;
                    # any further own overlapping booking keeps blocking.
                    if len(conflicts) > 1:
                        return _error(409, "tool is reserved for part of that window")
                    own = tx.get("reservations", conflicts[0]["id"])
                tx.put("hires", hire)
                if own:
                    tx.put("reservations", {
                        **own, "fulfilled_at": now.isoformat(),
                        "fulfilled_hire_id": hire["id"]})
                _touch_tool(tx, tool)
                return 201, hire_view(hire, tool, now)

            return store.transact(checkout)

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
            def return_hire(tx):
                # Return serialises against checkout/reservation on
                # the same tool document, so a tool cannot be
                # re-hired against a half-written return.
                hire = tx.get("hires", parts[1])
                if not hire:
                    return _error(404, "hire not found")
                tool = tx.get("tools", hire["tool_id"])
                if hire.get("returned_at"):
                    return 200, hire_view(hire, tool, now)  # idempotent return
                returned_at = now
                if isinstance(body, dict) and body.get("returned_at"):
                    returned_at = parse_instant(body["returned_at"], "returned_at")
                if returned_at < parse_instant(hire["checked_out_at"], "checked_out_at"):
                    raise ValidationError("returned_at cannot be before checkout")
                hire = {**hire, "returned_at": returned_at.isoformat()}
                tx.put("hires", hire)
                _touch_tool(tx, tool)
                return 200, hire_view(hire, tool, now)

            return store.transact(return_hire)

        if method == "POST" and parts == ["reservations"]:
            fields = validate_reservation(body, now)
            reservation = build_reservation(fields, now)

            def reserve(tx):
                # Same transaction as checkout, anchored on the
                # same tool document: a reservation and a checkout
                # racing for one window cannot both pass.
                tool = tx.get("tools", fields["tool_id"])
                if not tool:
                    return _error(404, "tool not found")
                existing = tx.get("reservations", reservation["id"])
                if existing and not existing.get("cancelled_at"):
                    return 200, reservation_view(existing, now)
                conflict = reservation_conflict(
                    tool["id"], fields["starts_at"], fields["ends_at"],
                    tx.list_all("hires"), tx.list_all("reservations"), now)
                if conflict:
                    what = "on hire" if conflict["kind"] == "hire" else "already reserved"
                    return _error(409, f"tool is {what} for part of that window")
                # Re-booking the exact window after cancelling revives
                # the same deterministic document instead of a duplicate.
                tx.put("reservations", reservation)
                _touch_tool(tx, tool)
                return 201, reservation_view(reservation, now)

            return store.transact(reserve)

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
            def cancel(tx):
                reservation = tx.get("reservations", parts[1])
                if not reservation:
                    return _error(404, "reservation not found")
                if reservation.get("cancelled_at"):
                    return 200, reservation_view(reservation, now)  # idempotent
                if reservation.get("fulfilled_at"):
                    return _error(409, "reservation was already fulfilled by a hire")
                if parse_instant(reservation["ends_at"], "ends_at") <= now:
                    return _error(409, "reservation has already ended")
                reservation = {**reservation, "cancelled_at": now.isoformat()}
                tx.put("reservations", reservation)
                _touch_tool(tx, tx.get("tools", reservation["tool_id"]))
                return 200, reservation_view(reservation, now)

            return store.transact(cancel)

        return _error(404, "not found")
    except ValidationError as exc:
        return _error(400, str(exc))


# Largest request body the local server will read (bytes).
MAX_BODY = 64 * 1024


def serve(port: int | None = None) -> None:  # pragma: no cover - manual run
    config = load_config()  # fail fast, before listening
    store = default_store(config)
    port = port or config.port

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
    except ConfigError as exc:
        print(f"config error: {exc}", file=sys.stderr)
        raise SystemExit(1) from None
