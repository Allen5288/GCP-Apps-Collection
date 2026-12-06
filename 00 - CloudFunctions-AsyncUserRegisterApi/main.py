"""AsyncUserRegisterApi on GCP — Cloud Functions (2nd gen) + Firestore + Pub/Sub.

POST / → validates the body, writes one Firestore document, publishes
one ``user-registered`` event, returns 202. The welcome email and the
profile setup happen in a second function in this file (commit 3,
``send_welcome``) that subscribes to the topic — the HTTP function
never waits on them.

Why 202 and not 201: the user is registered (the document exists),
but the registration is not *complete* — the welcome email has not
gone out yet. 202 says "accepted, still processing", which is the
honest status. A client that treats 202 as "done" is wrong in the
same way a client that treats 201 as "email sent" is wrong.

Deploy (commit 4 adds deploy.sh):
    gcloud functions deploy register-user --gen2 --runtime python312 \
        --trigger-http --allow-unauthenticated --entry-point register_user
    gcloud functions deploy send-welcome --gen2 --runtime python312 \
        --trigger-topic user-registered --entry-point send_welcome
"""

import base64
import json
import os
import re
from datetime import datetime, timezone

import functions_framework
from google.cloud import firestore, pubsub_v1

# One write on the fast path — see README, "The one difference
# that matters". No log document, no counter, no second write.
COLLECTION = "users"
# One welcome record per Pub/Sub message, keyed by the message id —
# that is what makes redelivery safe (see send_welcome).
WELCOME_COLLECTION = "welcomes"
TOPIC = os.environ.get("USER_REGISTERED_TOPIC", "user-registered")
PROJECT = os.environ.get("GCP_PROJECT")

# Clients are created at import time, not per request: a cold start
# pays the connection cost once, and warm invocations reuse it.
# Creating them inside the handler would add the Firestore +
# Pub/Sub handshake to every single signup.
_db = firestore.Client(project=PROJECT)
_publisher = pubsub_v1.PublisherClient()
_topic_path = _publisher.topic_path(PROJECT, TOPIC) if PROJECT else None

EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


ALLOWED_ORIGINS = [
    o.strip()
    for o in os.environ.get("ALLOWED_ORIGINS", "https://allen5288.github.io").split(",")
    if o.strip()
]


def _cors_headers(request):
    req_headers = getattr(request, "headers", None) or {}
    origin = req_headers.get("Origin") or req_headers.get("origin") or ""
    allowed = ALLOWED_ORIGINS[0] if ALLOWED_ORIGINS else "https://allen5288.github.io"
    if origin in ALLOWED_ORIGINS or origin.startswith("http://localhost:") or origin.startswith("http://127.0.0.1:"):
        allowed = origin
    return {
        "Access-Control-Allow-Origin": allowed,
        "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
        "Access-Control-Allow-Headers": "Content-Type",
        "Access-Control-Max-Age": "3600",
        "Vary": "Origin",
    }


def _json_response(payload, status, request):
    headers = {"Content-Type": "application/json"}
    headers.update(_cors_headers(request))
    return json.dumps(payload), status, headers


def _error(message, status, request=None):
    return _json_response({"error": message}, status, request)


