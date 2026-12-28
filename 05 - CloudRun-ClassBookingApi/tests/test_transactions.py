"""Day 3: transactional capacity check.

The in-memory tests race real threads through handle_request.
The Firestore tests use a small fake client that mimics the
parts of the real API the store relies on (transaction.get
yielding snapshots, writes buffered until commit, the
transactional decorator retrying the whole function after a
concurrent edit). That proves the retry logic re-decides on
fresh data; it does not prove anything against a real
Firestore project, which nothing here touches.
"""

import sys
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from booking import build_booking, build_class, validate_class  # noqa: E402
from main import FirestoreStore, InMemoryStore, handle_request  # noqa: E402

NOW = datetime(2026, 12, 23, 9, 0, tzinfo=timezone.utc)


def at(minutes):
    return NOW + timedelta(minutes=minutes)


def make_class(store, capacity=1):
    status, doc = handle_request(
        "POST", "/classes",
        {"title": "Sunrise Yoga", "instructor": "Mia",
         "starts_at": "2026-12-24T07:00:00+11:00", "capacity": capacity},
        store, now=NOW)
    assert status == 201
    return doc


def book(store, class_id, email, *, now=NOW):
    return handle_request("POST", f"/classes/{class_id}/bookings",
                          {"name": "Sam Lee", "email": email}, store, now=now)


def join(store, class_id, email, *, now=NOW):
    return handle_request("POST", f"/classes/{class_id}/waitlist",
                          {"name": "Sam Lee", "email": email}, store, now=now)


def run_concurrently(workers):
    """Start every worker on one barrier; collect (status, payload)."""
    barrier = threading.Barrier(len(workers))
    results = [None] * len(workers)

    def run(index, worker):
        barrier.wait(timeout=10)
        results[index] = worker()

    threads = [threading.Thread(target=run, args=(i, w))
               for i, w in enumerate(workers)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)
    assert all(not t.is_alive() for t in threads)
    return results


def test_last_spot_is_sold_once_under_concurrent_bookings():
    store = InMemoryStore()
    doc = make_class(store, capacity=1)
    workers = [
        (lambda i=i: book(store, doc["id"], f"member{i}@example.com", now=at(i)))
        for i in range(12)
    ]
    results = run_concurrently(workers)
    statuses = sorted(status for status, _ in results)
    assert statuses == [201] + [409] * 11
    status, view = handle_request("GET", f"/classes/{doc['id']}", None, store, now=NOW)
    assert status == 200
    assert view["booked_count"] == 1 and view["spots_left"] == 0


def test_cancel_promotion_cannot_be_queue_jumped_concurrently():
    store = InMemoryStore()
    doc = make_class(store, capacity=1)
    _, booking = book(store, doc["id"], "a@example.com")
    assert join(store, doc["id"], "b@example.com", now=at(1))[0] == 201

    # Whichever order the two requests serialise in, the freed
    # spot belongs to the waitlist head, never to the newcomer.
    results = run_concurrently([
        lambda: handle_request("DELETE", f"/bookings/{booking['id']}",
                               None, store, now=at(2)),
        lambda: book(store, doc["id"], "c@example.com", now=at(2)),
    ])
    assert results[0][0] == 200
    assert results[1][0] == 409  # full before, or promoted-first after
    status, listed = handle_request(
        "GET", f"/classes/{doc['id']}/bookings", None, store, now=at(3))
    assert status == 200
    assert [b["email"] for b in listed["bookings"]] == ["b@example.com"]
    assert listed["spots_left"] == 0


def test_booking_version_bumps_once_per_change_and_stays_internal():
    store = InMemoryStore()
    doc = make_class(store, capacity=1)
    assert "booking_version" not in doc
    assert store.get("classes", doc["id"])["booking_version"] == 0

    _, booking = book(store, doc["id"], "a@example.com")
    assert store.get("classes", doc["id"])["booking_version"] == 1
    # Duplicate booking and full-class 409 change nothing: no bump.
    assert book(store, doc["id"], "a@example.com")[0] == 200
    assert book(store, doc["id"], "c@example.com")[0] == 409
    assert store.get("classes", doc["id"])["booking_version"] == 1

    assert join(store, doc["id"], "b@example.com", now=at(1))[0] == 201
    assert store.get("classes", doc["id"])["booking_version"] == 2
    # Cancel + promotion is one change, one bump.
    status, cancelled = handle_request(
        "DELETE", f"/bookings/{booking['id']}", None, store, now=at(2))
    assert status == 200
    assert [p["email"] for p in cancelled["promoted"]] == ["b@example.com"]
    assert store.get("classes", doc["id"])["booking_version"] == 3

    status, view = handle_request("GET", f"/classes/{doc['id']}", None, store, now=NOW)
    assert status == 200 and "booking_version" not in view


