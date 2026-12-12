"""Booking-reminder sender — the Pub/Sub subscriber (day 3).

The scan function (``main.send_booking_reminders``) decides and
publishes; this module delivers. A second Cloud Function subscribed
to the ``booking-reminders`` topic receives one message per reminder
and does three things: send it (through a seam), flip the Firestore
reminder document ``pending`` → ``sent`` (or ``failed``), and get
the retry semantics right.

Pub/Sub delivers at least once, never exactly once, so the whole
design is built around redelivery:

- **Dedupe on the reminder key.** The reminder document id is
  ``<bookingId>__<window>`` — the same key the scan recorded and
  put in the payload. A redelivered message whose document already
  says ``sent`` (or ``failed``) is a no-op ack, so a patient never
  gets the same reminder twice because Pub/Sub retried.
- **Transient failure raises.** If the sender hits a retryable
  error (provider 5xx, timeout, Firestore unavailable while marking
  sent), :func:`deliver_reminder` re-raises. The Functions
  Framework then returns an error for the event, Pub/Sub redelivers
  it later, and the reminder is retried instead of lost. Returning
  normally would ack the message and drop the reminder on the
  floor.
- **Poison is acked, not retried.** A malformed payload (not JSON,
  no reminder key, key that disagrees with its booking/window, no
  contact to send to) will never become valid by redelivering it,
  so it is logged and dropped — acked — instead of crashing the
  function into an endless retry loop. A permanent send failure
  (bad phone number, rejected address) is the same shape: mark the
  document ``failed`` with the reason, ack, move on.

The one gap no design here can close: if the send succeeds but
marking ``sent`` in Firestore fails, the redelivery sends again.
That is why the reminder key is passed to the provider seam as an
idempotency key — a real provider that honours it (most SMS/email
APIs do) makes the second send a no-op on their side too.

Sending itself sits behind the ``MessageSender`` seam, like the
store and publisher seams in ``main.py``. ``LoggingSender`` is the
default and the honest one for this case: it logs the message and
sends nothing to anyone. ``ProviderSender`` is the interface a
real SMS/email provider plugs into — channel chosen from the
contact (``@`` → email, otherwise SMS), provider object injected,
no SDK imported and no credentials read here. Nothing in this
module has ever contacted a patient.
"""

import base64
import json
import logging
from datetime import datetime, timezone

import reminders

logger = logging.getLogger(__name__)


class TransientSendError(Exception):
    """A retryable send failure — raise so Pub/Sub redelivers."""


class PermanentSendError(Exception):
    """A send failure retrying cannot fix — mark failed and ack."""


class SenderNotConfigured(TransientSendError):
    """No real provider is wired up.

    Transient on purpose: the reminder is not bad, the deployment
    is. Raising keeps the message for redelivery once a provider
    is configured, instead of acking it away or pretending a log
    line was a text message.
    """


def format_message(reminder):
    """The patient-facing text for one reminder. Pure, testable.

    Deliberately says "coming up" plus the appointment time rather
    than "tomorrow" / "in 2 hours": the window is when the scan
    noticed, not a promise about the clock, and a redelivered
    message must not become a lie.
    """
    name = reminder.get("patient_name") or "there"
    service = reminder.get("service") or "your appointment"
    return (
        f"Hi {name}, a reminder from the clinic: {service} "
        f"is coming up at {reminder.get('start_time', '')}. "
        "Reply to this message or call us if you need to reschedule."
    )


def channel_for(contact):
    """``"email"`` if the contact looks like an address, else ``"sms"``."""
    return "email" if "@" in (contact or "") else "sms"


class MessageSender:
    """The send seam: one method, one reminder, returns a provider id.

    Implementations raise :class:`TransientSendError` for retryable
    failures and :class:`PermanentSendError` for ones retrying
    cannot fix. ``idempotency_key`` is always the reminder key, so
    a redelivery after a successful-but-unrecorded send can be
    deduped by the provider as well.
    """

    def send(self, reminder, *, idempotency_key):
        raise NotImplementedError


