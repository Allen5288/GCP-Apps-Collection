"""Pure rules for the community food pantry stock desk.

No GCP imports, no I/O: validation, deterministic ids, and the
derived values (remaining quantity, expiry status, stock summary)
computed from the lot and allocation records on every read.

The one rule that shapes everything: a lot's remaining quantity is
never stored. It is the donated quantity minus the quantities on
active allocation lines, recomputed on every read, so the shelf
count can never disagree with what has been promised to hampers --
the same pattern as availability in the tool hire case and
spots-left in the class booking case. Cancelling an allocation
therefore returns its stock by itself; there is no counter to put
back, and no way to put it back twice.

Allocations are picked first-expiry-first-out (FEFO): the lot
closest to its expiry date is used first, so food leaves the shelf
in the order it would otherwise be wasted. A lot is usable through
its expiry date and expired the day after; expired lots are never
allocated, however much is left in them.
"""

from __future__ import annotations

import hashlib
import re
from datetime import date, datetime, timedelta

MAX_QUANTITY = 100_000
MAX_EXPIRY_DAYS_AHEAD = 5 * 366
EXPIRING_SOON_DAYS = 7


class ValidationError(ValueError):
    """Caller supplied something the desk cannot accept (HTTP 400)."""


def _slug(text: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", text.strip().lower()).strip("-")
    return slug or "item"


def _short_hash(*parts: str) -> str:
    return hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()[:10]


def _require_text(body: dict, field: str, max_len: int = 120) -> str:
    value = body.get(field)
    if not isinstance(value, str) or not value.strip():
        raise ValidationError(f"{field} is required")
    value = value.strip()
    if len(value) > max_len:
        raise ValidationError(f"{field} must be at most {max_len} characters")
    return value


def _optional_text(body: dict, field: str, max_len: int = 120) -> str:
    value = body.get(field, "")
    if value is None:
        value = ""
    if not isinstance(value, str) or len(value) > max_len:
        raise ValidationError(
            f"{field} must be a string of at most {max_len} characters")
    return value.strip()


def _quantity(body: dict, field: str = "quantity") -> int:
    value = body.get(field)
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValidationError(f"{field} must be an integer")
    if value < 1 or value > MAX_QUANTITY:
        raise ValidationError(f"{field} must be between 1 and {MAX_QUANTITY}")
    return value


def parse_expiry_date(value, today: date) -> date:
    """Parse a strict YYYY-MM-DD expiry date.

    A date in the past is accepted on purpose: the desk records
    stock that arrived already expired so the waste is visible in
    the summary, it just can never be allocated. A date more than
    five years out is treated as a typo and rejected.
    """
    if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value.strip()):
        raise ValidationError("expiry_date must be a YYYY-MM-DD date")
    try:
        parsed = date.fromisoformat(value.strip())
    except ValueError:
        raise ValidationError("expiry_date must be a real calendar date") from None
    if parsed > today + timedelta(days=MAX_EXPIRY_DAYS_AHEAD):
        raise ValidationError("expiry_date is implausibly far in the future")
    return parsed


def validate_lot(body, today: date) -> dict:
    if not isinstance(body, dict):
        raise ValidationError("body must be a JSON object")
    return {
        # The delivery-note reference is the idempotency key: the
        # same delivery entered twice is one lot, while two real
        # deliveries of identical goods carry different references
        # and stay two lots.
        "reference": _require_text(body, "reference", max_len=60),
        "item": _require_text(body, "item"),
        "category": _require_text(body, "category", max_len=60),
        "quantity": _quantity(body),
        "unit": _require_text(body, "unit", max_len=30),
        "expiry_date": parse_expiry_date(body.get("expiry_date"), today).isoformat(),
        "donor": _optional_text(body, "donor"),
    }


def build_lot(fields: dict, now: datetime) -> dict:
    return {
        "id": f"{_slug(fields['item'])}-{_short_hash(fields['reference'].lower())}",
        **fields,
        "created_at": now.isoformat(),
    }


def lot_matches(existing: dict, fields: dict) -> bool:
    """True when a retried lot entry carries the same details."""
    return all(existing.get(key) == value for key, value in fields.items())


def validate_allocation(body) -> dict:
    if not isinstance(body, dict):
        raise ValidationError("body must be a JSON object")
    return {
        # The hamper ticket reference, same idempotency idea as the
        # lot reference: retrying a ticket returns its allocation
        # instead of promising the food twice.
        "reference": _require_text(body, "reference", max_len=60),
        "item": _require_text(body, "item"),
        "unit": _require_text(body, "unit", max_len=30),
        "quantity": _quantity(body),
        "recipient_name": _require_text(body, "recipient_name"),
        "note": _optional_text(body, "note"),
    }


def build_allocation(fields: dict, lines: list[dict], now: datetime) -> dict:
    return {
        "id": f"hamper-{_short_hash(fields['reference'].lower())}",
        **fields,
        "lines": lines,
        "cancelled_at": None,
        "created_at": now.isoformat(),
    }


