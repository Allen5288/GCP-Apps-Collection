"""Day 3: transactional allocation.

The in-memory tests race real threads through handle_request.
The Firestore tests use a small fake client that mimics the
parts of the real API the store relies on (transaction.get
yielding snapshots, writes buffered until commit, the
transactional decorator retrying the whole function after a
concurrent edit). That proves the retry logic re-decides on
fresh data; it does not prove anything against a real
Firestore project, which nothing here touches.
"""

import os
import sys
import threading
from datetime import date, datetime, timezone

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from main import FirestoreStore, InMemoryStore, handle_request  # noqa: E402
from pantry import (  # noqa: E402
    build_allocation,
    build_lot,
    validate_allocation,
    validate_lot,
)

NOW = datetime(2027, 1, 2, 9, 0, tzinfo=timezone.utc)
TODAY = date(2027, 1, 2)


def add_lot(store, reference="DEL-1", quantity=10, item="Baked beans",
            unit="tins", expiry="2027-03-01"):
    status, lot = handle_request("POST", "/lots", {
        "reference": reference, "item": item, "category": "Tinned food",
        "quantity": quantity, "unit": unit, "expiry_date": expiry,
    }, store, NOW)
    assert status == 201
    return lot


def allocate(store, reference="HAMPER-1", quantity=4, item="Baked beans",
             unit="tins", recipient="Sam"):
    return handle_request("POST", "/allocations", {
        "reference": reference, "item": item, "unit": unit,
        "quantity": quantity, "recipient_name": recipient,
    }, store, NOW)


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


def test_last_tins_go_to_one_hamper_under_concurrent_allocations():
    store = InMemoryStore()
    lot = add_lot(store, quantity=10)
    workers = [
        (lambda i=i: allocate(store, reference=f"HAMPER-{i}",
                              quantity=6, recipient=f"Household{i}"))
        for i in range(8)
    ]
    results = run_concurrently(workers)
    # 6 of 10 tins can be promised once; every other desk gets a
    # clean shortage naming what is actually usable, and the
    # derived remaining never goes negative.
    assert sorted(status for status, _ in results) == [201] + [409] * 7
    for status, payload in results:
        if status == 409:
            assert payload["usable_quantity"] == 4
    status, view = handle_request("GET", f"/lots/{lot['id']}", None, store, NOW)
    assert status == 200
    assert view["allocated_quantity"] == 6
    assert view["remaining_quantity"] == 4
    # Only the winning allocation bumped the lot, exactly once.
    assert store.get("lots", lot["id"])["stock_version"] == 1


def test_basket_race_never_partially_promises_either_item():
    store = InMemoryStore()
    add_lot(store, "DEL-1", quantity=5)
    add_lot(store, "DEL-2", quantity=5, item="Rice", unit="kg")

    def basket(i):
        return handle_request("POST", "/allocations", {
            "reference": f"BASKET-{i}", "recipient_name": f"Household{i}",
            "items": [{"item": "Baked beans", "unit": "tins", "quantity": 5},
                      {"item": "Rice", "unit": "kg", "quantity": 5}],
        }, store, NOW)

    results = run_concurrently([lambda i=i: basket(i) for i in range(6)])
    assert sorted(status for status, _ in results) == [201] + [409] * 5
    status, payload = handle_request("GET", "/stock", None, store, NOW)
    assert status == 200
    assert all(row["usable_quantity"] == 0 for row in payload["stock"])
    assert all(row["allocated_quantity"] == 5 for row in payload["stock"])


