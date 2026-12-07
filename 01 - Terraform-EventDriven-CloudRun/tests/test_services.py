"""Unit tests for ingest and worker Cloud Run services using local fakes."""

import base64
import importlib.util
import json
import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from google.api_core.exceptions import AlreadyExists

ROOT = Path(__file__).resolve().parent.parent


def _load_module(name: str, file_path: Path):
    spec = importlib.util.spec_from_file_location(name, file_path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture()
def ingest_client(monkeypatch):
    ingest_mod = _load_module("ingest_app", ROOT / "services" / "ingest" / "app.py")
    ingest_mod._reset_guardrails()
    monkeypatch.setattr(ingest_mod, "PROJECT_ID", "test-project")
    monkeypatch.setattr(ingest_mod, "TOPIC_ID", "order-events-dev")

    fake_future = MagicMock()
    fake_future.result.return_value = "msg-123"

    fake_publisher = MagicMock()
    fake_publisher.topic_path.return_value = "projects/test-project/topics/order-events-dev"
    fake_publisher.publish.return_value = fake_future

    monkeypatch.setattr(ingest_mod, "get_publisher", lambda: fake_publisher)

    client = ingest_mod.app.test_client()
    return client, fake_publisher


@pytest.fixture()
def worker_client(monkeypatch):
    worker_mod = _load_module("worker_app", ROOT / "services" / "worker" / "app.py")

    store = {}

    class FakeDocRef:
        def __init__(self, doc_id):
            self.doc_id = doc_id

        def create(self, data):
            if self.doc_id in store:
                raise AlreadyExists("Document already exists")
            store[self.doc_id] = data

    class FakeCollection:
        def document(self, doc_id):
            return FakeDocRef(doc_id)

    class FakeDB:
        def collection(self, _name):
            return FakeCollection()

    monkeypatch.setattr(worker_mod, "get_db", lambda: FakeDB())

    client = worker_mod.app.test_client()
    return client, store


def test_ingest_healthz(ingest_client):
    client, _ = ingest_client
    resp = client.get("/healthz")
    assert resp.status_code == 200
    assert resp.get_json() == {"status": "ok"}


def test_ingest_validation_errors(ingest_client):
    client, fake_publisher = ingest_client

    resp = client.post("/events", data="not-json", content_type="application/json")
    assert resp.status_code == 400

    resp = client.post("/events", json={"event_type": "", "payload": {}})
    assert resp.status_code == 400

    resp = client.post("/events", json={"event_type": "order.created", "payload": "bad"})
    assert resp.status_code == 400

    fake_publisher.publish.assert_not_called()


def test_ingest_publishes_and_returns_202(ingest_client):
    client, fake_publisher = ingest_client
    resp = client.post(
        "/events",
        json={
            "event_id": "evt-001",
            "event_type": "order.created",
            "payload": {"order_id": 42, "total": 19.99},
        },
    )
    assert resp.status_code == 202
    data = resp.get_json()
    assert data == {
        "status": "accepted",
        "event_id": "evt-001",
        "message_id": "msg-123",
    }
    fake_publisher.publish.assert_called_once()


def test_worker_healthz(worker_client):
    client, _ = worker_client
    resp = client.get("/healthz")
    assert resp.status_code == 200


def test_worker_rejects_malformed_push(worker_client):
    client, store = worker_client
    resp = client.post("/", json={"message": {"data": "not-base64!!!"}})
    assert resp.status_code == 400
    assert store == {}


def test_worker_idempotent_processing(worker_client):
    client, store = worker_client

    event = {
        "event_id": "evt-001",
        "event_type": "order.created",
        "payload": {"order_id": 42},
        "received_at": "2026-12-01T00:00:00+00:00",
    }
    encoded = base64.b64encode(json.dumps(event).encode("utf-8")).decode("utf-8")
    push_body = {"message": {"data": encoded, "messageId": "msg-123"}}

    # First delivery stores the document
    resp1 = client.post("/", json=push_body)
    assert resp1.status_code == 204
    assert "evt-001" in store
    assert store["evt-001"]["event_type"] == "order.created"

    # Duplicate delivery succeeds with 204 without overwriting
    resp2 = client.post("/", json=push_body)
    assert resp2.status_code == 204
    assert len(store) == 1


def test_ingest_cors_headers(ingest_client):
    client, _ = ingest_client
    resp = client.options("/events", headers={"Origin": "https://allen5288.github.io"})
    assert resp.status_code == 204
    assert resp.headers["Access-Control-Allow-Origin"] == "https://allen5288.github.io"
    assert "POST" in resp.headers["Access-Control-Allow-Methods"]


def test_ingest_status_read_disabled_and_enabled(monkeypatch):
    ingest_mod = _load_module("ingest_app_status", ROOT / "services" / "ingest" / "app.py")
    ingest_mod._reset_guardrails()
    client = ingest_mod.app.test_client()

    monkeypatch.setattr(ingest_mod, "ENABLE_STATUS_READ", False)
    assert client.get("/events/evt-1").status_code == 404

    class FakeSnap:
        exists = True

        def to_dict(self):
            return {"event_type": "order.created", "processed_at": "2026-12-05T00:00:00Z"}

    class FakeDoc:
        def get(self):
            return FakeSnap()

    class FakeCol:
        def document(self, _id):
            return FakeDoc()

    class FakeDB:
        def collection(self, _name):
            return FakeCol()

    monkeypatch.setattr(ingest_mod, "ENABLE_STATUS_READ", True)
    monkeypatch.setattr(ingest_mod, "get_db", lambda: FakeDB())
    resp = client.get("/events/evt-1")
    assert resp.status_code == 200
    assert resp.get_json()["status"] == "processed"


def test_ingest_security_and_bill_guardrails(monkeypatch):
    ingest_mod = _load_module("ingest_app_sec", ROOT / "services" / "ingest" / "app.py")
    ingest_mod._reset_guardrails()
    monkeypatch.setattr(ingest_mod, "PROJECT_ID", "test-project")
    monkeypatch.setattr(ingest_mod, "TOPIC_ID", "order-events-dev")

    fake_future = MagicMock()
    fake_future.result.return_value = "msg-1"
    fake_publisher = MagicMock()
    fake_publisher.topic_path.return_value = "projects/test-project/topics/order-events-dev"
    fake_publisher.publish.return_value = fake_future
    monkeypatch.setattr(ingest_mod, "get_publisher", lambda: fake_publisher)

    client = ingest_mod.app.test_client()

    # 1) Invalid event_id rejected
    bad_id = client.post(
        "/events",
        json={"event_id": "bad..id", "event_type": "order.created", "payload": {}},
    )
    assert bad_id.status_code == 400

    # 2) Oversized body -> 413
    oversized = client.post(
        "/events",
        data="x" * (20 * 1024),
        content_type="application/json",
    )
    assert oversized.status_code == 413

    # 3) Per-IP rate limit cannot be bypassed via leftmost X-Forwarded-For spoofing
    monkeypatch.setattr(ingest_mod, "RATE_LIMIT_PER_IP_MAX", 2)
    for idx in range(2):
        r = client.post(
            "/events",
            headers={"X-Forwarded-For": f"1.1.1.{idx}, 203.0.113.9"},
            json={"event_id": f"evt-{idx}", "event_type": "order.created", "payload": {}},
        )
        assert r.status_code == 202
    blocked = client.post(
        "/events",
        headers={"X-Forwarded-For": "9.9.9.9, 203.0.113.9"},
        json={"event_id": "evt-99", "event_type": "order.created", "payload": {}},
    )
    assert blocked.status_code == 429
    assert int(blocked.headers["Retry-After"]) >= 1
    assert blocked.headers["X-Content-Type-Options"] == "nosniff"

    # 4) Daily publish quota circuit breaker stops Pub/Sub calls
    ingest_mod._reset_guardrails()
    monkeypatch.setattr(ingest_mod, "RATE_LIMIT_PER_IP_MAX", 100)
    monkeypatch.setattr(ingest_mod, "DAILY_PUBLISH_LIMIT", 1)
    assert (
        client.post(
            "/events",
            json={"event_id": "evt-a", "event_type": "order.created", "payload": {}},
        ).status_code
        == 202
    )
    quota_hit = client.post(
        "/events",
        json={"event_id": "evt-b", "event_type": "order.created", "payload": {}},
    )
    assert quota_hit.status_code == 429
    assert fake_publisher.publish.call_count == 3

    # 5) Strict CORS omits untrusted Origin & sets X-Frame-Options: DENY
    untrusted = client.get("/healthz", headers={"Origin": "https://evil.example"})
    assert untrusted.status_code == 200
    assert "Access-Control-Allow-Origin" not in untrusted.headers
    assert untrusted.headers["X-Frame-Options"] == "DENY"

    trusted = client.get("/healthz", headers={"Origin": "https://allen5288.github.io"})
    assert trusted.headers["Access-Control-Allow-Origin"] == "https://allen5288.github.io"
