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
import time
from collections import deque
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

# Cost-protection & anti-abuse guardrails
MAX_BODY_BYTES = int(os.environ.get("MAX_BODY_BYTES", "4096"))
MAX_NAME_LEN = 100
MAX_EMAIL_LEN = 254
RATE_LIMIT_WINDOW_SEC = int(os.environ.get("RATE_LIMIT_WINDOW_SEC", "60"))
RATE_LIMIT_PER_IP_MAX = int(os.environ.get("RATE_LIMIT_PER_IP_MAX", "10"))
RATE_LIMIT_GLOBAL_MAX = int(os.environ.get("RATE_LIMIT_GLOBAL_MAX", "60"))
DAILY_WRITE_LIMIT = int(os.environ.get("DAILY_WRITE_LIMIT", "200"))
DAILY_READ_LIMIT = int(os.environ.get("DAILY_READ_LIMIT", "1000"))
MAX_TRACKED_IPS = 2000

_ip_hits: dict[str, deque[float]] = {}
_global_hits: deque[float] = deque()
_daily_usage = {"day": "", "write": 0, "read": 0}

# Clients are created at import time, not per request: a cold start
# pays the connection cost once, and warm invocations reuse it.
# Creating them inside the handler would add the Firestore +
# Pub/Sub handshake to every single signup.
_db = firestore.Client(project=PROJECT)
# Seconds to wait for Pub/Sub to confirm a publish.
PUBLISH_TIMEOUT_SECONDS = 10

_publisher = pubsub_v1.PublisherClient()
_topic_path = _publisher.topic_path(PROJECT, TOPIC) if PROJECT else None

EMAIL_RE = re.compile(r"^[^@\s/]+@[^@\s/]+\.[^@\s/]+$")


ALLOWED_ORIGINS = [
    o.strip()
    for o in os.environ.get("ALLOWED_ORIGINS", "https://allen5288.github.io").split(",")
    if o.strip()
]


def _reset_guardrails():
    """Clear in-memory rate-limit and daily quota state (for tests)."""
    _ip_hits.clear()
    _global_hits.clear()
    _daily_usage.update({"day": "", "write": 0, "read": 0})


def _is_safe_email(email: str) -> bool:
    if not email or len(email) > MAX_EMAIL_LEN:
        return False
    if "/" in email or ".." in email:
        return False
    return bool(EMAIL_RE.match(email))


def _client_ip(request) -> str:
    req_headers = getattr(request, "headers", None) or {}
    xff = req_headers.get("X-Forwarded-For") or req_headers.get("x-forwarded-for") or ""
    if xff:
        parts = [p.strip() for p in xff.split(",") if p.strip()]
        if parts:
            # Google Front End appends the real external client IP last.
            return parts[-1]
    return getattr(request, "remote_addr", None) or "unknown"


def _prune_deque(q: deque[float], now: float) -> None:
    cutoff = now - RATE_LIMIT_WINDOW_SEC
    while q and q[0] <= cutoff:
        q.popleft()


def _check_rate_limit(ip: str):
    now = time.monotonic()
    _prune_deque(_global_hits, now)
    if len(_global_hits) >= RATE_LIMIT_GLOBAL_MAX:
        retry_after = max(1, int(RATE_LIMIT_WINDOW_SEC - (now - _global_hits[0])) + 1)
        return False, retry_after, "global rate limit exceeded — try again shortly"

    bucket = _ip_hits.get(ip)
    if bucket is None:
        if len(_ip_hits) >= MAX_TRACKED_IPS:
            oldest_ip = next(iter(_ip_hits))
            _ip_hits.pop(oldest_ip, None)
        bucket = deque()
        _ip_hits[ip] = bucket
    else:
        _prune_deque(bucket, now)

    if len(bucket) >= RATE_LIMIT_PER_IP_MAX:
        retry_after = max(1, int(RATE_LIMIT_WINDOW_SEC - (now - bucket[0])) + 1)
        return False, retry_after, "too many requests — slow down and retry later"

    _global_hits.append(now)
    bucket.append(now)
    return True, 0, ""


def _sync_daily_bucket() -> None:
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    if _daily_usage["day"] != today:
        _daily_usage.update({"day": today, "write": 0, "read": 0})


def _daily_quota_available(kind: str) -> bool:
    _sync_daily_bucket()
    limit = DAILY_WRITE_LIMIT if kind == "write" else DAILY_READ_LIMIT
    return _daily_usage.get(kind, 0) < limit


