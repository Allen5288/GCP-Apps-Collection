"""Worker Cloud Run service: receives Pub/Sub push events and writes idempotently to Firestore."""

import base64
import json
import os
from datetime import datetime, timezone

from flask import Flask, jsonify, request
from google.api_core.exceptions import AlreadyExists
from google.cloud import firestore

app = Flask(__name__)

PROJECT_ID = os.environ.get("GCP_PROJECT", "")
COLLECTION = os.environ.get("FIRESTORE_COLLECTION", "processed_events")

_db = None


def get_db():
    global _db
    if _db is None:
        _db = firestore.Client(project=PROJECT_ID or None)
    return _db


@app.get("/healthz")
def healthz():
    return jsonify({"status": "ok"}), 200


@app.post("/")
def handle_pubsub_push():
    envelope = request.get_json(silent=True)
    if not isinstance(envelope, dict) or "message" not in envelope:
        return jsonify({"error": "Invalid Pub/Sub push envelope"}), 400

    message = envelope["message"]
    raw_data = message.get("data")
    if not raw_data:
        return jsonify({"error": "Missing message.data"}), 400

    try:
        decoded = base64.b64decode(raw_data).decode("utf-8")
        event = json.loads(decoded)
    except Exception:
        # Return 400 so Pub/Sub does not endlessly retry malformed poison pills
        return jsonify({"error": "Malformed base64/JSON payload"}), 400

    event_id = (event.get("event_id") or "").strip()
    event_type = (event.get("event_type") or "").strip()
    if not event_id or not event_type:
        return jsonify({"error": "event_id and event_type are required"}), 400

    db = get_db()
    doc_ref = db.collection(COLLECTION).document(event_id)

    try:
        # Idempotent write: create() fails with AlreadyExists on redelivery
        doc_ref.create(
            {
                "event_id": event_id,
                "event_type": event_type,
                "payload": event.get("payload", {}),
                "received_at": event.get("received_at"),
                "processed_at": datetime.now(timezone.utc).isoformat(),
                "pubsub_message_id": message.get("messageId"),
            }
        )
    except AlreadyExists:
        # Safe duplicate delivery — acknowledge with 204 so Pub/Sub stops retrying
        return "", 204

    return "", 204


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "8080"))
    app.run(host="0.0.0.0", port=port)
