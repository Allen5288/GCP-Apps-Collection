"""Pure rules for the community food pantry stock desk.

No GCP imports, no I/O: validation, deterministic ids, and the
derived values (remaining quantity, expiry status, stock summary)
computed from the lot and allocation records on every read.

The one rule that shapes everything: a lot's remaining quantity is
never stored. It is the donated quantity minus the quantities on
allocation lines that were not cancelled, recomputed on every
read, so the shelf count can never disagree with what has been
promised to hampers -- the same pattern as availability in the
tool hire case and spots-left in the class booking case.
Cancelling an allocation therefore returns its stock by itself;
there is no counter to put back, and no way to put it back twice.
Collecting an allocation does the opposite: the food has left the
shelf, so a collected allocation keeps counting against the lots
forever and can no longer be cancelled.

Allocations are picked first-expiry-first-out (FEFO): the lot
closest to its expiry date is used first, so food leaves the shelf
in the order it would otherwise be wasted. A lot is usable through
its expiry date and expired the day after; expired lots are never
allocated, however much is left in them. Expiry is judged on the
pantry's local date (day 2), not the UTC date: Sydney is ahead
of UTC, so the local date rolls over hours before the UTC date,
and a lot should flip to expired at local midnight, when the
volunteers' calendar flips -- not late the next local morning,
when UTC catches up.

A hamper is a basket of items (day 2), planned all-or-nothing
across the whole basket: if any item cannot be covered in full,
nothing is promised and every shortage is named, because a hamper
packed without its rice is a problem discovered at the door, the
same reasoning as the single-item rule on day 1.

Day 3 makes allocation transactional (see main.py): every lot
carries an internal ``stock_version``, bumped inside the same
transaction whenever an allocation touching that lot is created,
cancelled or collected, or the lot is written off. The version is
never shown and never used to compute quantity -- remaining stays
derived -- it exists only so two desks racing for the same lot
both write that lot document, which is what makes Firestore abort
and retry one of them instead of letting both promise the food.
"""

from __future__ import annotations

import hashlib
import re
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

MAX_QUANTITY = 100_000
MAX_EXPIRY_DAYS_AHEAD = 5 * 366
EXPIRING_SOON_DAYS = 7
MAX_BASKET_ITEMS = 20
DEFAULT_TIMEZONE = "Australia/Sydney"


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


def parse_timezone(name) -> ZoneInfo:
    """Resolve an IANA timezone name, or reject it as a typo."""
    if not isinstance(name, str) or not name.strip():
        raise ValidationError("timezone must be an IANA timezone name")
    try:
        return ZoneInfo(name.strip())
    except (ZoneInfoNotFoundError, ValueError):
        raise ValidationError(f"unknown timezone: {name.strip()}") from None


def local_today(now: datetime, timezone_name: str = DEFAULT_TIMEZONE) -> date:
    """The pantry-local calendar date at instant ``now``.

    A naive ``now`` is read as UTC, matching how the HTTP layer
    stamps requests. This is the date expiry is judged against:
    a lot expiring 2026-12-31 is expired in Sydney from local
    midnight into 1 January, even though the UTC date is still
    31 December for hours after that.
    """
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    return now.astimezone(parse_timezone(timezone_name)).date()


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
        # Internal contention anchor for day-3 transactions (see
        # bump_stock_version); stripped from every lot view.
        "stock_version": 0,
        "written_off_at": None,
        "write_off_reason": "",
        "created_at": now.isoformat(),
    }


def bump_stock_version(lot: dict) -> dict:
    """Copy of the lot doc with stock_version incremented.

    Lots stored before day 3 have no stock_version; they read as
    version 0, so the first transactional change writes 1 and no
    migration is needed.
    """
    version = lot.get("stock_version")
    if isinstance(version, bool) or not isinstance(version, int):
        version = 0
    return {**lot, "stock_version": version + 1}


def lot_matches(existing: dict, fields: dict) -> bool:
    """True when a retried lot entry carries the same details."""
    return all(existing.get(key) == value for key, value in fields.items())


def _validate_basket_item(entry) -> dict:
    if not isinstance(entry, dict):
        raise ValidationError("each basket item must be a JSON object")
    return {
        "item": _require_text(entry, "item"),
        "unit": _require_text(entry, "unit", max_len=30),
        "quantity": _quantity(entry),
    }


def _merge_basket(items: list[dict]) -> list[dict]:
    """Merge duplicate item+unit entries, keeping first-seen casing.

    A basket listing baked beans twice is one line of beans, not
    two chances to plan against the same shelf stock. Matching is
    case-insensitive, the same rule allocation matching uses.
    """
    merged: dict[tuple[str, str], dict] = {}
    order: list[tuple[str, str]] = []
    for entry in items:
        key = (entry["item"].lower(), entry["unit"].lower())
        if key not in merged:
            merged[key] = dict(entry)
            order.append(key)
        else:
            merged[key]["quantity"] += entry["quantity"]
            if merged[key]["quantity"] > MAX_QUANTITY:
                raise ValidationError(
                    f"quantity must be between 1 and {MAX_QUANTITY}")
    return [merged[key] for key in order]