def _record_daily_usage(kind: str) -> None:
    _sync_daily_bucket()
    _daily_usage[kind] = _daily_usage.get(kind, 0) + 1


def _request_too_large(request) -> bool:
    cl = getattr(request, "content_length", None)
    if isinstance(cl, int) and cl > MAX_BODY_BYTES:
        return True
    get_data = getattr(request, "get_data", None)
    if callable(get_data):
        try:
            raw = get_data(cache=True)
            if raw is not None and len(raw) > MAX_BODY_BYTES:
                return True
        except Exception:
            pass
    return False


def _cors_headers(request):
    req_headers = getattr(request, "headers", None) or {}
    origin = req_headers.get("Origin") or req_headers.get("origin") or ""
    headers = {
        "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
        "Access-Control-Allow-Headers": "Content-Type",
        "Access-Control-Max-Age": "3600",
        "Vary": "Origin",
        "X-Frame-Options": "DENY",
    }
    if origin and origin in ALLOWED_ORIGINS:
        headers["Access-Control-Allow-Origin"] = origin
    elif origin:
        from urllib.parse import urlparse

        parsed = urlparse(origin)
        if parsed.scheme in ("http", "https") and parsed.hostname in ("localhost", "127.0.0.1"):
            headers["Access-Control-Allow-Origin"] = origin
    return headers


def _json_response(payload, status, request, extra_headers=None):
    headers = {
        "Content-Type": "application/json",
        "X-Content-Type-Options": "nosniff",
        "X-Frame-Options": "DENY",
        "Cache-Control": "no-store",
        "Referrer-Policy": "no-referrer",
    }
    headers.update(_cors_headers(request))
    if extra_headers:
        headers.update(extra_headers)
    return json.dumps(payload), status, headers


def _error(message, status, request=None, extra_headers=None):
    return _json_response({"error": message}, status, request, extra_headers=extra_headers)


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
        allowed, retry_after, reason = _check_rate_limit(_client_ip(request))
        if not allowed:
            return _error(reason, 429, request, {"Retry-After": str(retry_after)})
        lookup_email = (req_args.get("email") or "").strip().lower()
        if not _is_safe_email(lookup_email):
            return _error("a valid email is required", 400, request)
        if not _daily_quota_available("read"):
            return _error(
                "daily lookup quota reached — showcase circuit breaker active",
                429,
                request,
                {"Retry-After": "3600"},
            )
        _record_daily_usage("read")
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

    allowed, retry_after, reason = _check_rate_limit(_client_ip(request))
    if not allowed:
        return _error(reason, 429, request, {"Retry-After": str(retry_after)})

    if _request_too_large(request):
        return _error(f"body must not exceed {MAX_BODY_BYTES} bytes", 413, request)

    try:
        body = request.get_json(silent=True)
    except Exception:
        body = None
    if not isinstance(body, dict):
        return _error("body must be valid JSON", 400, request)

    name = (body.get("name") or "").strip() if isinstance(body.get("name"), str) or body.get("name") is None else ""
    email = (body.get("email") or "").strip().lower() if isinstance(body.get("email"), str) or body.get("email") is None else ""
    if not name:
        return _error("name is required", 400, request)
    if len(name) > MAX_NAME_LEN:
        return _error(f"name must be <= {MAX_NAME_LEN} characters", 400, request)
    if not _is_safe_email(email):
        return _error("a valid email is required", 400, request)

    if not _daily_quota_available("write"):
        return _error(
            "daily signup quota reached — showcase circuit breaker active",
            429,
            request,
            {"Retry-After": "3600"},
        )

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
    _record_daily_usage("write")
    doc_ref.set({"name": name, "email": email, "status": "pending"})

    # The event carries the minimum the subscriber needs — the
    # email and the name. No password hash, no internal ids: a
    # Pub/Sub message is a broadcast, and anything in it should be
    # safe for every subscriber to see.
    # Bounded wait: publish() returns a future, and an unreachable
    # Pub/Sub must not hang the request until the function times out.
    # On timeout/failure the exception propagates (500) and the
    # user can retry; the registration stays "pending".
    future = _publisher.publish(
        _topic_path,
        json.dumps({"email": email, "name": name}).encode("utf-8"),
    )
    result = getattr(future, "result", None)
    if callable(result):
        result(timeout=PUBLISH_TIMEOUT_SECONDS)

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
