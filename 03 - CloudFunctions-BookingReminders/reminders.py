"""Booking-reminder rules — pure logic, no GCP imports.

The physio clinic (the same clinic as the AI Apps Physio Clinic
Assistant and the Azure Functions booking-reminders case) loses
money on no-shows. A patient who gets a nudge 24 hours before and
again 2 hours before is far more likely to turn up — or to cancel
in time for the slot to be rebooked. This module decides *which*
bookings are due a reminder and *which* window it is. It knows
nothing about Firestore, Pub/Sub or HTTP: given a booking dict and
a "now", it returns a decision. That is what makes it testable with
no credentials and no network.

The rule, in one sentence: a confirmed booking whose appointment
starts within the next 24 hours is due its 24h reminder, and one
starting within the next 2 hours is due its 2h reminder instead —
and a reminder is never sent twice for the same booking + window.

Why "smallest window that applies" instead of one reminder per
window independently: a booking 90 minutes away is inside both
windows. Sending both the 24h and the 2h text at once would spam
the patient with two messages saying nearly the same thing, and the
24h one would be a lie (it is not 24 hours away). The 2h reminder
is the truthful one, so it wins. A booking 20 hours away is only
inside the 24h window, so it gets that one. Each window is sent at
most once per booking — the handler records the reminder before (or
as) it publishes, and checks the record first — so a re-run of the
scheduled function is a no-op for bookings already reminded.

Times are ISO 8601 strings in the booking (``2026-12-12T09:00:00+11:00``
or ``...Z``); a naive timestamp (no offset) is read as UTC. All
comparisons happen in UTC so a clinic in Sydney and a function in
``australia-southeast1`` cannot disagree about "24 hours away".
"""

from datetime import datetime, timezone

# Reminder windows, longest first. The value is seconds before the
# appointment the reminder is due from. A booking is due the
# *smallest* window whose threshold it is inside — see module
# docstring for why.
WINDOWS = (
    ("24h", 24 * 60 * 60),
    ("2h", 2 * 60 * 60),
)

# Only a confirmed booking gets reminded. Anything else is a skip
# with a reason, never an error: a cancelled booking must not get a
# "see you tomorrow" text, and a completed one is already done.
REMINDABLE_STATUS = "confirmed"


def parse_time(value):
    """Parse an ISO 8601 timestamp to an aware UTC datetime.

    Raises ``ValueError`` on anything unparseable. A naive timestamp
    is assumed to be UTC — bookings are written by the clinic API in
    UTC, and guessing a local zone would be worse than assuming.
    """
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            raise ValueError("empty start_time")
        if text.endswith(("Z", "z")):
            text = text[:-1] + "+00:00"
        try:
            parsed = datetime.fromisoformat(text)
        except ValueError:
            raise ValueError(f"unparseable start_time: {value!r}") from None
    else:
        raise ValueError(f"start_time must be a string, got {type(value).__name__}")
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def reminder_key(booking_id, window):
    """The idempotent key for one booking + one window.

    Used both as the Firestore reminder document id and as the
    dedupe key in the Pub/Sub payload, so a redelivery of the same
    reminder is recognisable on both sides. Booking ids are
    Firestore document ids (no slashes); anything else is rejected
    rather than silently producing a nested path.
    """
    if not booking_id or not isinstance(booking_id, str):
        raise ValueError("booking_id must be a non-empty string")
    if "/" in booking_id or booking_id.strip() != booking_id:
        raise ValueError(f"unsafe booking_id for a document id: {booking_id!r}")
    if window not in {name for name, _ in WINDOWS}:
        raise ValueError(f"unknown reminder window: {window!r}")
    return f"{booking_id}__{window}"


def reminder_due(booking, now):
    """Which reminder window a booking is due, or ``None``.

    ``booking`` needs ``start_time`` (ISO 8601) and nothing else.
    ``now`` is an aware datetime (naive is read as UTC). Returns the
    window name (``"24h"`` or ``"2h"``) or ``None`` if the appointment
    is too far away, already started, or in the past.

    Boundary behaviour, decided once and tested: a booking starting
    in exactly 24 hours is due its 24h reminder (``<=``), one
    starting in exactly 2 hours is due its 2h reminder, and one
    starting *now* is not due anything — there is no point reminding
    someone about an appointment that has already started.
    """
    start = parse_time(booking.get("start_time"))
    now_utc = now if now.tzinfo is not None else now.replace(tzinfo=timezone.utc)
    now_utc = now_utc.astimezone(timezone.utc)
    seconds = (start - now_utc).total_seconds()
    if seconds <= 0:
        return None
    for name, window_seconds in sorted(WINDOWS, key=lambda w: w[1]):
        if seconds <= window_seconds:
            return name
    return None


def should_remind(booking, now, already_sent):
    """Decide whether to remind about ``booking`` right now.

    ``already_sent`` is a set of reminder keys (see
    :func:`reminder_key`) already recorded for this booking — the
    handler passes what Firestore holds, so a re-run never
    double-sends. Returns ``(True, window, "")`` when a reminder
    should go out, or ``(False, None, reason)`` with a short
    machine-readable reason otherwise. A skip is a normal outcome,
    not an error: most bookings on any given run are too early, and
    the handler logs the reason and moves on.

    Reasons: ``"missing-id"``, ``"missing-start_time"``,
    ``"bad-start_time"``, ``"cancelled"``, ``"completed"``,
    ``"not-confirmed"`` (any other non-confirmed status),
    ``"in-the-past"``, ``"too-early"``, ``"already-sent"``.
    """
    booking_id = booking.get("id")
    if not booking_id:
        return False, None, "missing-id"
    if not booking.get("start_time"):
        return False, None, "missing-start_time"
    try:
        window = reminder_due(booking, now)
    except ValueError:
        return False, None, "bad-start_time"
    status = booking.get("status")
    if status == "cancelled":
        return False, None, "cancelled"
    if status == "completed":
        return False, None, "completed"
    if status != REMINDABLE_STATUS:
        return False, None, "not-confirmed"
    if window is None:
        start = parse_time(booking["start_time"])
        now_utc = now if now.tzinfo is not None else now.replace(tzinfo=timezone.utc)
        if (start - now_utc.astimezone(timezone.utc)).total_seconds() <= 0:
            return False, None, "in-the-past"
        return False, None, "too-early"
    key = reminder_key(booking_id, window)
    if key in already_sent:
        return False, None, "already-sent"
    return True, window, ""


def build_reminder(booking, window, now):
    """Build the reminder record + Pub/Sub payload for one booking.

    One dict serves both sides: the handler writes it as the
    Firestore reminder document (id :func:`reminder_key`) and
    publishes the same dict as the Pub/Sub message, so the sender
    (day 3) and the audit trail can never disagree about what was
    sent. ``created_at`` is the run time in UTC, not the appointment
    time — the appointment time is ``start_time``.
    """
    now_utc = now if now.tzinfo is not None else now.replace(tzinfo=timezone.utc)
    now_utc = now_utc.astimezone(timezone.utc)
    return {
        "reminder_key": reminder_key(booking["id"], window),
        "booking_id": booking["id"],
        "window": window,
        "patient_name": booking.get("patient_name", ""),
        "contact": booking.get("contact", ""),
        "service": booking.get("service", ""),
        "start_time": booking["start_time"],
        "status": "pending",
        "created_at": now_utc.isoformat().replace("+00:00", "Z"),
    }
