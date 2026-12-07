"""Tests for the GCP register_user function (main.py).

The function imports the Google SDKs at module level and creates
its Firestore + Pub/Sub clients at import time, so the tests stub
those modules in sys.modules *before* importing main — no GCP
credentials and no Google libraries are needed to run these tests.
The fakes below are deliberately small: a dict-backed Firestore and
a publisher that records what it was asked to publish. The tests
then replace main's module-level clients with fresh fakes per test,
so no test sees another test's users.

Run: pytest test_main.py -v
"""

import json
import sys
import types

import pytest

# --- Stub the Google SDKs before main is imported. -----------------------
# functions_framework.http and .cloud_event are decorators; the stub
# passes the function through unchanged. Both are needed: main.py
# uses @functions_framework.cloud_event for the subscriber, so
# importing main fails without it.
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


class FakePublisher:
    """Records every publish: (topic_path, decoded JSON payload)."""

    def __init__(self):
        self.published = []

    def topic_path(self, project, topic):
        return f"projects/{project}/topics/{topic}"

    def publish(self, topic, data):
        self.published.append((topic, json.loads(data.decode("utf-8"))))
        return None


class FakeRequest:
    """The part of the Functions Framework request main uses."""

    def __init__(self, method="POST", body=None, headers=None, path="/", args=None, content_length=None, remote_addr="127.0.0.1"):
        self.method = method
        self._body = body
        self.headers = headers or {}
        self.path = path
        self.args = args or {}
        self.content_length = content_length
        self.remote_addr = remote_addr

    def get_json(self, silent=True):
        if isinstance(self._body, Exception):
            raise self._body
        return self._body


@pytest.fixture
def fakes(monkeypatch):
    main._reset_guardrails()
    db = FakeFirestore()
    publisher = FakePublisher()
    monkeypatch.setattr(main, "_db", db)
    monkeypatch.setattr(main, "_publisher", publisher)
    monkeypatch.setattr(
        main, "_topic_path", "projects/test-project/topics/user-registered"
    )
    return db, publisher


def _call(body=None, method="POST", headers=None, content_length=None):
    response = main.register_user(
        FakeRequest(method=method, body=body, headers=headers, content_length=content_length)
    )
    payload, status, _headers = response
    return status, json.loads(payload)


def test_valid_signup_writes_one_document_and_publishes_once(fakes):
    db, publisher = fakes
    status, payload = _call({"name": "Norah", "email": "norah@example.com"})
    assert status == 202
    assert payload == {"email": "norah@example.com", "status": "pending"}
    assert db.doc("users", "norah@example.com") == {
        "name": "Norah",
        "email": "norah@example.com",
        "status": "pending",
    }
    assert len(publisher.published) == 1
    topic, event = publisher.published[0]
    assert topic == "projects/test-project/topics/user-registered"
    # The event carries the minimum the subscriber needs — no
    # password hash, no internal ids.
    assert event == {"email": "norah@example.com", "name": "Norah"}


def test_email_is_trimmed_and_lowercased(fakes):
    db, _publisher = fakes
    status, _payload = _call(
        {"name": "  Norah  ", "email": "  NORAH@Example.COM "}
    )
    assert status == 202
    assert db.doc("users", "norah@example.com")["name"] == "Norah"


def test_duplicate_email_is_409_and_publishes_nothing(fakes):
    _db, publisher = fakes
    assert _call({"name": "Norah", "email": "norah@example.com"})[0] == 202
    status, payload = _call({"name": "Norah Again", "email": "norah@example.com"})
    assert status == 409
    assert payload == {"error": "email already registered"}
    assert len(publisher.published) == 1


def test_missing_name_is_400(fakes):
    status, payload = _call({"email": "norah@example.com"})
    assert status == 400
    assert payload == {"error": "name is required"}


def test_bad_email_is_400(fakes):
    for bad in ["not-an-email", "a@b", "@example.com", ""]:
        status, _payload = _call({"name": "Norah", "email": bad})
        assert status == 400


def test_non_json_body_is_400(fakes):
    status, payload = _call(body=ValueError("bad json"))
    assert status == 400
    assert payload == {"error": "body must be valid JSON"}


def test_non_dict_body_is_400(fakes):
    status, _payload = _call(body=["a", "list"])
    assert status == 400


def test_get_is_405(fakes):
    status, payload = _call(method="GET")
    assert status == 405


