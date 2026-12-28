"""Pure rules for the community tool library hire desk.

No GCP imports, no I/O: validation, deterministic ids, and the
derived values (availability, overdue, late fee) computed from
the hire records on every read. Nothing derived is ever stored,
so a tool can never be marked "available" while a hire record
says otherwise — the hire records are the single source of truth,
the same pattern as spots-left in the class booking case.
"""

from __future__ import annotations

import hashlib
import math
import re
from datetime import datetime, timedelta, timezone

MAX_HIRE_DAYS = 28
MAX_RESERVATION_LEAD_DAYS = 90
MAX_RATE_CENTS = 100_000  # $1,000/day sanity cap, not a price list
MAX_DEPOSIT_CENTS = 1_000_000


class ValidationError(ValueError):
    """Caller supplied something the desk cannot accept (HTTP 400)."""


def _slug(text: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", text.strip().lower()).strip("-")
    return slug or "tool"


def _short_hash(*parts: str) -> str:
    return hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()[:10]


def parse_instant(value, field: str) -> datetime:
    """Parse an ISO 8601 instant; a timezone offset is required."""
    if not isinstance(value, str) or not value.strip():
        raise ValidationError(f"{field} must be an ISO 8601 timestamp string")
    text = value.strip().replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        raise ValidationError(f"{field} must be an ISO 8601 timestamp") from None
    if parsed.tzinfo is None:
        raise ValidationError(f"{field} must include a timezone offset")
    return parsed.astimezone(timezone.utc)


def _require_text(body: dict, field: str, max_len: int = 120) -> str:
    value = body.get(field)
    if not isinstance(value, str) or not value.strip():
        raise ValidationError(f"{field} is required")
    value = value.strip()
    if len(value) > max_len:
        raise ValidationError(f"{field} must be at most {max_len} characters")
    return value


def _optional_cents(body: dict, field: str, cap: int) -> int:
    value = body.get(field, 0)
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValidationError(f"{field} must be an integer number of cents")
    if value < 0 or value > cap:
        raise ValidationError(f"{field} must be between 0 and {cap}")
    return value


def validate_tool(body) -> dict:
    if not isinstance(body, dict):
        raise ValidationError("body must be a JSON object")
    return {
        "name": _require_text(body, "name"),
        "category": _require_text(body, "category", max_len=60),
        "daily_rate_cents": _optional_cents(body, "daily_rate_cents", MAX_RATE_CENTS),
        "deposit_cents": _optional_cents(body, "deposit_cents", MAX_DEPOSIT_CENTS),
    }


def build_tool(fields: dict, now: datetime) -> dict:
    """Deterministic id: re-adding the same tool returns it, no dup."""
    key = f"{fields['name'].lower()}|{fields['category'].lower()}"
    return {
        "id": f"{_slug(fields['name'])}-{_short_hash(key)}",
        **fields,
        # Day 3 contention anchor, bumped inside the transaction
        # on every hire/reservation change for this tool, so two
        # desks racing both write this document and Firestore
        # retries the loser. Never exposed in API payloads
        # (with_status strips it); availability stays derived.
        "hire_version": 0,
        "created_at": now.isoformat(),
    }


def bump_hire_version(tool: dict) -> dict:
    """Copy of the tool doc with hire_version incremented.

    Tools created before day 3 have no field; they start at 0.
    """
    version = tool.get("hire_version")
    if isinstance(version, bool) or not isinstance(version, int):
        version = 0
    return {**tool, "hire_version": version + 1}


def _member_contact(body: dict) -> str:
    contact = body.get("member_contact", "")
    if contact is None:
        contact = ""
    if not isinstance(contact, str) or len(contact) > 120:
        raise ValidationError("member_contact must be a string of at most 120 characters")
    return contact.strip()


def validate_hire(body, now: datetime) -> dict:
    if not isinstance(body, dict):
        raise ValidationError("body must be a JSON object")
    due_at = parse_instant(body.get("due_at"), "due_at")
    if due_at <= now:
        raise ValidationError("due_at must be in the future")
    if due_at > now + timedelta(days=MAX_HIRE_DAYS):
        raise ValidationError(f"due_at must be within {MAX_HIRE_DAYS} days")
    return {
        "tool_id": _require_text(body, "tool_id"),
        "member_name": _require_text(body, "member_name"),
        "member_contact": _member_contact(body),
        "due_at": due_at,
    }


def build_hire(fields: dict, now: datetime) -> dict:
    """Deterministic id from tool + member + due instant.

    A retried checkout (lost response, double tap at the desk)
    lands on the same document instead of hiring the tool twice.
    """
    due_iso = fields["due_at"].isoformat()
    key = f"{fields['tool_id']}|{fields['member_name'].lower()}|{due_iso}"
    return {
        "id": f"hire-{_short_hash(key)}",
        "tool_id": fields["tool_id"],
        "member_name": fields["member_name"],
        "member_contact": fields["member_contact"],
        "checked_out_at": now.isoformat(),
        "due_at": due_iso,
        "returned_at": None,
    }


def active_hire_for(tool_id: str, hires: list[dict]) -> dict | None:
    for hire in hires:
        if hire["tool_id"] == tool_id and hire.get("returned_at") is None:
            return hire
    return None


def is_overdue(hire: dict, now: datetime) -> bool:
    return hire.get("returned_at") is None and parse_instant(hire["due_at"], "due_at") < now


def late_days(hire: dict, when: datetime) -> int:
    """Whole started days past due at `when` (0 when on time)."""
    due = parse_instant(hire["due_at"], "due_at")
    if when <= due:
        return 0
    return math.ceil((when - due).total_seconds() / 86400)


def with_status(tool: dict, hires: list[dict], now: datetime,
                reservations: list[dict] | None = None) -> dict:
    hire = active_hire_for(tool["id"], hires)
    result = {k: v for k, v in tool.items() if k != "hire_version"}
    if hire is None:
        result.update(status="available", current_hire_id=None, due_at=None, overdue=False)
    else:
        result.update(
            status="on_hire",
            current_hire_id=hire["id"],
            due_at=hire["due_at"],
            overdue=is_overdue(hire, now),
        )
    upcoming = next_reservation(tool["id"], reservations or [], now)
    result.update(
        next_reservation_id=upcoming["id"] if upcoming else None,
        next_reservation_at=upcoming["starts_at"] if upcoming else None,
    )
    return result


def hire_view(hire: dict, tool: dict | None, now: datetime) -> dict:
    result = dict(hire)
    returned = hire.get("returned_at")
    when = parse_instant(returned, "returned_at") if returned else now
    days = late_days(hire, when)
    rate = tool["daily_rate_cents"] if tool else 0
    result.update(
        status="returned" if returned else ("overdue" if days else "active"),
        late_days=days,
        late_fee_cents=days * rate,
    )
    return result


def sorted_tools(tools: list[dict]) -> list[dict]:
    return sorted(tools, key=lambda t: (t["category"].lower(), t["name"].lower()))


def sorted_hires(hires: list[dict]) -> list[dict]:
    return sorted(hires, key=lambda h: h["due_at"])


def validate_reservation(body, now: datetime) -> dict:
    """A booking ahead: [starts_at, ends_at), half-open like a hire.

    Half-open is the whole overlap rule: one member returning /
    finishing at 09:00 and the next starting at 09:00 do not clash,
    so back-to-back bookings are allowed without a fudge gap.
    """
    if not isinstance(body, dict):
        raise ValidationError("body must be a JSON object")
    starts_at = parse_instant(body.get("starts_at"), "starts_at")
    ends_at = parse_instant(body.get("ends_at"), "ends_at")
    if ends_at <= starts_at:
        raise ValidationError("ends_at must be after starts_at")
    if starts_at < now:
        raise ValidationError("starts_at must not be in the past")
    if ends_at <= now:
        raise ValidationError("ends_at must be in the future")
    if starts_at > now + timedelta(days=MAX_RESERVATION_LEAD_DAYS):
        raise ValidationError(
            f"starts_at must be within {MAX_RESERVATION_LEAD_DAYS} days")
    if ends_at - starts_at > timedelta(days=MAX_HIRE_DAYS):
        raise ValidationError(f"a reservation can be at most {MAX_HIRE_DAYS} days")
    return {
        "tool_id": _require_text(body, "tool_id"),
        "member_name": _require_text(body, "member_name"),
        "member_contact": _member_contact(body),
        "starts_at": starts_at,
        "ends_at": ends_at,
    }


def build_reservation(fields: dict, now: datetime) -> dict:
    """Deterministic id from tool + member + window, like hires."""
    start_iso, end_iso = fields["starts_at"].isoformat(), fields["ends_at"].isoformat()
    key = f"{fields['tool_id']}|{fields['member_name'].lower()}|{start_iso}|{end_iso}"
    return {
        "id": f"reservation-{_short_hash(key)}",
        "tool_id": fields["tool_id"],
        "member_name": fields["member_name"],
        "member_contact": fields["member_contact"],
        "starts_at": start_iso,
        "ends_at": end_iso,
        "created_at": now.isoformat(),
        "cancelled_at": None,
        "fulfilled_at": None,
        "fulfilled_hire_id": None,
    }


def windows_overlap(a_start, a_end, b_start, b_end) -> bool:
    """Half-open [start, end) overlap; a_end=None means open-ended."""
    if b_end is not None and a_start >= b_end:
        return False
    if a_end is not None and b_start >= a_end:
        return False
    return True


def reservation_conflicts(tool_id, starts_at, ends_at, hires, reservations,
                         now, ignore_reservation_id=None):
    """Every record blocking [starts_at, ends_at) for a tool (maybe empty).

    Consistency with day-1 derived availability: an unreturned hire
    occupies [checked_out_at, due_at) -- so a reservation starting
    at/after the due instant is fine while the tool is still out --
    but a hire already overdue at ``now`` occupies open-endedly,
    because nobody knows when it is coming back, so it blocks every
    later window until it is returned. (A reservation made before
    the due instant, for after it, stands even if that hire later
    runs late -- the desk chases the late return, it does not
    silently cancel the booking.) Returned hires and cancelled/fulfilled
    reservations block nothing.
    """
    found = []
    for hire in hires:
        if hire["tool_id"] != tool_id or hire.get("returned_at"):
            continue
        hire_start = parse_instant(hire["checked_out_at"], "checked_out_at")
        due = parse_instant(hire["due_at"], "due_at")
        # Open-ended only when already overdue now; otherwise the
        # hire blocks up to its due instant and no further.
        hire_end = None if due < now else due
        if windows_overlap(starts_at, ends_at, hire_start, hire_end):
            found.append({"kind": "hire", "id": hire["id"]})
    for res in reservations:
        if res["tool_id"] != tool_id or res.get("cancelled_at"):
            continue
        if res.get("fulfilled_at") or res["id"] == ignore_reservation_id:
            continue
        if windows_overlap(
                starts_at, ends_at,
                parse_instant(res["starts_at"], "starts_at"),
                parse_instant(res["ends_at"], "ends_at")):
            found.append({"kind": "reservation", "id": res["id"],
                          "member_name": res["member_name"]})
    return found


def reservation_conflict(*args, **kwargs):
    """First blocking record, or None (see reservation_conflicts)."""
    found = reservation_conflicts(*args, **kwargs)
    return found[0] if found else None


def reservation_view(reservation: dict, now: datetime) -> dict:
    """Status derived on read; only cancel/fulfil events are stored."""
    result = dict(reservation)
    if reservation.get("cancelled_at"):
        status = "cancelled"
    elif reservation.get("fulfilled_at"):
        status = "fulfilled"
    elif parse_instant(reservation["ends_at"], "ends_at") <= now:
        status = "expired"
    elif parse_instant(reservation["starts_at"], "starts_at") <= now:
        status = "current"
    else:
        status = "upcoming"
    result["status"] = status
    return result


def next_reservation(tool_id, reservations, now):
    """Earliest live reservation that has not ended yet, or None."""
    live = [r for r in reservations
            if r["tool_id"] == tool_id and not r.get("cancelled_at")
            and not r.get("fulfilled_at")
            and parse_instant(r["ends_at"], "ends_at") > now]
    return min(live, key=lambda r: r["starts_at"]) if live else None


def sorted_reservations(reservations: list[dict]) -> list[dict]:
    return sorted(reservations, key=lambda r: (r["starts_at"], r["ends_at"]))
