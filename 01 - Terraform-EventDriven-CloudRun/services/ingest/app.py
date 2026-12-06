"""Ingest Cloud Run service: validates incoming events, publishes to Pub/Sub, returns 202."""

import json
import os
import re
import time
import uuid
from collections import deque
from datetime import datetime, timezone

from flask import Flask, jsonify, request
from google.cloud import pubsub_v1

app = Flask(__name__)

MAX_BODY_BYTES = int(os.environ.get("MAX_BODY_BYTES", str(16 * 1024)))
app.config["MAX_CONTENT_LENGTH"] = MAX_BODY_BYTES

PROJECT_ID = os.environ.get("GCP_PROJECT", "")
TOPIC_ID = os.environ.get("PUBSUB_TOPIC", "order-events")
COLLECTION = os.environ.get("FIRESTORE_COLLECTION", "processed_events")
ENABLE_STATUS_READ = os.environ.get("ENABLE_STATUS_READ", "false").lower() == "true"
ALLOWED_ORIGINS = [
    o.strip()
    for o in os.environ.get("ALLOWED_ORIGINS", "https://allen5288.github.io").split(",")
    if o.strip()
]

SAFE_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,128}$")
MAX_EVENT_TYPE_LEN = 100
MAX_PAYLOAD_BYTES = 8192

RATE_LIMIT_WINDOW_SEC = int(os.environ.get("RATE_LIMIT_WINDOW_SEC", "60"))
RATE_LIMIT_PER_IP_MAX = int(os.environ.get("RATE_LIMIT_PER_IP_MAX", "15"))
RATE_LIMIT_GLOBAL_MAX = int(os.environ.get("RATE_LIMIT_GLOBAL_MAX", "60"))
DAILY_PUBLISH_LIMIT = int(os.environ.get("DAILY_PUBLISH_LIMIT", "200"))
MAX_TRACKED_IPS = 2000

_ip_hits: dict[str, deque[float]] = {}
_global_hits: deque[float] = deque()
_daily_usage = {"day": "", "publish": 0}

_publisher = None
_db = None


def _reset_guardrails():
    _ip_hits.clear()
    _global_hits.clear()
    _daily_usage.update({"day": "", "publish": 0})


def _client_ip() -> str:
    xff = request.headers.get("X-Forwarded-For", "")
    if xff:
        parts = [p.strip() for p in xff.split(",") if p.strip()]
        if parts:
            return parts[-1]
    return request.remote_addr or "unknown"


def _prune(q: deque[float], now: float) -> None:
    cutoff = now - RATE_LIMIT_WINDOW_SEC
    while q and q[0] <= cutoff:
        q.popleft()


def _check_rate_limit():
    now = time.monotonic()
    _prune(_global_hits, now)
    if len(_global_hits) >= RATE_LIMIT_GLOBAL_MAX:
        retry_after = max(1, int(RATE_LIMIT_WINDOW_SEC - (now - _global_hits[0])) + 1)
        return False, retry_after, "Global rate limit exceeded"

    ip = _client_ip()
    bucket = _ip_hits.get(ip)
    if bucket is None:
        if len(_ip_hits) >= MAX_TRACKED_IPS:
            _ip_hits.pop(next(iter(_ip_hits)), None)
        bucket = deque()
        _ip_hits[ip] = bucket
    else:
        _prune(bucket, now)

    if len(bucket) >= RATE_LIMIT_PER_IP_MAX:
        retry_after = max(1, int(RATE_LIMIT_WINDOW_SEC - (now - bucket[0])) + 1)
        return False, retry_after, "Too many requests"

    _global_hits.append(now)
    bucket.append(now)
    return True, 0, ""


def _daily_publish_available() -> bool:
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    if _daily_usage["day"] != today:
        _daily_usage.update({"day": today, "publish": 0})
    return _daily_usage["publish"] < DAILY_PUBLISH_LIMIT


def _record_publish() -> None:
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    if _daily_usage["day"] != today:
        _daily_usage.update({"day": today, "publish": 0})
    _daily_usage["publish"] += 1


def get_publisher():
    global _publisher
    if _publisher is None:
        _publisher = pubsub_v1.PublisherClient()
    return _publisher


def get_db():
    global _db
    if _db is None:
        from google.cloud import firestore

        _db = firestore.Client(project=PROJECT_ID or None)
    return _db


def get_topic_path(publisher):
    return publisher.topic_path(PROJECT_ID, TOPIC_ID)


