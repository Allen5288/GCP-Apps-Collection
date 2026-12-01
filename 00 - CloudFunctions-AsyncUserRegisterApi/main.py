"""AsyncUserRegisterApi on GCP — Cloud Functions (2nd gen) + Firestore + Pub/Sub.

POST / → validates the body, writes one Firestore document, publishes
one ``user-registered`` event, returns 202. The welcome email and the
profile setup happen in a second function (commit 3) that subscribes
to the topic — this function never waits on them.

Why 202 and not 201: the user is registered (the document exists),
but the registration is not *complete* — the welcome email has not
gone out yet. 202 says "accepted, still processing", which is the
honest status. A client that treats 202 as "done" is wrong in the
same way a client that treats 201 as "email sent" is wrong.

Deploy (commit 4 adds deploy.sh):
    gcloud functions deploy register-user --gen2 --runtime python312 \
        --trigger-http --allow-unauthenticated --entry-point register_user
"""

import json
import os
import re

import functions_framework
from google.cloud import firestore, pubsub_v1

# One write on the fast path — see README, "The one difference
# that matters". No log document, no counter, no second write.
COLLECTION = "users"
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


def _error(message, status):
    return json.dumps({"error": message}), status, {"Content-Type": "application/json"}


@functions_framework.http
def register_user(request):
    """HTTP entry point. Returns (body, status, headers)."""
    if request.method != "POST":
        return _error("method not allowed — use POST", 405)

    try:
        body = request.get_json(silent=True)
    except Exception:
        body = None
    if not isinstance(body, dict):
        return _error("body must be valid JSON", 400)

    name = (body.get("name") or "").strip()
    email = (body.get("email") or "").strip().lower()
    if not name:
        return _error("name is required", 400)
    if not EMAIL_RE.match(email):
        return _error("a valid email is required", 400)

    # Firestore document id = the email. That makes a duplicate
    # signup the same document, not a second user — the same
    # idempotency rule as the AWS case (email as the key), and it
    # means a retry after a network cut cannot create a duplicate.
    # The check-then-write here is not atomic (two simultaneous
    # signups with the same email could both pass the check) — the
    # transaction version lands in commit 3 with the subscriber.
    doc_ref = _db.collection(COLLECTION).document(email)
    if doc_ref.get().exists:
        return _error("email already registered", 409)
    doc_ref.set({"name": name, "email": email, "status": "pending"})

    # The event carries the minimum the subscriber needs — the
    # email and the name. No password hash, no internal ids: a
    # Pub/Sub message is a broadcast, and anything in it should be
    # safe for every subscriber to see.
    _publisher.publish(
        _topic_path,
        json.dumps({"email": email, "name": name}).encode("utf-8"),
    )

    return (
        json.dumps({"email": email, "status": "pending"}),
        202,
        {"Content-Type": "application/json"},
    )