def validate_allocation(body) -> dict:
    """Validate a hamper request: a basket, or the day-1 single item.

    ``items: [{item, unit, quantity}, ...]`` is the basket form.
    The day-1 ``{item, unit, quantity}`` form still works and is
    normalised to a one-item basket, so stored allocations have
    one shape from day 2 on. Sending both forms at once is
    rejected rather than guessed at.
    """
    if not isinstance(body, dict):
        raise ValidationError("body must be a JSON object")
    if body.get("items") is not None:
        if any(field in body for field in ("item", "unit", "quantity")):
            raise ValidationError(
                "use either items or item/unit/quantity, not both")
        raw_items = body["items"]
        if not isinstance(raw_items, list) or not raw_items:
            raise ValidationError("items must be a non-empty list")
        if len(raw_items) > MAX_BASKET_ITEMS:
            raise ValidationError(
                f"items must contain at most {MAX_BASKET_ITEMS} entries")
        items = _merge_basket([_validate_basket_item(e) for e in raw_items])
    else:
        items = [_validate_basket_item(body)]
    return {
        # The hamper ticket reference, same idempotency idea as the
        # lot reference: retrying a ticket returns its allocation
        # instead of promising the food twice.
        "reference": _require_text(body, "reference", max_len=60),
        "items": items,
        "recipient_name": _require_text(body, "recipient_name"),
        "note": _optional_text(body, "note"),
    }


def allocation_items(record: dict) -> list[dict]:
    """The basket on a request or stored allocation, either shape.

    Allocations stored on day 1 carry top-level item/unit/quantity
    and no ``items`` list; they read back as a one-item basket so
    idempotency checks and views never need two code paths.
    """
    items = record.get("items")
    if isinstance(items, list) and items:
        return [{"item": e["item"], "unit": e["unit"],
                 "quantity": e["quantity"]} for e in items]
    if record.get("item") is not None:
        return [{"item": record["item"], "unit": record["unit"],
                 "quantity": record["quantity"]}]
    return []


def allocation_matches(existing: dict, fields: dict) -> bool:
    """True when a retried ticket carries the same basket."""
    if existing.get("recipient_name") != fields["recipient_name"]:
        return False
    existing_items = allocation_items(existing)
    wanted = fields["items"]
    if len(existing_items) != len(wanted):
        return False
    return all(
        a["item"].lower() == b["item"].lower()
        and a["unit"].lower() == b["unit"].lower()
        and a["quantity"] == b["quantity"]
        for a, b in zip(existing_items, wanted))


def build_allocation(fields: dict, lines: list[dict], now: datetime) -> dict:
    return {
        "id": f"hamper-{_short_hash(fields['reference'].lower())}",
        **fields,
        "lines": lines,
        "cancelled_at": None,
        "collected_at": None,
        "created_at": now.isoformat(),
    }


def validate_write_off(body) -> dict:
    """Optional reason for writing a lot off; body may be empty."""
    if body is None:
        body = {}
    if not isinstance(body, dict):
        raise ValidationError("body must be a JSON object")
    return {"reason": _optional_text(body, "reason", max_len=200)}


def allocated_by_lot(allocations: list[dict]) -> dict[str, int]:
    """Allocated quantity per lot id, derived from lines.

    Cancelled allocations free their stock; collected ones keep
    counting, because the food has physically left the shelf and
    must never be promised again.
    """
    totals: dict[str, int] = {}
    for allocation in allocations:
        if allocation.get("cancelled_at"):
            continue
        for line in allocation.get("lines", []):
            totals[line["lot_id"]] = totals.get(line["lot_id"], 0) + line["quantity"]
    return totals


def lot_view(lot: dict, allocations: list[dict], today: date) -> dict:
    """A lot with derived remaining quantity and expiry status.

    ``remaining_quantity`` stays the donated quantity minus active
    and collected lines, even after a write-off, so the record
    still shows how much was thrown away; the written-off part is
    named separately in ``written_off_quantity`` and the status
    becomes ``written_off`` so the lot leaves the expired view
    deliberately instead of sitting there as apparent waste.
    """
    allocated = allocated_by_lot(allocations).get(lot["id"], 0)
    remaining = lot["quantity"] - allocated
    expiry = date.fromisoformat(lot["expiry_date"])
    days_to_expiry = (expiry - today).days
    expired = days_to_expiry < 0
    written_off = bool(lot.get("written_off_at")) and remaining > 0
    if written_off:
        status = "written_off"
    elif remaining <= 0:
        status = "depleted"
    elif expired:
        status = "expired"
    elif days_to_expiry <= EXPIRING_SOON_DAYS:
        status = "expiring_soon"
    else:
        status = "available"
    return {
        # stock_version is an internal transaction anchor, not
        # something a volunteer should ever see or rely on.
        **{k: v for k, v in lot.items() if k != "stock_version"},
        "allocated_quantity": allocated,
        "remaining_quantity": remaining,
        "written_off_quantity": remaining if written_off else 0,
        "days_to_expiry": days_to_expiry,
        "expired": expired,
        "status": status,
    }