def test_cancel_and_allocate_race_never_over_promises():
    store = InMemoryStore()
    lot = add_lot(store, quantity=10)
    _, first = allocate(store, quantity=10)
    # Whichever order the two requests serialise in, the tins are
    # promised at most once: the new hamper either gets a clean
    # shortage (cancel not yet applied) or the freed stock.
    results = run_concurrently([
        lambda: handle_request(
            "POST", f"/allocations/{first['id']}/cancel", {}, store, NOW),
        lambda: allocate(store, reference="HAMPER-2", quantity=10,
                         recipient="Jo"),
    ])
    assert results[0][0] == 200
    assert results[1][0] in (201, 409)
    status, view = handle_request("GET", f"/lots/{lot['id']}", None, store, NOW)
    assert status == 200 and view["remaining_quantity"] >= 0
    assert view["allocated_quantity"] == (10 if results[1][0] == 201 else 0)


def test_collect_and_cancel_race_settles_in_one_state():
    store = InMemoryStore()
    add_lot(store, quantity=10)
    _, allocation = allocate(store, quantity=4)
    results = run_concurrently([
        lambda: handle_request(
            "POST", f"/allocations/{allocation['id']}/collect", {}, store, NOW),
        lambda: handle_request(
            "POST", f"/allocations/{allocation['id']}/cancel", {}, store, NOW),
    ])
    # One transition wins; the loser is told the state it lost to.
    assert sorted(status for status, _ in results) == [200, 409]
    status, view = handle_request(
        "GET", f"/allocations/{allocation['id']}", None, store, NOW)
    assert status == 200 and view["status"] in ("collected", "cancelled")


def test_stock_version_bumps_once_per_touched_lot_and_stays_internal():
    store = InMemoryStore()
    early = add_lot(store, "DEL-1", quantity=6, expiry="2027-01-20")
    late = add_lot(store, "DEL-2", quantity=6, expiry="2027-06-01")
    rice = add_lot(store, "DEL-3", quantity=5, item="Rice", unit="kg")
    for lot in (early, late, rice):
        assert "stock_version" not in lot
        assert store.get("lots", lot["id"])["stock_version"] == 0

    # One basket drawing on both bean lots and the rice lot:
    # each touched lot bumps exactly once.
    status, allocation = handle_request("POST", "/allocations", {
        "reference": "HAMPER-1", "recipient_name": "Sam",
        "items": [{"item": "Baked beans", "unit": "tins", "quantity": 9},
                  {"item": "Rice", "unit": "kg", "quantity": 2}],
    }, store, NOW)
    assert status == 201
    for lot in (early, late, rice):
        assert store.get("lots", lot["id"])["stock_version"] == 1

    # A retried ticket and a shortage change nothing, so they
    # bump nothing and add no contention.
    status, retry = handle_request("POST", "/allocations", {
        "reference": "HAMPER-1", "recipient_name": "Sam",
        "items": [{"item": "Baked beans", "unit": "tins", "quantity": 9},
                  {"item": "Rice", "unit": "kg", "quantity": 2}],
    }, store, NOW)
    assert status == 200 and retry["id"] == allocation["id"]
    assert allocate(store, reference="HAMPER-2", quantity=99)[0] == 409
    for lot in (early, late, rice):
        assert store.get("lots", lot["id"])["stock_version"] == 1

    assert handle_request(
        "POST", f"/allocations/{allocation['id']}/cancel", {}, store, NOW)[0] == 200
    for lot in (early, late, rice):
        assert store.get("lots", lot["id"])["stock_version"] == 2
    # Idempotent cancel changes nothing either.
    assert handle_request(
        "POST", f"/allocations/{allocation['id']}/cancel", {}, store, NOW)[0] == 200
    for lot in (early, late, rice):
        assert store.get("lots", lot["id"])["stock_version"] == 2

    status, view = handle_request("GET", f"/lots/{early['id']}", None, store, NOW)
    assert status == 200 and "stock_version" not in view


def test_day_two_lot_without_stock_version_still_allocates():
    # Lots stored before day 3 have no stock_version; the first
    # transactional change treats them as version 0, no migration.
    store = InMemoryStore()
    lot = add_lot(store, quantity=10)
    stored = store.get("lots", lot["id"])
    del stored["stock_version"]
    store.put("lots", stored)
    assert allocate(store, quantity=4)[0] == 201
    assert store.get("lots", lot["id"])["stock_version"] == 1