class LoggingSender(MessageSender):
    """Logs the message and sends nothing — the default sender.

    This is the honest state of the case: no SMS/email provider
    account, no credentials, no patient contacted. ``sent`` records
    what would have gone out, for tests and local runs.
    """

    def __init__(self):
        self.sent = []

    def send(self, reminder, *, idempotency_key):
        message = format_message(reminder)
        channel = channel_for(reminder.get("contact", ""))
        logger.info(
            "deliver_booking_reminder: [log-only] %s to %s: %s",
            channel,
            reminder.get("contact", ""),
            message,
        )
        self.sent.append(
            {
                "reminder_key": reminder["reminder_key"],
                "channel": channel,
                "contact": reminder.get("contact", ""),
                "message": message,
                "idempotency_key": idempotency_key,
            }
        )
        return f"log-{len(self.sent)}"


class ProviderSender(MessageSender):
    """Adapter for a real SMS/email provider, injected — never imported.

    ``provider`` is any object with ``send_sms(contact, message,
    idempotency_key=...)`` and ``send_email(contact, message,
    idempotency_key=...)`` returning a provider message id. Wiring
    a real one (Twilio, SES, …) is a deployment decision with an
    account and credentials behind it, so this case ships the seam
    and the error mapping, not a provider. With no provider
    configured, sending raises :class:`SenderNotConfigured` rather
    than silently logging and claiming success.

    Error mapping is by exception name, so no provider SDK needs
    importing to classify its errors: names containing ``Permanent``
    / ``Invalid`` / ``Rejected`` are permanent, everything else is
    treated as transient — retrying a permanent error wastes a few
    redeliveries, but acking a transient one loses the reminder.
    """

    _PERMANENT_HINTS = ("Permanent", "Invalid", "Rejected")

    def __init__(self, provider=None):
        self._provider = provider

    def send(self, reminder, *, idempotency_key):
        if self._provider is None:
            raise SenderNotConfigured(
                "no SMS/email provider configured for ProviderSender"
            )
        contact = reminder.get("contact", "")
        message = format_message(reminder)
        send = (
            self._provider.send_email
            if channel_for(contact) == "email"
            else self._provider.send_sms
        )
        try:
            return send(contact, message, idempotency_key=idempotency_key)
        except (TransientSendError, PermanentSendError):
            raise
        except Exception as exc:  # noqa: BLE001 - mapped, then re-raised
            if any(hint in type(exc).__name__ for hint in self._PERMANENT_HINTS):
                raise PermanentSendError(str(exc)) from exc
            raise TransientSendError(str(exc)) from exc


def _validate(payload):
    """Return an error string if the payload is poison, else ``""``.

    Poison means redelivery cannot help: not a dict, missing
    fields, a reminder key that disagrees with its own booking id
    and window (someone else's message on the topic, or a corrupt
    publish), an unparseable appointment time, or nobody to send
    to. The key check matters most — the key is the dedupe, so a
    payload whose key lies about its booking must never be sent
    under that key.
    """
    if not isinstance(payload, dict):
        return "payload is not an object"
    for field in ("reminder_key", "booking_id", "window", "start_time"):
        if not payload.get(field):
            return f"missing {field}"
    try:
        expected = reminders.reminder_key(payload["booking_id"], payload["window"])
    except ValueError as exc:
        return str(exc)
    if payload["reminder_key"] != expected:
        return (
            f"reminder_key {payload['reminder_key']!r} does not match "
            f"booking/window ({expected!r})"
        )
    try:
        reminders.parse_time(payload["start_time"])
    except ValueError:
        return f"unparseable start_time: {payload['start_time']!r}"
    if not payload.get("contact"):
        return "missing contact"
    return ""