def _allowed_origin(req_origin):
    if req_origin and (
        req_origin in ALLOWED_ORIGINS
        or req_origin.startswith("http://localhost:")
        or req_origin.startswith("http://127.0.0.1:")
    ):
        return req_origin
    return ALLOWED_ORIGINS[0] if ALLOWED_ORIGINS else "https://allen5288.github.io"


@app.errorhandler(413)
def handle_payload_too_large(_err):
    return jsonify({"error": "Request body too large"}), 413


@app.after_request
def add_cors_headers(response):
    origin = _allowed_origin(request.headers.get("Origin", ""))
    response.headers["Access-Control-Allow-Origin"] = origin
    response.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
    response.headers["Access-Control-Allow-Headers"] = "Content-Type"
    response.headers["Access-Control-Max-Age"] = "3600"
    response.headers["Vary"] = "Origin"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Cache-Control"] = "no-store"
    response.headers["Referrer-Policy"] = "no-referrer"
    return response


@app.route("/events", methods=["OPTIONS"])
@app.route("/events/<event_id>", methods=["OPTIONS"])
def events_preflight(event_id=None):
    return "", 204


@app.get("/healthz")
def healthz():
    return jsonify({"status": "ok"}), 200


@app.get("/events/<event_id>")
def get_event_status(event_id):
    allowed, retry_after, reason = _check_rate_limit()
    if not allowed:
        resp = jsonify({"error": reason})
        resp.status_code = 429
        resp.headers["Retry-After"] = str(retry_after)
        return resp
    if not SAFE_ID_RE.match(event_id) or ".." in event_id:
        return jsonify({"error": "Invalid event_id format"}), 400
    if not ENABLE_STATUS_READ:
        return jsonify({"error": "status read endpoint is disabled"}), 404
    db = get_db()
    snap = db.collection(COLLECTION).document(event_id).get()
    if not snap.exists:
        return jsonify({"event_id": event_id, "status": "pending"}), 202
    data = snap.to_dict() or {}
    return (
        jsonify(
            {
                "event_id": event_id,
                "status": "processed",
                "event_type": data.get("event_type"),
                "processed_at": data.get("processed_at"),
            }
        ),
        200,
    )


@app.post("/events")
def ingest_event():
    allowed, retry_after, reason = _check_rate_limit()
    if not allowed:
        resp = jsonify({"error": reason})
        resp.status_code = 429
        resp.headers["Retry-After"] = str(retry_after)
        return resp

    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        return jsonify({"error": "Request body must be valid JSON"}), 400

    event_type = (body.get("event_type") or "").strip() if isinstance(body.get("event_type"), str) else ""
    payload = body.get("payload")
    if not event_type or len(event_type) > MAX_EVENT_TYPE_LEN or not SAFE_ID_RE.match(event_type):
        return jsonify({"error": "event_type is required (1-100 safe chars)"}), 400
    if not isinstance(payload, dict):
        return jsonify({"error": "payload must be a JSON object"}), 400
    if len(json.dumps(payload).encode("utf-8")) > MAX_PAYLOAD_BYTES:
        return jsonify({"error": f"payload exceeds {MAX_PAYLOAD_BYTES} bytes"}), 400

    raw_event_id = body.get("event_id")
    if raw_event_id is None:
        event_id = str(uuid.uuid4())
    else:
        if not isinstance(raw_event_id, str):
            return jsonify({"error": "event_id must be a string"}), 400
        event_id = raw_event_id.strip() or str(uuid.uuid4())
        if not SAFE_ID_RE.match(event_id) or ".." in event_id:
            return jsonify({"error": "Invalid event_id format"}), 400

    envelope = {
        "event_id": event_id,
        "event_type": event_type,
        "payload": payload,
        "received_at": datetime.now(timezone.utc).isoformat(),
    }

    if not PROJECT_ID:
        return jsonify({"error": "GCP_PROJECT is not configured"}), 500

    if not _daily_publish_available():
        resp = jsonify({"error": "Daily event quota reached — circuit breaker active"})
        resp.status_code = 429
        resp.headers["Retry-After"] = "3600"
        return resp
    _record_publish()

    publisher = get_publisher()
    topic_path = get_topic_path(publisher)
    future = publisher.publish(
        topic_path,
        json.dumps(envelope).encode("utf-8"),
        event_id=event_id,
        event_type=event_type,
    )
    message_id = future.result(timeout=10)

    return (
        jsonify(
            {
                "status": "accepted",
                "event_id": event_id,
                "message_id": message_id,
            }
        ),
        202,
    )


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "8080"))
    app.run(host="0.0.0.0", port=port)