def test_write_off_bumps_version_and_idempotent_retry_does_not():
    store = InMemoryStore()
    lot = add_lot(store, quantity=10, expiry="2026-12-01")
    assert store.get("lots", lot["id"])["stock_version"] == 0
    status, view = handle_request(
        "POST", f"/lots/{lot['id']}/write-off", {"reason": "expired"},
        store, NOW)
    assert status == 200 and view["status"] == "written_off"
    assert "stock_version" not in view
    assert store.get("lots", lot["id"])["stock_version"] == 1
    assert handle_request(
        "POST", f"/lots/{lot['id']}/write-off", {}, store, NOW)[0] == 200
    assert store.get("lots", lot["id"])["stock_version"] == 1


def test_inmemory_transaction_rolls_back_on_error():
    store = InMemoryStore()
    lot = add_lot(store, quantity=10)

    def broken(tx):
        tx.put("allocations", {"id": "hamper-x", "lines": []})
        tx.put("lots", {**lot, "quantity": 0})
        raise RuntimeError("boom")

    with pytest.raises(RuntimeError):
        store.transact(broken)
    assert store.list_all("allocations") == []
    assert store.get("lots", lot["id"])["quantity"] == 10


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
        self.data = {"lots": {}, "allocations": {}}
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


def seed_lot(client, quantity=10):
    doc = build_lot(validate_lot({
        "reference": "DEL-1", "item": "Baked beans",
        "category": "Tinned food", "quantity": quantity, "unit": "tins",
        "expiry_date": "2027-03-01",
    }, TODAY), NOW)
    client.data["lots"][doc["id"]] = doc
    return doc


def test_firestore_retry_redecides_and_reports_the_shortage():
    client = FakeFirestoreClient()
    lot = seed_lot(client, quantity=10)
    store = FirestoreStore(client=client, transactional=client.transactional,
                           prefix="")

    def rival_allocates_first():
        fields = validate_allocation({
            "reference": "HAMPER-RIVAL", "item": "Baked beans",
            "unit": "tins", "quantity": 8, "recipient_name": "Rival",
        })
        lines = [{"item": "Baked beans", "unit": "tins",
                  "lot_id": lot["id"], "quantity": 8,
                  "expiry_date": lot["expiry_date"]}]
        rival = build_allocation(fields, lines, NOW)
        client.data["allocations"][rival["id"]] = rival
        client.data["lots"][lot["id"]] = {**lot, "stock_version": 1}

    client.concurrent_edit = rival_allocates_first
    status, payload = allocate(store, reference="HAMPER-LATE", quantity=6,
                               recipient="Late")

    assert client.attempts == 2  # aborted once, retried once
    assert status == 409 and payload["error"] == "not enough usable stock"
    assert payload["usable_quantity"] == 2
    allocations = list(client.data["allocations"].values())
    assert [a["recipient_name"] for a in allocations] == ["Rival"]
    # The losing retry changed nothing, so no extra version bump.
    assert client.data["lots"][lot["id"]]["stock_version"] == 1
    # Reads precede writes within each attempt (buffered flush).
    first_write = client.events.index("write")
    assert set(client.events[:first_write]) == {"read"}


def test_firestore_transaction_buffers_writes_until_commit():
    client = FakeFirestoreClient()
    lot = seed_lot(client, quantity=10)
    store = FirestoreStore(client=client, transactional=client.transactional,
                           prefix="")

    status, allocation = allocate(store, quantity=4)
    assert status == 201 and client.attempts == 1
    assert client.data["allocations"][allocation["id"]]["recipient_name"] == "Sam"
    assert client.data["lots"][lot["id"]]["stock_version"] == 1

    def broken(tx):
        tx.put("allocations", {"id": "hamper-x", "lines": []})
        raise RuntimeError("boom")

    with pytest.raises(RuntimeError):
        store.transact(broken)
    assert "hamper-x" not in client.data["allocations"]
