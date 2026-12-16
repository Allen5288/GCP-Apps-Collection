"""Pure waitlist rules for the clinic waitlist API — no GCP imports.

A waitlist entry is one person waiting for one service on one
preferred date. Position is *derived* from join order among the
still-waiting entries for that service+date, never stored: when
someone ahead cancels, everyone behind moves up automatically and
there is no counter to keep in sync.
"""

from __future__ import annotations

import hashlib
import re
from datetime import date, datetime, timedelta, timezone

SERVICES = ("physio", "massage", "pilates", "hydrotherapy")
STATUSES = ("waiting", "offered", "cancelled", "booked", "declined", "expired")

_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


class ValidationError(ValueError):
    """Raised with a client-safe message when input is invalid."""


def normalise_email(value: object) -> str:
    if not isinstance(value, str) or not _EMAIL_RE.match(value.strip()):
        raise ValidationError("email must be a valid email address")
    return value.strip().lower()


def validate_join(payload: object, *, today: date) -> dict:
    """Validate a join request; return the cleaned fields."""
    if not isinstance(payload, dict):
        raise ValidationError("body must be a JSON object")
    name = payload.get("name")
    if not isinstance(name, str) or not name.strip():
        raise ValidationError("name is required")
    if len(name.strip()) > 80:
        raise ValidationError("name must be 80 characters or fewer")
    email = normalise_email(payload.get("email"))
    service = payload.get("service")
    if service not in SERVICES:
        raise ValidationError(f"service must be one of: {', '.join(SERVICES)}")
    raw_date = payload.get("preferred_date")
    if not isinstance(raw_date, str):
        raise ValidationError("preferred_date must be YYYY-MM-DD")
    try:
        preferred = date.fromisoformat(raw_date)
    except ValueError:
        raise ValidationError("preferred_date must be YYYY-MM-DD") from None
    if preferred < today:
        raise ValidationError("preferred_date cannot be in the past")
    return {
        "name": name.strip(),
        "email": email,
        "service": service,
        "preferred_date": preferred.isoformat(),
    }


def entry_id(cleaned: dict) -> str:
    """Deterministic id: one waiting entry per person/service/date.

    Joining twice with the same email, service and date maps to the
    same document, so a double-tap or a retried request cannot put
    the same person in the queue twice.
    """
    key = f"{cleaned['email']}|{cleaned['service']}|{cleaned['preferred_date']}"
    return "wl-" + hashlib.sha256(key.encode()).hexdigest()[:20]


def build_entry(cleaned: dict, *, now: datetime) -> dict:
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    return {
        "id": entry_id(cleaned),
        **cleaned,
        "status": "waiting",
        "joined_at": now.astimezone(timezone.utc).isoformat(),
    }


def queue_for(entries: list[dict], service: str, preferred_date: str) -> list[dict]:
    """Still-waiting entries for one service+date, in join order.

    Ties on joined_at break by id so the order is stable and the
    same on every read.
    """
    waiting = [
        e
        for e in entries
        if e.get("service") == service
        and e.get("preferred_date") == preferred_date
        and e.get("status") == "waiting"
    ]
    return sorted(waiting, key=lambda e: (e.get("joined_at", ""), e.get("id", "")))


def with_positions(queue: list[dict]) -> list[dict]:
    return [{**entry, "position": i + 1} for i, entry in enumerate(queue)]


def position_of(entries: list[dict], entry: dict) -> int | None:
    """1-based position, or None if the entry is not waiting."""
    for item in with_positions(
        queue_for(entries, entry["service"], entry["preferred_date"])
    ):
        if item["id"] == entry["id"]:
            return item["position"]
    return None


# --- Day 2: offer flow -------------------------------------------------
# When a slot frees up reception offers it to the head of the
# queue only — offering down the list while the head still waits
# is how a waitlist stops being fair. An offer carries an expiry;
# accepting inside it books the slot, declining or letting it
# lapse takes that entry out of the queue so the next person can
# be offered. Expiry is lazy: nothing sweeps in the background,
# the lapse is applied when the entry is next touched, which is
# honest for a scale-to-zero service with no always-on worker.

DEFAULT_OFFER_MINUTES = 120
MIN_OFFER_MINUTES = 5
MAX_OFFER_MINUTES = 24 * 60


def validate_offer(payload: object) -> int:
    """Return the offer window in minutes (default two hours)."""
    if payload is None:
        return DEFAULT_OFFER_MINUTES
    if not isinstance(payload, dict):
        raise ValidationError("body must be a JSON object")
    unknown = set(payload) - {"expires_in_minutes"}
    if unknown:
        raise ValidationError(f"unknown field: {sorted(unknown)[0]}")
    minutes = payload.get("expires_in_minutes", DEFAULT_OFFER_MINUTES)
    if not isinstance(minutes, int) or isinstance(minutes, bool) or not (
        MIN_OFFER_MINUTES <= minutes <= MAX_OFFER_MINUTES
    ):
        raise ValidationError(
            f"expires_in_minutes must be an integer between "
            f"{MIN_OFFER_MINUTES} and {MAX_OFFER_MINUTES}"
        )
    return minutes


def make_offer(entry: dict, *, now: datetime, minutes: int) -> dict:
    expires = now.astimezone(timezone.utc) + timedelta(minutes=minutes)
    return {
        **entry,
        "status": "offered",
        "offered_at": now.astimezone(timezone.utc).isoformat(),
        "offer_expires_at": expires.isoformat(),
    }


def offer_expired(entry: dict, *, now: datetime) -> bool:
    raw = entry.get("offer_expires_at")
    if entry.get("status") != "offered" or not raw:
        return False
    return datetime.fromisoformat(raw) <= now.astimezone(timezone.utc)


def next_waiting(entries: list[dict], entry: dict) -> dict | None:
    """Head of the same queue after this entry leaves it."""
    queue = queue_for(entries, entry["service"], entry["preferred_date"])
    return queue[0] if queue else None