@functions_framework.http
def register_user(request):
    """HTTP entry point. Returns (body, status, headers)."""
    if request.method == "OPTIONS":
        return "", 204, _cors_headers(request)

    req_path = getattr(request, "path", "") or ""
    req_args = getattr(request, "args", None) or {}

    if request.method == "GET" and req_path.rstrip("/") == "/health":
        return _json_response({"status": "ok", "service": "register-user"}, 200, request)

    if request.method == "GET" and "email" in req_args:
        lookup_email = (req_args.get("email") or "").strip().lower()
        if not EMAIL_RE.match(lookup_email):
            return _error("a valid email is required", 400, request)
        snap = _db.collection(COLLECTION).document(lookup_email).get()
        if not snap.exists:
            return _error("user not found", 404, request)
        data = snap.to_dict() or {}
        return _json_response(
            {"email": lookup_email, "status": data.get("status", "pending")},
            200,
            request,
        )

    if request.method != "POST":
        return _error("method not allowed — use POST", 405, request)

    try:
        body = request.get_json(silent=True)
    except Exception:
        body = None
    if not isinstance(body, dict):
        return _error("body must be valid JSON", 400, request)

    name = (body.get("name") or "").strip()
    email = (body.get("email") or "").strip().lower()
    if not name:
        return _error("name is required", 400, request)
    if not EMAIL_RE.match(email):
        return _error("a valid email is required", 400, request)

    # Firestore document id = the email. That makes a duplicate
    # signup the same document, not a second user — the same
    # idempotency rule as the AWS case (email as the key), and it
    # means a retry after a network cut cannot create a duplicate.
    # The check-then-write here is not atomic (two simultaneous
    # signups with the same email could both pass the check) — a
    # transaction version is a follow-up; the subscriber below does
    # not change that, it only reads the result.
    doc_ref = _db.collection(COLLECTION).document(email)
    if doc_ref.get().exists:
        return _error("email already registered", 409, request)
    doc_ref.set({"name": name, "email": email, "status": "pending"})

    # The event carries the minimum the subscriber needs — the
    # email and the name. No password hash, no internal ids: a
    # Pub/Sub message is a broadcast, and anything in it should be
    # safe for every subscriber to see.
    _publisher.publish(
        _topic_path,
        json.dumps({"email": email, "name": name}).encode("utf-8"),
    )

    return _json_response({"email": email, "status": "pending"}, 202, request)


def _decode_message(cloud_event):
    """Pull (message_id, payload) out of a Pub/Sub CloudEvent.

    The Functions Framework hands the function a CloudEvent whose
    ``data`` is the Pub/Sub message: ``data`` is the JSON payload,
    base64-encoded, and ``messageId`` is Pub/Sub's id for this
    delivery. Anything malformed returns (None, None) — the caller
    drops it instead of crashing, because a poison message that
    crashes the function is retried forever.
    """
    message = (cloud_event.data or {}).get("message") or {}
    raw = message.get("data")
    if not raw:
        return None, None
    try:
        payload = json.loads(base64.b64decode(raw).decode("utf-8"))
    except Exception:
        return None, None
    if not isinstance(payload, dict):
        return None, None
    return message.get("messageId"), payload


@functions_framework.cloud_event
def send_welcome(cloud_event):
    """Pub/Sub subscriber: record the welcome for a new registration.

    Pub/Sub delivers at least once, not exactly once — a message can
    arrive twice (a retry after a slow ack, a redelivery after a
    crash). So the welcome record's document id IS the Pub/Sub
    message id: the first delivery writes it, a redelivery finds it
    already there and does nothing, and the user can never get two
    welcomes for one signup. The user document moves pending →
    welcomed at the same time, so the book shows the registration
    finished end to end. A message for an unknown user still records
    the welcome — the welcome record is the source of truth, and a
    missing user doc is not worth failing the delivery over.
    Returns nothing: the Functions Framework ignores the return
    value of an event function.
    """
    message_id, payload = _decode_message(cloud_event)
    if not message_id or not payload.get("email"):
        print("send_welcome: dropping a malformed message (no id or email)")
        return
    welcome_ref = _db.collection(WELCOME_COLLECTION).document(message_id)
    if welcome_ref.get().exists:
        print(f"send_welcome: {message_id} already processed, skipping")
        return
    email = payload["email"]
    welcome_ref.set(
        {
            "email": email,
            "name": payload.get("name", ""),
            "message_id": message_id,
            "status": "welcome-sent",
            "sent_at": datetime.now(timezone.utc).isoformat(),
        }
    )
    user_ref = _db.collection(COLLECTION).document(email)
    user = user_ref.get()
    if user.exists:
        data = user.to_dict() or {}
        data["status"] = "welcomed"
        user_ref.set(data)
    print(f"send_welcome: welcome recorded for {email}")
