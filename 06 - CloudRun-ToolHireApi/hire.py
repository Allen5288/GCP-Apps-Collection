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
        "created_at": now.isoformat(),
    }


def validate_hire(body, now: datetime) -> dict:
    if not isinstance(body, dict):
        raise ValidationError("body must be a JSON object")
    due_at = parse_instant(body.get("due_at"), "due_at")
    if due_at <= now:
        raise ValidationError("due_at must be in the future")
    if due_at > now + timedelta(days=MAX_HIRE_DAYS):
        raise ValidationError(f"due_at must be within {MAX_HIRE_DAYS} days")
    contact = body.get("member_contact", "")
    if contact is None:
        contact = ""
    if not isinstance(contact, str) or len(contact) > 120:
        raise ValidationError("member_contact must be a string of at most 120 characters")
    return {
        "tool_id": _require_text(body, "tool_id"),
        "member_name": _require_text(body, "member_name"),
        "member_contact": contact.strip(),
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


def with_status(tool: dict, hires: list[dict], now: datetime) -> dict:
    hire = active_hire_for(tool["id"], hires)
    result = dict(tool)
    if hire is None:
        result.update(status="available", current_hire_id=None, due_at=None, overdue=False)
    else:
        result.update(
            status="on_hire",
            current_hire_id=hire["id"],
            due_at=hire["due_at"],
            overdue=is_overdue(hire, now),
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