def allocated_by_lot(allocations: list[dict]) -> dict[str, int]:
    """Active allocated quantity per lot id, derived from lines."""
    totals: dict[str, int] = {}
    for allocation in allocations:
        if allocation.get("cancelled_at"):
            continue
        for line in allocation.get("lines", []):
            totals[line["lot_id"]] = totals.get(line["lot_id"], 0) + line["quantity"]
    return totals


def lot_view(lot: dict, allocations: list[dict], today: date) -> dict:
    """A lot with derived remaining quantity and expiry status."""
    allocated = allocated_by_lot(allocations).get(lot["id"], 0)
    remaining = lot["quantity"] - allocated
    expiry = date.fromisoformat(lot["expiry_date"])
    days_to_expiry = (expiry - today).days
    expired = days_to_expiry < 0
    if remaining <= 0:
        status = "depleted"
    elif expired:
        status = "expired"
    elif days_to_expiry <= EXPIRING_SOON_DAYS:
        status = "expiring_soon"
    else:
        status = "available"
    return {
        **lot,
        "allocated_quantity": allocated,
        "remaining_quantity": remaining,
        "days_to_expiry": days_to_expiry,
        "expired": expired,
        "status": status,
    }


def sorted_lots(lots: list[dict]) -> list[dict]:
    """FEFO order: earliest expiry first, then arrival, then id."""
    return sorted(lots, key=lambda lot: (lot["expiry_date"], lot["created_at"], lot["id"]))


def plan_allocation(fields: dict, lots: list[dict],
                    allocations: list[dict], today: date) -> tuple[list[dict], int]:
    """Pick FEFO lines for a request, or report what is usable.

    Returns (lines, usable_quantity). Lines are empty when usable
    stock cannot cover the whole request: allocation is
    all-or-nothing, because a hamper promised 20 tins and packed
    with 13 is a problem discovered at the door. Matching is on
    item and unit, case-insensitive -- 10 kg of rice and 10 bags
    of rice are different stock and are never mixed. Expired and
    depleted lots contribute nothing.
    """
    item = fields["item"].lower()
    unit = fields["unit"].lower()
    allocated = allocated_by_lot(allocations)
    candidates = []
    usable = 0
    for lot in sorted_lots(lots):
        if lot["item"].lower() != item or lot["unit"].lower() != unit:
            continue
        if date.fromisoformat(lot["expiry_date"]) < today:
            continue
        remaining = lot["quantity"] - allocated.get(lot["id"], 0)
        if remaining <= 0:
            continue
        candidates.append((lot, remaining))
        usable += remaining
    if usable < fields["quantity"]:
        return [], usable
    lines = []
    still_needed = fields["quantity"]
    for lot, remaining in candidates:
        if still_needed == 0:
            break
        take = min(remaining, still_needed)
        lines.append({
            "lot_id": lot["id"],
            "quantity": take,
            # Snapshot for the packing list: which expiry the food
            # in this hamper carries, even after the lot is gone.
            "expiry_date": lot["expiry_date"],
        })
        still_needed -= take
    return lines, usable


def allocation_view(allocation: dict) -> dict:
    return {
        **allocation,
        "status": "cancelled" if allocation.get("cancelled_at") else "active",
    }


def sorted_allocations(allocations: list[dict]) -> list[dict]:
    return sorted(allocations, key=lambda a: (a["created_at"], a["id"]))


def stock_summary(lots: list[dict], allocations: list[dict], today: date) -> list[dict]:
    """Per item+unit totals: usable, expiring soon, and expired.

    This is the desk's morning view -- what can go into hampers
    today, what needs using this week, and what is waste. Expired
    remaining quantity is reported separately and never counted as
    usable, so the headline number is one volunteers can trust.
    """
    groups: dict[tuple[str, str], dict] = {}
    for lot in lots:
        view = lot_view(lot, allocations, today)
        key = (lot["item"].lower(), lot["unit"].lower())
        group = groups.setdefault(key, {
            "item": lot["item"],
            "unit": lot["unit"],
            "category": lot["category"],
            "lot_count": 0,
            "usable_quantity": 0,
            "expiring_soon_quantity": 0,
            "expired_quantity": 0,
            "allocated_quantity": 0,
        })
        group["lot_count"] += 1
        group["allocated_quantity"] += view["allocated_quantity"]
        if view["remaining_quantity"] <= 0:
            continue
        if view["expired"]:
            group["expired_quantity"] += view["remaining_quantity"]
        else:
            group["usable_quantity"] += view["remaining_quantity"]
            if view["days_to_expiry"] <= EXPIRING_SOON_DAYS:
                group["expiring_soon_quantity"] += view["remaining_quantity"]
    return sorted(groups.values(), key=lambda g: (g["item"].lower(), g["unit"].lower()))