def sorted_lots(lots: list[dict]) -> list[dict]:
    """FEFO order: earliest expiry first, then arrival, then id."""
    return sorted(lots, key=lambda lot: (lot["expiry_date"], lot["created_at"], lot["id"]))


def _plan_item(entry: dict, lots: list[dict],
               allocated: dict[str, int], today: date) -> tuple[list[dict], int]:
    """FEFO lines for one basket item, or what is usable.

    Matching is on item and unit, case-insensitive -- 10 kg of
    rice and 10 bags of rice are different stock and are never
    mixed. Expired, written-off and depleted lots contribute
    nothing. ``allocated`` is passed in (rather than recomputed)
    so basket planning can add the lines it has already planned
    for earlier items before planning the next one.
    """
    item = entry["item"].lower()
    unit = entry["unit"].lower()
    candidates = []
    usable = 0
    for lot in sorted_lots(lots):
        if lot["item"].lower() != item or lot["unit"].lower() != unit:
            continue
        if lot.get("written_off_at"):
            continue
        if date.fromisoformat(lot["expiry_date"]) < today:
            continue
        remaining = lot["quantity"] - allocated.get(lot["id"], 0)
        if remaining <= 0:
            continue
        candidates.append((lot, remaining))
        usable += remaining
    if usable < entry["quantity"]:
        return [], usable
    lines = []
    still_needed = entry["quantity"]
    for lot, remaining in candidates:
        if still_needed == 0:
            break
        take = min(remaining, still_needed)
        lines.append({
            "item": entry["item"],
            "unit": entry["unit"],
            "lot_id": lot["id"],
            "quantity": take,
            # Snapshot for the packing list: which expiry the food
            # in this hamper carries, even after the lot is gone.
            "expiry_date": lot["expiry_date"],
        })
        still_needed -= take
    return lines, usable


def plan_basket(fields: dict, lots: list[dict],
                allocations: list[dict], today: date) -> tuple[list[dict], list[dict]]:
    """Plan a whole hamper basket, all-or-nothing across items.

    Returns (lines, shortages). Every item is checked, even after
    one falls short, so the 409 can name all the shortages at
    once instead of making the volunteer fix them one trip at a
    time. When any item is short, lines are empty: nothing is
    promised. Lines planned for earlier items are counted as
    allocated while planning later ones, so two basket items can
    never be promised the same stock.
    """
    allocated = allocated_by_lot(allocations)
    lines: list[dict] = []
    shortages: list[dict] = []
    for entry in fields["items"]:
        entry_lines, usable = _plan_item(entry, lots, allocated, today)
        if not entry_lines:
            shortages.append({
                "item": entry["item"],
                "unit": entry["unit"],
                "requested_quantity": entry["quantity"],
                "usable_quantity": usable,
            })
            continue
        lines.extend(entry_lines)
        for line in entry_lines:
            allocated[line["lot_id"]] = (
                allocated.get(line["lot_id"], 0) + line["quantity"])
    if shortages:
        return [], shortages
    return lines, []


def plan_allocation(fields: dict, lots: list[dict],
                    allocations: list[dict], today: date) -> tuple[list[dict], int]:
    """Day-1 single-item planning, kept for existing callers.

    Returns (lines, usable_quantity) for the first (usually only)
    basket item; lines are empty when usable stock cannot cover
    the request. New code should use ``plan_basket``.
    """
    entry = allocation_items(fields)[0]
    return _plan_item(entry, lots, allocated_by_lot(allocations), today)


def allocation_view(allocation: dict) -> dict:
    if allocation.get("cancelled_at"):
        status = "cancelled"
    elif allocation.get("collected_at"):
        status = "collected"
    else:
        status = "active"
    return {
        **allocation,
        "items": allocation_items(allocation),
        "status": status,
    }


def sorted_allocations(allocations: list[dict]) -> list[dict]:
    return sorted(allocations, key=lambda a: (a["created_at"], a["id"]))


def stock_summary(lots: list[dict], allocations: list[dict], today: date) -> list[dict]:
    """Per item+unit totals: usable, expiring soon, expired, written off.

    This is the desk's morning view -- what can go into hampers
    today, what needs using this week, and what is waste. Expired
    remaining quantity is reported separately and never counted as
    usable, so the headline number is one volunteers can trust.
    Written-off quantity is its own column: once waste has been
    deliberately removed, it stops inflating the expired figure,
    but the total thrown away stays visible for donor reporting.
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
            "written_off_quantity": 0,
            "allocated_quantity": 0,
        })
        group["lot_count"] += 1
        group["allocated_quantity"] += view["allocated_quantity"]
        if view["remaining_quantity"] <= 0:
            continue
        if view["written_off_quantity"]:
            group["written_off_quantity"] += view["written_off_quantity"]
        elif view["expired"]:
            group["expired_quantity"] += view["remaining_quantity"]
        else:
            group["usable_quantity"] += view["remaining_quantity"]
            if view["days_to_expiry"] <= EXPIRING_SOON_DAYS:
                group["expiring_soon_quantity"] += view["remaining_quantity"]
    return sorted(groups.values(), key=lambda g: (g["item"].lower(), g["unit"].lower()))
