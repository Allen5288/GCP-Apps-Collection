"""Ingest Cloud Run service: validates incoming events, publishes to Pub/Sub, returns 202."""

import json
import os
import uuid
from datetime import datetime, timezone

from flask import Flask, jsonify, request
from google.cloud import pubsub_v1

app = Flask(__name__)

PROJECT_ID = os.environ.get("GCP_PROJECT", "")
TOPIC_ID = os.environ.get("PUBSUB_TOPIC", "order-events")
COLLECTION = os.environ.get("FIRESTORE_COLLECTION", "processed_events")
ENABLE_STATUS_READ = os.environ.get("ENABLE_STATUS_READ", "false").lower() == "true"
ALLOWED_ORIGINS = [
    o.strip()
    for o in os.environ.get("ALLOWED_ORIGINS", "https://allen5288.github.io").split(",")
    if o.strip()
]

_publisher = None
_db = None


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


@app.after_request
def add_cors_headers(response):
    origin = _allowed_origin(request.headers.get("Origin", ""))
    response.headers["Access-Control-Allow-Origin"] = origin
    response.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
    response.headers["Access-Control-Allow-Headers"] = "Content-Type"
    response.headers["Access-Control-Max-Age"] = "3600"
    response.headers["Vary"] = "Origin"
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
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        return jsonify({"error": "Request body must be valid JSON"}), 400

    event_type = (body.get("event_type") or "").strip()
    payload = body.get("payload")
    if not event_type:
        return jsonify({"error": "event_type is required"}), 400
    if not isinstance(payload, dict):
        return jsonify({"error": "payload must be a JSON object"}), 400

    event_id = (body.get("event_id") or "").strip() or str(uuid.uuid4())
    envelope = {
        "event_id": event_id,
        "event_type": event_type,
        "payload": payload,
        "received_at": datetime.now(timezone.utc).isoformat(),
    }

    if not PROJECT_ID:
        return jsonify({"error": "GCP_PROJECT is not configured"}), 500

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