def _now_iso(now):
    now_utc = now if now.tzinfo is not None else now.replace(tzinfo=timezone.utc)
    return now_utc.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def deliver_reminder(payload, store, sender, now=None, message_id=None):
    """Deliver one reminder payload. Returns a result dict.

    ``{"status": "sent" | "duplicate" | "failed" | "dropped", ...}``
    for every outcome Pub/Sub should ack. Raises
    :class:`TransientSendError` (or whatever the store raises) for
    outcomes it should redeliver — the caller, an event function,
    lets that propagate so the delivery is retried.

    ``store`` is the same seam the scan uses, extended with
    ``get_reminder`` / ``update_reminder``. If no reminder document
    exists yet — the scan publishes before it records, so the
    message can win that race — the payload itself is recorded
    first, then sent: the payload and the document are the same
    dict by construction (``reminders.build_reminder``), so the
    audit trail loses nothing.
    """
    now = now or datetime.now(timezone.utc)
    problem = _validate(payload)
    if problem:
        logger.error("deliver_booking_reminder: dropping poison message: %s", problem)
        return {"status": "dropped", "reason": problem}

    key = payload["reminder_key"]
    existing = store.get_reminder(key)
    if existing is not None and existing.get("status") in ("sent", "failed"):
        # Redelivery of finished work: ack without sending again.
        logger.info(
            "deliver_booking_reminder: %s already %s, skipping",
            key,
            existing["status"],
        )
        return {"status": "duplicate", "reminder_key": key,
                "previous_status": existing["status"]}
    if existing is None:
        store.record_reminder(dict(payload, status="pending"))
        existing = store.get_reminder(key) or {}

    attempts = int(existing.get("attempts") or 0) + 1
    try:
        provider_id = sender.send(payload, idempotency_key=key)
    except PermanentSendError as exc:
        store.update_reminder(
            key,
            {
                "status": "failed",
                "attempts": attempts,
                "failed_at": _now_iso(now),
                "failure_reason": str(exc),
            },
        )
        logger.error("deliver_booking_reminder: %s failed permanently: %s", key, exc)
        return {"status": "failed", "reminder_key": key, "reason": str(exc)}
    except TransientSendError:
        # Record the attempt for visibility, but never let that
        # bookkeeping mask the original error — the raise is what
        # gets the message redelivered.
        try:
            store.update_reminder(key, {"attempts": attempts})
        except Exception:  # noqa: BLE001 - bookkeeping only
            logger.exception(
                "deliver_booking_reminder: could not record attempt for %s", key
            )
        raise

    # If this update fails, the exception propagates and Pub/Sub
    # redelivers; the provider idempotency key (the reminder key)
    # is what stops the patient getting it twice. See module docs.
    store.update_reminder(
        key,
        {
            "status": "sent",
            "attempts": attempts,
            "sent_at": _now_iso(now),
            "channel": channel_for(payload.get("contact", "")),
            "provider_id": provider_id,
            "message_id": message_id,
        },
    )
    logger.info("deliver_booking_reminder: %s sent via %s", key, provider_id)
    return {"status": "sent", "reminder_key": key, "provider_id": provider_id}


def decode_pubsub_event(cloud_event):
    """Pull ``(message_id, payload)`` out of a Pub/Sub CloudEvent.

    The Functions Framework hands the function a CloudEvent whose
    ``data["message"]["data"]`` is the JSON payload, base64-encoded,
    and ``messageId`` is Pub/Sub's id for the message. Anything
    malformed returns ``(message_id_or_None, None)`` — the caller
    acks it as poison instead of crashing into a retry loop.
    """
    message = (getattr(cloud_event, "data", None) or {}).get("message") or {}
    raw = message.get("data")
    if not raw:
        return message.get("messageId"), None
    try:
        payload = json.loads(base64.b64decode(raw).decode("utf-8"))
    except Exception:  # noqa: BLE001 - poison, handled by caller
        return message.get("messageId"), None
    return message.get("messageId"), payload


def handle_pubsub_event(cloud_event, store, sender, now=None):
    """One Pub/Sub delivery: decode, deliver, ack or raise.

    Malformed events are acked (``dropped``); transient failures
    propagate out of :func:`deliver_reminder` so the framework
    errors the delivery and Pub/Sub redelivers it.
    """
    message_id, payload = decode_pubsub_event(cloud_event)
    if payload is None:
        logger.error(
            "deliver_booking_reminder: dropping malformed Pub/Sub message %s",
            message_id,
        )
        return {"status": "dropped", "reason": "malformed Pub/Sub message",
                "message_id": message_id}
    return deliver_reminder(payload, store, sender, now=now, message_id=message_id)
