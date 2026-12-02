"""Tests for the GCP send_welcome subscriber (main.py).

Same stubbing pattern as test_main.py: the Google SDKs are stubbed
in sys.modules before main is imported, and the tests use a
dict-backed fake Firestore. The subscriber reads a Pub/Sub
CloudEvent — ``data`` is the JSON payload, base64-encoded, and
``messageId`` is Pub/Sub's id for this delivery — so the tests
build fake CloudEvents in that shape. No GCP credentials and no
Google libraries are needed to run these tests.

Run: pytest test_subscriber.py -v
"""

import base64
import json
import sys
import types

import pytest

# --- Stub the Google SDKs before main is imported. -----------------------
# functions_framework.http and .cloud_event are decorators; the stub
# passes the function through unchanged.
_functions_framework = types.ModuleType("functions_framework")
_functions_framework.http = lambda func: func
_functions_framework.cloud_event = lambda func: func
sys.modules["functions_framework"] = _functions_framework

# from google.cloud import firestore, pubsub_v1 needs a google
# package, a google.cloud package, and both submodules registered.
_google = types.ModuleType("google")
_cloud = types.ModuleType("google.cloud")
_firestore = types.ModuleType("google.cloud.firestore")
_pubsub = types.ModuleType("google.cloud.pubsub_v1")


class _StubClient:
    """Placeholder for the import-time clients: main creates them at
    import, and the tests replace them with fakes right after."""

    def __init__(self, *args, **kwargs):
        pass


_firestore.Client = _StubClient
_pubsub.PublisherClient = _StubClient
_cloud.firestore = _firestore
_cloud.pubsub_v1 = _pubsub
_google.cloud = _cloud
sys.modules["google"] = _google
sys.modules["google.cloud"] = _cloud
sys.modules["google.cloud.firestore"] = _firestore
sys.modules["google.cloud.pubsub_v1"] = _pubsub

import main  # noqa: E402


# --- Fakes ----------------------------------------------------------------
class _FakeSnapshot:
    def __init__(self, exists, data=None):
        self.exists = exists
        self._data = data

    def to_dict(self):
        return self._data


class _FakeDocument:
    def __init__(self, store, doc_id):
        self._store = store
        self._doc_id = doc_id

    def get(self):
        if self._doc_id in self._store:
            return _FakeSnapshot(True, self._store[self._doc_id])
        return _FakeSnapshot(False)

    def set(self, data):
        self._store[self._doc_id] = data


class _FakeCollection:
    def __init__(self, store):
        self._store = store

    def document(self, doc_id):
        return _FakeDocument(self._store, doc_id)


class FakeFirestore:
    """Dict-backed Firestore: collections are dicts of documents."""

    def __init__(self):
        self._collections = {}

    def collection(self, name):
        return _FakeCollection(self._collections.setdefault(name, {}))

    def doc(self, collection, doc_id):
        return self._collections.get(collection, {}).get(doc_id)

    def count(self, collection):
        return len(self._collections.get(collection, {}))


class FakeCloudEvent:
    """The part of the Functions Framework CloudEvent main uses."""

    def __init__(self, data):
        self.data = data


def _event(message_id, payload=None, raw=None):
    """Build a Pub/Sub CloudEvent: base64 JSON payload + message id.

    Pass raw= to control the data field directly (bad base64, bad
    JSON, or None) for the malformed-message tests.
    """
    if raw is not None:
        data = raw
    elif payload is not None:
        data = base64.b64encode(json.dumps(payload).encode("utf-8")).decode("utf-8")
    else:
        data = None
    return FakeCloudEvent({"message": {"messageId": message_id, "data": data}})


@pytest.fixture
def db(monkeypatch):
    fake = FakeFirestore()
    monkeypatch.setattr(main, "_db", fake)
    return fake


def _seed_user(db, email="norah@example.com", name="Norah"):
    db.collection("users").document(email).set(
        {"name": name, "email": email, "status": "pending"}
    )


def test_message_writes_a_welcome_and_marks_the_user_welcomed(db):
    _seed_user(db)
    main.send_welcome(
        _event("msg-1", {"email": "norah@example.com", "name": "Norah"})
    )
    welcome = db.doc("welcomes", "msg-1")
    assert welcome["email"] == "norah@example.com"
    assert welcome["name"] == "Norah"
    assert welcome["message_id"] == "msg-1"
    assert welcome["status"] == "welcome-sent"
    assert welcome["sent_at"]  # a timestamp, not an empty value
    assert db.doc("users", "norah@example.com")["status"] == "welcomed"


def test_redelivery_of_the_same_message_is_a_no_op(db):
    _seed_user(db)
    event = _event("msg-1", {"email": "norah@example.com", "name": "Norah"})
    main.send_welcome(event)
    first_sent_at = db.doc("welcomes", "msg-1")["sent_at"]
    # Pub/Sub redelivers the same message id after a slow ack.
    main.send_welcome(event)
    assert db.count("welcomes") == 1
    # The record is untouched — the redelivery did not re-send.
    assert db.doc("welcomes", "msg-1")["sent_at"] == first_sent_at
    assert db.doc("users", "norah@example.com")["status"] == "welcomed"


def test_two_messages_for_the_same_user_both_process(db):
    _seed_user(db)
    main.send_welcome(
        _event("msg-1", {"email": "norah@example.com", "name": "Norah"})
    )
    main.send_welcome(
        _event("msg-2", {"email": "norah@example.com", "name": "Norah"})
    )
    # Two deliveries, two message ids — two welcome records, not one
    # swallowed by the idempotency check.
    assert db.count("welcomes") == 2
    assert db.doc("welcomes", "msg-2")["email"] == "norah@example.com"


def test_message_for_an_unknown_user_still_records_the_welcome(db):
    # No user document exists — the welcome record is the source of
    # truth, and a missing user doc is not worth failing over.
    main.send_welcome(
        _event("msg-1", {"email": "ghost@example.com", "name": "Ghost"})
    )
    assert db.count("welcomes") == 1
    assert db.doc("welcomes", "msg-1")["email"] == "ghost@example.com"
    assert db.doc("users", "ghost@example.com") is None


@pytest.mark.parametrize(
    "event",
    [
        # Bad base64.
        _event("msg-bad", raw="!!!not-base64!!!"),
        # Valid base64, but not JSON.
        _event("msg-bad", raw=base64.b64encode(b"not json").decode("utf-8")),
        # Valid JSON, but not an object.
        _event("msg-bad", raw=base64.b64encode(b'["a", "list"]').decode("utf-8")),
        # No email in the payload.
        _event("msg-bad", payload={"name": "Norah"}),
        # No message id — nothing to key the welcome record by.
        _event(None, payload={"email": "norah@example.com", "name": "Norah"}),
        # No data at all.
        _event("msg-bad", payload=None),
    ],
)
def test_malformed_messages_write_nothing(db, event):
    _seed_user(db)
    main.send_welcome(event)
    assert db.count("welcomes") == 0
    # The user is untouched too — a bad message changes nothing.
    assert db.doc("users", "norah@example.com")["status"] == "pending"


def test_a_message_without_a_name_still_records_the_welcome(db):
    _seed_user(db)
    main.send_welcome(_event("msg-1", {"email": "norah@example.com"}))
    assert db.doc("welcomes", "msg-1")["name"] == ""
    assert db.doc("users", "norah@example.com")["status"] == "welcomed"
