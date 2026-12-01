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

_publisher = None


def get_publisher():
    global _publisher
    if _publisher is None:
        _publisher = pubsub_v1.PublisherClient()
    return _publisher


def get_topic_path(publisher):
    return publisher.topic_path(PROJECT_ID, TOPIC_ID)


@app.get("/healthz")
def healthz():
    return jsonify({"status": "ok"}), 200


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
