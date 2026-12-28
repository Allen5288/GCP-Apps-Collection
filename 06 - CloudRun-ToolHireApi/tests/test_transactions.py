"""Day 3: transactional checkout, return and reservation.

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
from datetime import datetime, timedelta, timezone

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from hire import build_hire, build_tool, validate_hire, validate_tool  # noqa: E402
from main import FirestoreStore, InMemoryStore, handle_request  # noqa: E402

NOW = datetime(2026, 12, 28, 9, 0, tzinfo=timezone.utc)


def make_tool(store):
    status, tool = handle_request(
        "POST", "/tools",
        {"name": "Cordless Drill", "category": "Power tools",
         "daily_rate_cents": 500, "deposit_cents": 5000}, store, NOW)
    assert status == 201
    return tool


def checkout(store, tool_id, member="Sam", due_days=3, now=NOW):
    return handle_request(
        "POST", "/hires",
        {"tool_id": tool_id, "member_name": member,
         "due_at": (now + timedelta(days=due_days)).isoformat()}, store, now)


def reserve(store, tool_id, member="Jo", start_days=5, end_days=7, now=NOW):
    return handle_request(
        "POST", "/reservations",
        {"tool_id": tool_id, "member_name": member,
         "starts_at": (now + timedelta(days=start_days)).isoformat(),
         "ends_at": (now + timedelta(days=end_days)).isoformat()}, store, now)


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


def test_tool_goes_to_one_member_under_concurrent_checkouts():
    store = InMemoryStore()
    tool = make_tool(store)
    workers = [
        (lambda i=i: checkout(store, tool["id"], member=f"Member{i}"))
        for i in range(12)
    ]
    results = run_concurrently(workers)
    statuses = sorted(status for status, _ in results)
    assert statuses == [201] + [409] * 11
    status, payload = handle_request("GET", "/hires?status=active", None, store, NOW)
    assert status == 200 and len(payload["hires"]) == 1
    status, view = handle_request("GET", f"/tools/{tool['id']}", None, store, NOW)
    assert status == 200 and view["status"] == "on_hire"
    assert view["current_hire_id"] == payload["hires"][0]["id"]


def test_one_reservation_wins_an_overlapping_window_concurrently():
    store = InMemoryStore()
    tool = make_tool(store)
    workers = [
        (lambda i=i: reserve(store, tool["id"], member=f"Member{i}"))
        for i in range(8)
    ]
    results = run_concurrently(workers)
    statuses = sorted(status for status, _ in results)
    assert statuses == [201] + [409] * 7
    status, payload = handle_request(
        "GET", f"/reservations?tool_id={tool['id']}&status=upcoming",
        None, store, NOW)
    assert status == 200 and len(payload["reservations"]) == 1


def test_return_and_checkout_race_never_double_hires():
    store = InMemoryStore()
    tool = make_tool(store)
    _, hire = checkout(store, tool["id"], member="Sam")
    # Whichever order the two requests serialise in, the tool is
    # never on hire to two members: Jo either gets a clean 409
    # (return not yet applied) or the tool after the return.
    results = run_concurrently([
        lambda: handle_request(
            "POST", f"/hires/{hire['id']}/return", {}, store, NOW),
        lambda: checkout(store, tool["id"], member="Jo"),
    ])
    assert results[0][0] == 200
    assert results[1][0] in (201, 409)
    status, payload = handle_request("GET", "/hires?status=active", None, store, NOW)
    assert status == 200
    assert len(payload["hires"]) == (1 if results[1][0] == 201 else 0)
    if payload["hires"]:
        assert payload["hires"][0]["member_name"] == "Jo"


def test_hire_version_bumps_once_per_change_and_stays_internal():
    store = InMemoryStore()
    tool = make_tool(store)
    assert "hire_version" not in tool
    assert store.get("tools", tool["id"])["hire_version"] == 0

    _, hire = checkout(store, tool["id"], member="Sam")
    assert store.get("tools", tool["id"])["hire_version"] == 1
    # Retried checkout and a conflicting checkout change nothing.
    assert checkout(store, tool["id"], member="Sam")[0] == 200
    assert checkout(store, tool["id"], member="Jo")[0] == 409
    assert store.get("tools", tool["id"])["hire_version"] == 1

    assert handle_request(
        "POST", f"/hires/{hire['id']}/return", {}, store, NOW)[0] == 200
    assert store.get("tools", tool["id"])["hire_version"] == 2
    # Idempotent return changes nothing either.
    assert handle_request(
        "POST", f"/hires/{hire['id']}/return", {}, store, NOW)[0] == 200
    assert store.get("tools", tool["id"])["hire_version"] == 2

    _, reservation = reserve(store, tool["id"], member="Jo")
    assert store.get("tools", tool["id"])["hire_version"] == 3
    assert handle_request(
        "POST", f"/reservations/{reservation['id']}/cancel",
        {}, store, NOW)[0] == 200
    assert store.get("tools", tool["id"])["hire_version"] == 4

    status, view = handle_request("GET", f"/tools/{tool['id']}", None, store, NOW)
    assert status == 200 and "hire_version" not in view


def test_inmemory_transaction_rolls_back_on_error():
    store = InMemoryStore()
    tool = make_tool(store)

    def broken(tx):
        tx.put("hires", {"id": "hire-x", "tool_id": tool["id"]})
        raise RuntimeError("boom")

    with pytest.raises(RuntimeError):
        store.transact(broken)
    assert store.list_all("hires") == []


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
        self.data = {"tools": {}, "hires": {}, "reservations": {}}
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


def seed_tool(client):
    doc = build_tool(validate_tool(
        {"name": "Cordless Drill", "category": "Power tools",
         "daily_rate_cents": 500, "deposit_cents": 5000}), NOW)
    client.data["tools"][doc["id"]] = doc
    return doc


def test_firestore_retry_redecides_and_loses_the_tool_cleanly():
    client = FakeFirestoreClient()
    tool = seed_tool(client)
    store = FirestoreStore(client=client, transactional=client.transactional,
                           prefix="")

    def rival_checks_out_first():
        fields = validate_hire(
            {"tool_id": tool["id"], "member_name": "Rival",
             "due_at": (NOW + timedelta(days=3)).isoformat()}, NOW)
        rival = build_hire(fields, NOW)
        client.data["hires"][rival["id"]] = rival
        client.data["tools"][tool["id"]] = {**tool, "hire_version": 1}

    client.concurrent_edit = rival_checks_out_first
    status, payload = checkout(store, tool["id"], member="Late")

    assert client.attempts == 2  # aborted once, retried once
    assert status == 409 and payload["error"] == "tool is already on hire"
    hires = list(client.data["hires"].values())
    assert [h["member_name"] for h in hires] == ["Rival"]
    # The losing retry changed nothing, so no extra version bump.
    assert client.data["tools"][tool["id"]]["hire_version"] == 1
    # Reads precede writes within each attempt (buffered flush).
    first_write = client.events.index("write")
    assert set(client.events[:first_write]) == {"read"}


def test_firestore_transaction_buffers_writes_until_commit():
    client = FakeFirestoreClient()
    tool = seed_tool(client)
    store = FirestoreStore(client=client, transactional=client.transactional,
                           prefix="")

    status, hire = checkout(store, tool["id"], member="Sam")
    assert status == 201 and client.attempts == 1
    assert client.data["hires"][hire["id"]]["member_name"] == "Sam"
    assert client.data["tools"][tool["id"]]["hire_version"] == 1

    def broken(tx):
        tx.put("hires", {"id": "hire-x", "tool_id": tool["id"]})
        raise RuntimeError("boom")

    with pytest.raises(RuntimeError):
        store.transact(broken)
    assert "hire-x" not in client.data["hires"]