def test_a_retry_after_a_network_cut_cannot_duplicate(fakes):
    # The client retries the same signup after the first response
    # was lost: the email is the document id, so the retry is a 409,
    # not a second user and not a second event.
    db, publisher = fakes
    assert _call({"name": "Norah", "email": "norah@example.com"})[0] == 202
    assert _call({"name": "Norah", "email": "norah@example.com"})[0] == 409
    assert len(db._collections["users"]) == 1
    assert len(publisher.published) == 1


def test_options_cors_preflight_returns_204(fakes):
    body, status, headers = main.register_user(
        FakeRequest(method="OPTIONS", headers={"Origin": "https://allen5288.github.io"})
    )
    assert status == 204
    assert body == ""
    assert headers["Access-Control-Allow-Origin"] == "https://allen5288.github.io"
    assert headers["X-Frame-Options"] == "DENY"


def test_status_lookup_by_email_and_health(fakes):
    _db, _pub = fakes
    _call({"name": "Norah", "email": "norah@example.com"})

    payload, status, _h = main.register_user(
        FakeRequest(method="GET", args={"email": "norah@example.com"})
    )
    assert status == 200
    assert json.loads(payload) == {"email": "norah@example.com", "status": "pending"}

    payload_missing, status_missing, _h = main.register_user(
        FakeRequest(method="GET", args={"email": "missing@example.com"})
    )
    assert status_missing == 404
    assert json.loads(payload_missing) == {"error": "user not found"}

    payload_health, status_health, _h = main.register_user(
        FakeRequest(method="GET", path="/health")
    )
    assert status_health == 200
    assert json.loads(payload_health)["status"] == "ok"


def test_oversized_body_is_413(fakes):
    db, publisher = fakes
    status, payload = _call(
        {"name": "Norah", "email": "norah@example.com"},
        content_length=10000,
    )
    assert status == 413
    assert "bytes" in payload["error"]
    assert db._collections == {}
    assert publisher.published == []


def test_oversized_name_and_path_traversal_email_are_400(fakes):
    assert _call({"name": "a" * 101, "email": "ok@example.com"})[0] == 400
    for bad in ["a/b@example.com", "a..b@example.com", "x" * 250 + "@b.com"]:
        assert _call({"name": "Norah", "email": bad})[0] == 400


def test_rate_limit_blocks_and_ignores_spoofed_leftmost_xff(fakes, monkeypatch):
    monkeypatch.setattr(main, "RATE_LIMIT_PER_IP_MAX", 3)
    for i in range(3):
        st, _ = _call(
            {"name": "Norah", "email": f"u{i}@example.com"},
            headers={"X-Forwarded-For": f"1.1.1.{i}, 203.0.113.5"},
        )
        assert st == 202

    _body, status, headers = main.register_user(
        FakeRequest(
            method="POST",
            body={"name": "Norah", "email": "u99@example.com"},
            headers={"X-Forwarded-For": "9.9.9.9, 203.0.113.5"},
        )
    )
    assert status == 429
    assert int(headers["Retry-After"]) >= 1


def test_daily_write_quota_circuit_breaker(fakes, monkeypatch):
    db, publisher = fakes
    monkeypatch.setattr(main, "DAILY_WRITE_LIMIT", 2)
    assert _call({"name": "A", "email": "a@example.com"})[0] == 202
    assert _call({"name": "B", "email": "b@example.com"})[0] == 202

    _body, status, headers = main.register_user(
        FakeRequest(method="POST", body={"name": "C", "email": "c@example.com"})
    )
    assert status == 429
    assert int(headers["Retry-After"]) >= 1
    assert db.doc("users", "c@example.com") is None
    assert len(publisher.published) == 2


def test_security_headers_present(fakes):
    _body, status, headers = main.register_user(
        FakeRequest(method="GET", path="/health")
    )
    assert status == 200
    assert headers["X-Content-Type-Options"] == "nosniff"
    assert headers["X-Frame-Options"] == "DENY"
    assert headers["Cache-Control"] == "no-store"
    assert headers["Referrer-Policy"] == "no-referrer"
    assert "Access-Control-Allow-Origin" not in headers


def test_untrusted_origin_omits_acao_and_trusted_origin_allowed(fakes):
    _b1, s1, h1 = main.register_user(
        FakeRequest(method="GET", path="/health", headers={"Origin": "https://evil.example"})
    )
    assert s1 == 200
    assert "Access-Control-Allow-Origin" not in h1

    _b2, s2, h2 = main.register_user(
        FakeRequest(method="GET", path="/health", headers={"Origin": "https://allen5288.github.io"})
    )
    assert s2 == 200
    assert h2["Access-Control-Allow-Origin"] == "https://allen5288.github.io"
