"""Local HTTP end-to-end test: live ingest server -> Pub/Sub push relay -> live worker server."""

import base64
import importlib.util
import json
import sys
import threading
import urllib.error
import urllib.request
from pathlib import Path
from types import SimpleNamespace

import pytest
from google.api_core.exceptions import AlreadyExists
from werkzeug.serving import make_server

ROOT = Path(__file__).resolve().parent.parent


def _load_module(name: str, file_path: Path):
    spec = importlib.util.spec_from_file_location(name, file_path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def _http_json(url: str, method: str = "GET", payload: dict | None = None):
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {"Content-Type": "application/json"} if payload is not None else {}
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            raw = resp.read().decode("utf-8")
            return resp.status, json.loads(raw) if raw else None
    except urllib.error.HTTPError as err:
        raw = err.read().decode("utf-8")
        return err.code, json.loads(raw) if raw else None


@pytest.fixture()
def live_pipeline(monkeypatch):
    ingest_mod = _load_module("ingest_e2e_app", ROOT / "services" / "ingest" / "app.py")
    worker_mod = _load_module("worker_e2e_app", ROOT / "services" / "worker" / "app.py")

    # 1. In-memory Firestore store for the worker service
    firestore_store = {}

    class FakeDocRef:
        def __init__(self, doc_id):
            self.doc_id = doc_id

        def create(self, data):
            if self.doc_id in firestore_store:
                raise AlreadyExists("Document already exists")
            firestore_store[self.doc_id] = data

    class FakeCollection:
        def document(self, doc_id):
            return FakeDocRef(doc_id)

    class FakeDB:
        def collection(self, _name):
            return FakeCollection()

    monkeypatch.setattr(worker_mod, "get_db", lambda: FakeDB())

    # Start live worker HTTP server
    worker_server = make_server("127.0.0.1", 0, worker_mod.app)
    worker_url = f"http://127.0.0.1:{worker_server.server_port}"
    worker_thread = threading.Thread(target=worker_server.serve_forever, daemon=True)
    worker_thread.start()

    # 2. Local Pub/Sub relay that forwards published messages to the live worker over HTTP
    push_results = []
    last_push_envelope = {}

    class LocalRelayPublisher:
        def __init__(self):
            self._seq = 0

        def topic_path(self, project, topic):
            return f"projects/{project}/topics/{topic}"

        def publish(self, _topic_path, data: bytes, **attributes):
            self._seq += 1
            msg_id = f"local-msg-{self._seq}"
            envelope = {
                "message": {
                    "data": base64.b64encode(data).decode("utf-8"),
                    "messageId": msg_id,
                    "attributes": attributes,
                },
                "subscription": "projects/local/subscriptions/order-events-worker-push",
            }
            last_push_envelope["latest"] = envelope
            status, _ = _http_json(f"{worker_url}/", method="POST", payload=envelope)
            push_results.append(status)

            future = SimpleNamespace(result=lambda timeout=10: msg_id)
            return future

    monkeypatch.setattr(ingest_mod, "PROJECT_ID", "local-test-project")
    monkeypatch.setattr(ingest_mod, "TOPIC_ID", "order-events-dev")
    monkeypatch.setattr(ingest_mod, "get_publisher", lambda: LocalRelayPublisher())

    # Start live ingest HTTP server
    ingest_server = make_server("127.0.0.1", 0, ingest_mod.app)
    ingest_url = f"http://127.0.0.1:{ingest_server.server_port}"
    ingest_thread = threading.Thread(target=ingest_server.serve_forever, daemon=True)
    ingest_thread.start()

    try:
        yield {
            "ingest_url": ingest_url,
            "worker_url": worker_url,
            "store": firestore_store,
            "push_results": push_results,
            "last_push_envelope": last_push_envelope,
        }
    finally:
        ingest_server.shutdown()
        worker_server.shutdown()


def test_e2e_ingest_to_worker_and_idempotency(live_pipeline):
    ingest_url = live_pipeline["ingest_url"]
    worker_url = live_pipeline["worker_url"]
    store = live_pipeline["store"]

    # Health checks
    status, body = _http_json(f"{ingest_url}/healthz")
    assert status == 200 and body == {"status": "ok"}

    status, body = _http_json(f"{worker_url}/healthz")
    assert status == 200 and body == {"status": "ok"}

    # 1. Send event to ingest HTTP server
    status, body = _http_json(
        f"{ingest_url}/events",
        method="POST",
        payload={
            "event_id": "e2e-evt-100",
            "event_type": "order.created",
            "payload": {"order_id": 100, "total": 49.5},
        },
    )
    assert status == 202
    assert body["status"] == "accepted"
    assert body["event_id"] == "e2e-evt-100"
    assert body["message_id"] == "local-msg-1"

    # 2. Verify Pub/Sub relay delivered to worker (204) and persisted to Firestore
    assert live_pipeline["push_results"] == [204]
    assert "e2e-evt-100" in store
    saved = store["e2e-evt-100"]
    assert saved["event_type"] == "order.created"
    assert saved["payload"] == {"order_id": 100, "total": 49.5}
    assert saved["pubsub_message_id"] == "local-msg-1"
    assert saved["processed_at"]

    # 3. Replay the exact Pub/Sub push envelope (at-least-once redelivery)
    replay_status, _ = _http_json(
        f"{worker_url}/",
        method="POST",
        payload=live_pipeline["last_push_envelope"]["latest"],
    )
    assert replay_status == 204
    assert len(store) == 1
    assert store["e2e-evt-100"] == saved

    # 4. Poison-pill payload returns 400 so Pub/Sub does not loop endlessly
    bad_status, bad_body = _http_json(
        f"{worker_url}/",
        method="POST",
        payload={"message": {"data": "not-valid-base64!!!"}},
    )
    assert bad_status == 400
    assert "error" in bad_body