def test_inmemory_transaction_rolls_back_on_error():
    store = InMemoryStore()
    doc = make_class(store, capacity=1)

    def broken(tx):
        tx.put("bookings", {"id": "bk-x", "class_id": doc["id"],
                            "status": "booked", "email": "x@example.com"})
        raise RuntimeError("boom")

    with pytest.raises(RuntimeError):
        store.transact(broken)
    assert store.list_all("bookings") == []


# --- Fake Firestore ---------------------------------------------------
# Just enough of the client surface FirestoreStore uses, with
# commit-time application of buffered writes and a decorator
# that can inject a concurrent edit and retry, like the real
# transactional decorator does after an aborted commit.

class _Snapshot:
    def __init__(self, doc):
        self._doc = doc
        self.exists = doc is not None

    def to_dict(self):
        return dict(self._doc) if self._doc else None


class _DocRef:
    kind = "document"

    def __init__(self, client, collection, doc_id):
        self._client, self.collection, self.id = client, collection, doc_id

    def get(self):
        return _Snapshot(self._client.data[self.collection].get(self.id))

    def set(self, doc):
        self._client.data[self.collection][doc["id"]] = dict(doc)


class _CollectionRef:
    kind = "collection"

    def __init__(self, client, name):
        self._client, self.name = client, name

    def document(self, doc_id):
        return _DocRef(self._client, self.name, doc_id)

    def stream(self, transaction=None):
        if transaction is not None:
            self._client.events.append("read")
        return [_Snapshot(d) for d in list(self._client.data[self.name].values())]


class _Transaction:
    def __init__(self, client):
        self._client = client
        self.writes = []

    def get(self, ref):
        self._client.events.append("read")
        if ref.kind == "document":
            yield _Snapshot(self._client.data[ref.collection].get(ref.id))
        else:
            for doc in list(self._client.data[ref.name].values()):
                yield _Snapshot(doc)

    def set(self, ref, doc):
        self._client.events.append("write")
        self.writes.append((ref, dict(doc)))

    def commit(self):
        for ref, doc in self.writes:
            self._client.data[ref.collection][doc["id"]] = doc


class FakeFirestoreClient:
    def __init__(self):
        self.data = {"classes": {}, "bookings": {}, "waitlist": {}}
        self.events = []
        self.attempts = 0
        self.concurrent_edit = None  # run once, before first commit

    def collection(self, name):
        return _CollectionRef(self, name)

    def transaction(self):
        return _Transaction(self)

    def transactional(self, fn):
        def run(transaction):
            self.attempts += 1
            result = fn(transaction)
            if self.concurrent_edit is not None:
                # A rival committed between our reads and commit:
                # discard our writes and retry the whole function
                # on fresh data, as Firestore would.
                edit, self.concurrent_edit = self.concurrent_edit, None
                edit()
                return run(self.transaction())
            transaction.commit()
            return result

        return run


def seed_class(client, capacity=1):
    cleaned = validate_class(
        {"title": "Sunrise Yoga", "instructor": "Mia",
         "starts_at": "2026-12-24T07:00:00+11:00", "capacity": capacity},
        now=NOW)
    doc = build_class(cleaned, now=NOW)
    client.data["classes"][doc["id"]] = doc
    return doc


def test_firestore_retry_redecides_and_loses_the_last_spot_cleanly():
    client = FakeFirestoreClient()
    doc = seed_class(client, capacity=1)
    store = FirestoreStore(client=client, transactional=client.transactional)

    def rival_books_first():
        rival = build_booking(doc, {"name": "Rival", "email": "rival@example.com"},
                              now=NOW)
        client.data["bookings"][rival["id"]] = rival
        client.data["classes"][doc["id"]] = {**doc, "booking_version": 1}

    client.concurrent_edit = rival_books_first
    status, payload = book(store, doc["id"], "late@example.com")

    assert client.attempts == 2  # aborted once, retried once
    assert status == 409 and payload["waitlist_available"] is True
    bookings = list(client.data["bookings"].values())
    assert [b["email"] for b in bookings] == ["rival@example.com"]
    # The losing retry changed nothing, so no extra version bump.
    assert client.data["classes"][doc["id"]]["booking_version"] == 1
    # Reads precede writes within each attempt (buffered flush).
    first_write = client.events.index("write")
    assert set(client.events[:first_write]) == {"read"}


def test_firestore_transaction_buffers_writes_until_commit():
    client = FakeFirestoreClient()
    doc = seed_class(client, capacity=2)
    store = FirestoreStore(client=client, transactional=client.transactional)

    status, booking = book(store, doc["id"], "a@example.com")
    assert status == 201 and client.attempts == 1
    assert client.data["bookings"][booking["id"]]["status"] == "booked"
    assert client.data["classes"][doc["id"]]["booking_version"] == 1

    def broken(tx):
        tx.put("bookings", {"id": "bk-x", "class_id": doc["id"],
                            "status": "booked", "email": "x@example.com"})
        raise RuntimeError("boom")

    with pytest.raises(RuntimeError):
        store.transact(broken)
    assert "bk-x" not in client.data["bookings"]
