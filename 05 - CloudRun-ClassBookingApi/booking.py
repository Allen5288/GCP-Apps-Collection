"""Pure class-booking rules for a yoga/pilates studio — no GCP imports.

A class session has a fixed capacity (mats/reformers in the room).
Spots left is *derived* from the active bookings on every read,
never stored as a counter: cancelling a booking frees its spot
automatically and there is no counter to drift out of sync.
"""

from __future__ import annotations

import hashlib
import re
from datetime import datetime, timezone

_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
MAX_CAPACITY = 100


class ValidationError(ValueError):
    """Raised with a client-safe message when input is invalid."""


def _text(payload: dict, field: str, limit: int = 80) -> str:
    value = payload.get(field)
    if not isinstance(value, str) or not value.strip():
        raise ValidationError(f"{field} is required")
    if len(value.strip()) > limit:
        raise ValidationError(f"{field} must be {limit} characters or fewer")
    return value.strip()


def normalise_email(value: object) -> str:
    if not isinstance(value, str) or not _EMAIL_RE.match(value.strip()):
        raise ValidationError("email must be a valid email address")
    return value.strip().lower()


def parse_starts_at(value: object) -> datetime:
    if not isinstance(value, str):
        raise ValidationError("starts_at must be an ISO 8601 datetime")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        raise ValidationError("starts_at must be an ISO 8601 datetime") from None
    if parsed.tzinfo is None:
        raise ValidationError("starts_at must include a timezone offset")
    return parsed.astimezone(timezone.utc)


def validate_class(payload: object, *, now: datetime) -> dict:
    """Validate a create-class request; return the cleaned fields."""
    if not isinstance(payload, dict):
        raise ValidationError("body must be a JSON object")
    capacity = payload.get("capacity")
    if isinstance(capacity, bool) or not isinstance(capacity, int):
        raise ValidationError("capacity must be an integer")
    if not 1 <= capacity <= MAX_CAPACITY:
        raise ValidationError(f"capacity must be between 1 and {MAX_CAPACITY}")
    duration = payload.get("duration_minutes", 60)
    if isinstance(duration, bool) or not isinstance(duration, int):
        raise ValidationError("duration_minutes must be an integer")
    if not 15 <= duration <= 240:
        raise ValidationError("duration_minutes must be between 15 and 240")
    starts_at = parse_starts_at(payload.get("starts_at"))
    if starts_at <= now:
        raise ValidationError("starts_at must be in the future")
    return {
        "title": _text(payload, "title"),
        "instructor": _text(payload, "instructor"),
        "starts_at": starts_at.isoformat(),
        "capacity": capacity,
        "duration_minutes": duration,
    }


def class_id(cleaned: dict) -> str:
    """Deterministic id: same title/instructor/start is one session.

    Creating the same session twice (double-tap, retried request)
    maps to the same document instead of two half-empty classes.
    """
    key = f"{cleaned['title'].lower()}|{cleaned['instructor'].lower()}|{cleaned['starts_at']}"
    return "cls-" + hashlib.sha256(key.encode()).hexdigest()[:20]


def build_class(cleaned: dict, *, now: datetime) -> dict:
    return {
        "id": class_id(cleaned),
        **cleaned,
        # Internal contention anchor for day-3 transactions (see
        # main.py): every booking/waitlist change bumps it, so two
        # transactions racing for the last spot both write this
        # document and Firestore retries the loser. Never exposed
        # in API payloads (with_availability strips it).
        "booking_version": 0,
        "created_at": now.astimezone(timezone.utc).isoformat(),
    }


def bump_booking_version(class_doc: dict) -> dict:
    """Copy of the class doc with booking_version incremented.

    Classes created before day 3 have no field; they start at 0.
    """
    version = class_doc.get("booking_version")
    if isinstance(version, bool) or not isinstance(version, int):
        version = 0
    return {**class_doc, "booking_version": version + 1}


def validate_booking(payload: object) -> dict:
    if not isinstance(payload, dict):
        raise ValidationError("body must be a JSON object")
    return {"name": _text(payload, "name"), "email": normalise_email(payload.get("email"))}


def booking_id(class_id_value: str, email: str) -> str:
    """One booking document per person per class (duplicate guard)."""
    key = f"{class_id_value}|{email}"
    return "bk-" + hashlib.sha256(key.encode()).hexdigest()[:20]


def build_booking(class_doc: dict, cleaned: dict, *, now: datetime) -> dict:
    return {
        "id": booking_id(class_doc["id"], cleaned["email"]),
        "class_id": class_doc["id"],
        **cleaned,
        "status": "booked",
        "booked_at": now.astimezone(timezone.utc).isoformat(),
    }


def active_bookings(bookings: list[dict], class_id_value: str) -> list[dict]:
    """Booked (not cancelled) bookings for a class, in booking order."""
    active = [b for b in bookings
              if b.get("class_id") == class_id_value and b.get("status") == "booked"]
    return sorted(active, key=lambda b: (b.get("booked_at", ""), b.get("id", "")))


def spots_left(class_doc: dict, bookings: list[dict]) -> int:
    return max(0, class_doc["capacity"] - len(active_bookings(bookings, class_doc["id"])))


def with_availability(class_doc: dict, bookings: list[dict]) -> dict:
    booked = len(active_bookings(bookings, class_doc["id"]))
    payload = {k: v for k, v in class_doc.items() if k != "booking_version"}
    return {**payload, "booked_count": booked,
            "spots_left": max(0, class_doc["capacity"] - booked)}


def sorted_classes(classes: list[dict], *, on_date: str | None = None) -> list[dict]:
    """Sessions in start order, optionally only those on one UTC date."""
    result = sorted(classes, key=lambda c: (c.get("starts_at", ""), c.get("id", "")))
    if on_date:
        result = [c for c in result if c.get("starts_at", "")[:10] == on_date]
    return result


# --- Waitlist (day 2) -------------------------------------------------
# A waitlist entry is one person queueing for one full class.
# Position is derived from join order on every read, never stored,
# for the same reason spots_left is derived: leaving or being
# promoted needs no renumbering write, so positions cannot drift.

def waitlist_id(class_id_value: str, email: str) -> str:
    """One waitlist document per person per class (duplicate guard)."""
    key = f"waitlist|{class_id_value}|{email}"
    return "wl-" + hashlib.sha256(key.encode()).hexdigest()[:20]


def build_waitlist_entry(class_doc: dict, cleaned: dict, *, now: datetime) -> dict:
    return {
        "id": waitlist_id(class_doc["id"], cleaned["email"]),
        "class_id": class_doc["id"],
        **cleaned,
        "status": "waiting",
        "joined_at": now.astimezone(timezone.utc).isoformat(),
    }


def active_waitlist(entries: list[dict], class_id_value: str) -> list[dict]:
    """Waiting entries for a class, head of the queue first."""
    waiting = [e for e in entries
               if e.get("class_id") == class_id_value and e.get("status") == "waiting"]
    return sorted(waiting, key=lambda e: (e.get("joined_at", ""), e.get("id", "")))


def with_positions(entries: list[dict]) -> list[dict]:
    """Attach 1-based positions to an already-ordered queue."""
    return [{**entry, "position": index + 1} for index, entry in enumerate(entries)]


def waitlist_position(entries: list[dict], class_id_value: str, entry_id: str) -> int | None:
    for entry in with_positions(active_waitlist(entries, class_id_value)):
        if entry["id"] == entry_id:
            return entry["position"]
    return None
