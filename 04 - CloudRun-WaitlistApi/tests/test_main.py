import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from main import FirestoreStore, InMemoryStore, handle_request  # noqa: E402

NOW = datetime(2026, 12, 16, 9, 0, tzinfo=timezone.utc)


def join(store, email, *, now=NOW, **over):
    body = {"name": "Sam Lee", "email": email, "service": "physio",
            "preferred_date": "2026-12-20", **over}
    return handle_request("POST", "/waitlist", body, store, now=now)


def test_health():
    assert handle_request("GET", "/health", None, InMemoryStore()) == (
        200, {"status": "ok", "service": "waitlist-api"})


def test_join_returns_position_and_rejoin_is_idempotent():
    store = InMemoryStore()
    status, first = join(store, "a@example.com")
    assert status == 201 and first["position"] == 1 and first["status"] == "waiting"
    status, second = join(store, "b@example.com", now=NOW + timedelta(hours=1))
    assert status == 201 and second["position"] == 2
    # Same person again: no duplicate, same place, even with new name.
    status, again = join(store, "A@example.com", now=NOW + timedelta(hours=2),
                         name="Samuel Lee")
    assert status == 200 and again["id"] == first["id"] and again["position"] == 1
    assert len(store.list_all()) == 2


def test_join_validation_error_is_400():
    status, payload = join(InMemoryStore(), "not-an-email")
    assert status == 400 and "email" in payload["error"]


def test_list_queue_in_order_and_validates_query():
    store = InMemoryStore()
    join(store, "b@example.com", now=NOW + timedelta(hours=1))
    join(store, "a@example.com")
    status, payload = handle_request(
        "GET", "/waitlist?service=physio&preferred_date=2026-12-20", None, store, now=NOW)
    assert status == 200 and payload["count"] == 2
    assert [e["position"] for e in payload["waiting"]] == [1, 2]
    assert payload["waiting"][0]["email"] == "a@example.com"
    assert handle_request("GET", "/waitlist", None, store, now=NOW)[0] == 400
    assert handle_request(
        "GET", "/waitlist?service=physio", None, store, now=NOW)[0] == 400


def test_cancel_moves_everyone_up_and_is_idempotent():
    store = InMemoryStore()
    _, first = join(store, "a@example.com")
    join(store, "b@example.com", now=NOW + timedelta(hours=1))
    status, cancelled = handle_request(
        "DELETE", f"/waitlist/{first['id']}", None, store,
        now=NOW + timedelta(hours=2))
    assert status == 200 and cancelled["status"] == "cancelled"
    assert cancelled["position"] is None
    _, payload = handle_request(
        "GET", "/waitlist?service=physio&preferred_date=2026-12-20", None, store, now=NOW)
    assert payload["waiting"][0]["email"] == "b@example.com"
    assert payload["waiting"][0]["position"] == 1
    # Cancelling again is a no-op, unknown id is a 404.
    assert handle_request("DELETE", f"/waitlist/{first['id']}", None, store, now=NOW)[0] == 200
    assert handle_request("DELETE", "/waitlist/wl-nope", None, store, now=NOW)[0] == 404


def test_rejoin_after_cancel_goes_to_the_back():
    store = InMemoryStore()
    _, first = join(store, "a@example.com")
    join(store, "b@example.com", now=NOW + timedelta(hours=1))
    handle_request("DELETE", f"/waitlist/{first['id']}", None, store, now=NOW)
    status, rejoined = join(store, "a@example.com", now=NOW + timedelta(hours=3))
    assert status == 201 and rejoined["position"] == 2


def test_unknown_route_is_404():
    assert handle_request("GET", "/nope", None, InMemoryStore())[0] == 404
    assert handle_request("PUT", "/waitlist", {}, InMemoryStore())[0] == 404


class _Doc:
    def __init__(self, store, doc_id):
        self._store, self._id = store, doc_id

    def get(self):
        data = self._store.get(self._id)
        return type("Snap", (), {"exists": data is not None,
                                 "to_dict": lambda s: dict(data) if data else None})()

    def set(self, data):
        self._store[self._id] = dict(data)


class _Collection:
    def __init__(self):
        self.docs = {}

    def document(self, doc_id):
        return _Doc(self.docs, doc_id)

    def stream(self):
        return [type("Snap", (), {"to_dict": (lambda d: lambda s: dict(d))(d)})()
                for d in self.docs.values()]


def test_firestore_store_against_stub_client():
    collection = _Collection()
    client = type("Client", (), {"collection": lambda s, name: collection})()
    store = FirestoreStore(client=client)
    status, entry = join(store, "a@example.com")
    assert status == 201
    assert store.get(entry["id"])["email"] == "a@example.com"
    assert store.get("wl-missing") is None
    assert [e["id"] for e in store.list_all()] == [entry["id"]]
