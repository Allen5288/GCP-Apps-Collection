"""Community food pantry stock desk -- Cloud Run entry point (day 1).

Day 1 of 5, new case after ToolHireApi finished: donation lots in,
FEFO allocation to hampers out, remaining quantity and expiry
status derived from the records on every read (see pantry.py).
Nothing is deployed: no image built, no Cloud Run service, no
Firestore collection. The transport is stdlib-only, like the
earlier cases in this collection: ``handle_request`` is the whole
API surface (method, path, JSON body in; status, JSON-able dict
out), so tests exercise it with no server, no credentials and no
network. Running this file directly serves it with ``http.server``.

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
add the full fail-fast config validation and deploy wiring.
"""

from __future__ import annotations

import json
import os
import sys
import threading
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from pantry import (
    ValidationError,
    allocation_view,
    build_allocation,
    build_lot,
    lot_matches,
    lot_view,
    plan_allocation,
    sorted_allocations,
    sorted_lots,
    stock_summary,
    validate_allocation,
    validate_lot,
)

COLLECTIONS = ("lots", "allocations")
DEFAULT_PREFIX = "pantry_"


class InMemoryStore:
    """Dict-backed store; one per process, like Firestore locally.

    Guarded by a lock because serve() uses ThreadingHTTPServer.
    The lock covers single reads and writes only: the
    read-check-write sequence in an allocation is not atomic yet,
    so two desks allocating the last tins at the same instant can
    both pass the check. Day 3 makes allocation transactional,
    the same fix the class booking and tool hire cases needed.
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
    """Firestore-backed store; client imported lazily on first use.

    Not exercised against a real project. The prefix keeps this
    case's collections apart from the earlier cases sharing one
    project; day 4 wires the deploy (Dockerfile, deploy.sh,
    fail-fast config) around it.
    """

    def __init__(self, client=None, project: str | None = None,
                 prefix: str = DEFAULT_PREFIX) -> None:
        self._client = client
        self._project = project
        self._prefix = prefix
        self._collections_cache = None

    @property
    def _collections(self):
        if self._collections_cache is None:
            if self._client is None:  # lazy: tests inject a stub instead
                from google.cloud import firestore

                self._client = firestore.Client(project=self._project)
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


def _error(status: int, message: str) -> tuple[int, dict]:
    return status, {"error": message}


def handle_request(method: str, path: str, body=None, store=None, now=None):
    """The whole API surface. Returns (status, JSON-able dict)."""
    store = store if store is not None else default_store()
    now = now or datetime.now(timezone.utc)
    today = now.date()
    parsed = urlparse(path)
    parts = [p for p in parsed.path.split("/") if p]
    query = parse_qs(parsed.query)

    try:
        if method == "GET" and parts == ["health"]:
            return 200, {"status": "ok", "service": "pantry-stock-api"}

        if method == "POST" and parts == ["lots"]:
            fields = validate_lot(body, today)
            lot = build_lot(fields, now)
            existing = store.get("lots", lot["id"])
            if existing:
                if not lot_matches(existing, fields):
                    return _error(
                        409, "reference already used for a different lot")
                return 200, lot_view(existing, store.list_all("allocations"), today)
            store.put("lots", lot)
            return 201, lot_view(lot, [], today)

        if method == "GET" and parts == ["lots"]:
            allocations = store.list_all("allocations")
            lots = [lot_view(lot, allocations, today)
                    for lot in sorted_lots(store.list_all("lots"))]
            item = query.get("item", [None])[0]
            if item:
                lots = [lot for lot in lots if lot["item"].lower() == item.lower()]
            status = query.get("status", [None])[0]
            if status in ("available", "expiring_soon", "expired", "depleted"):
                lots = [lot for lot in lots if lot["status"] == status]
            elif status is not None:
                return _error(400, "status must be available, expiring_soon, "
                                   "expired or depleted")
            return 200, {"lots": lots}

        if method == "GET" and len(parts) == 2 and parts[0] == "lots":
            lot = store.get("lots", parts[1])
            if not lot:
                return _error(404, "lot not found")
            return 200, lot_view(lot, store.list_all("allocations"), today)

        if method == "GET" and parts == ["stock"]:
            return 200, {"stock": stock_summary(
                store.list_all("lots"), store.list_all("allocations"), today)}

        if method == "POST" and parts == ["allocations"]:
            fields = validate_allocation(body)
            existing = store.get("allocations", build_allocation(fields, [], now)["id"])
            if existing:
                if existing.get("cancelled_at"):
                    # A cancelled ticket can be re-issued: fall
                    # through and plan a fresh allocation under the
                    # same deterministic id.
                    pass
                elif (existing["item"].lower() != fields["item"].lower()
                        or existing["unit"].lower() != fields["unit"].lower()
                        or existing["quantity"] != fields["quantity"]
                        or existing["recipient_name"] != fields["recipient_name"]):
                    return _error(
                        409, "reference already used for a different allocation")
                else:
                    return 200, allocation_view(existing)
            lines, usable = plan_allocation(
                fields, store.list_all("lots"),
                store.list_all("allocations"), today)
            if not lines:
                return 409, {
                    "error": "not enough usable stock",
                    "requested_quantity": fields["quantity"],
                    "usable_quantity": usable,
                }
            allocation = build_allocation(fields, lines, now)
            store.put("allocations", allocation)
            return 201, allocation_view(allocation)

        if method == "GET" and parts == ["allocations"]:
            views = [allocation_view(a)
                     for a in sorted_allocations(store.list_all("allocations"))]
            status = query.get("status", [None])[0]
            if status in ("active", "cancelled"):
                views = [v for v in views if v["status"] == status]
            elif status is not None:
                return _error(400, "status must be active or cancelled")
            return 200, {"allocations": views}

        if method == "GET" and len(parts) == 2 and parts[0] == "allocations":
            allocation = store.get("allocations", parts[1])
            if not allocation:
                return _error(404, "allocation not found")
            return 200, allocation_view(allocation)

        if (method == "POST" and len(parts) == 3
                and parts[0] == "allocations" and parts[2] == "cancel"):
            allocation = store.get("allocations", parts[1])
            if not allocation:
                return _error(404, "allocation not found")
            if allocation.get("cancelled_at"):
                return 200, allocation_view(allocation)  # idempotent
            allocation = {**allocation, "cancelled_at": now.isoformat()}
            store.put("allocations", allocation)
            # No stock to put back by hand: remaining is derived
            # from active lines, so cancelling frees it at once.
            return 200, allocation_view(allocation)

        return _error(404, "not found")
    except ValidationError as exc:
        return _error(400, str(exc))


# Largest request body the local server will read (bytes).
MAX_BODY = 64 * 1024


def serve(port: int | None = None) -> None:  # pragma: no cover - manual run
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
