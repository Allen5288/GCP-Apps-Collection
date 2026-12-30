"""Pure-rule tests: validation, FEFO planning, derived quantities."""

import os
import sys
from datetime import date, datetime, timezone

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from pantry import (  # noqa: E402
    ValidationError,
    build_allocation,
    build_lot,
    lot_view,
    parse_expiry_date,
    plan_allocation,
    stock_summary,
    validate_allocation,
    validate_lot,
)

TODAY = date(2026, 12, 31)
NOW = datetime(2026, 12, 31, 9, 0, tzinfo=timezone.utc)


def make_lot(reference, expiry, quantity=10, item="Baked beans", unit="tins"):
    fields = validate_lot({
        "reference": reference, "item": item, "category": "Tinned food",
        "quantity": quantity, "unit": unit, "expiry_date": expiry,
    }, TODAY)
    return build_lot(fields, NOW)


def request(quantity, item="Baked beans", unit="tins"):
    return validate_allocation({
        "reference": "HAMPER-1", "item": item, "unit": unit,
        "quantity": quantity, "recipient_name": "Sam",
    })


def test_expiry_date_must_be_strict_and_real():
    assert parse_expiry_date("2027-01-15", TODAY) == date(2027, 1, 15)
    # Already expired is recorded, not rejected (waste stays visible).
    assert parse_expiry_date("2026-12-01", TODAY) == date(2026, 12, 1)
    for bad in ("15/01/2027", "2027-1-5", "2027-02-30", "", None, 20270115):
        with pytest.raises(ValidationError):
            parse_expiry_date(bad, TODAY)
    with pytest.raises(ValidationError):
        parse_expiry_date("2040-01-01", TODAY)  # implausible typo


def test_lot_validation_rejects_bad_quantities_and_missing_fields():
    base = {"reference": "DEL-1", "item": "Rice", "category": "Dry goods",
            "quantity": 10, "unit": "kg", "expiry_date": "2027-06-01"}
    for change in ({"quantity": 0}, {"quantity": -3}, {"quantity": True},
                   {"quantity": 2.5}, {"reference": " "}, {"item": ""},
                   {"unit": None}):
        with pytest.raises(ValidationError):
            validate_lot({**base, **change}, TODAY)
    with pytest.raises(ValidationError):
        validate_lot("not a dict", TODAY)


def test_lot_id_is_deterministic_by_reference():
    first = make_lot("DEL-42", "2027-03-01")
    again = make_lot("del-42", "2027-03-01")  # reference case-insensitive
    other = make_lot("DEL-43", "2027-03-01")
    assert first["id"] == again["id"]
    assert first["id"] != other["id"]


def test_fefo_picks_earliest_expiry_first_across_lots():
    late = make_lot("DEL-1", "2027-06-01", quantity=10)
    early = make_lot("DEL-2", "2027-01-10", quantity=6)
    mid = make_lot("DEL-3", "2027-03-01", quantity=10)
    lines, usable = plan_allocation(request(12), [late, early, mid], [], TODAY)
    assert usable == 26
    assert [(line["lot_id"], line["quantity"]) for line in lines] == [
        (early["id"], 6), (mid["id"], 6)]
    assert lines[0]["expiry_date"] == "2027-01-10"


def test_expired_lots_are_never_allocated():
    expired = make_lot("DEL-1", "2026-12-30", quantity=50)  # yesterday
    fresh = make_lot("DEL-2", "2027-02-01", quantity=4)
    lines, usable = plan_allocation(request(5), [expired, fresh], [], TODAY)
    assert lines == [] and usable == 4  # all-or-nothing, expired excluded
    lines, _ = plan_allocation(request(4), [expired, fresh], [], TODAY)
    assert [line["lot_id"] for line in lines] == [fresh["id"]]


def test_lot_is_usable_through_its_expiry_date():
    lot = make_lot("DEL-1", "2026-12-31", quantity=3)  # expires today
    lines, usable = plan_allocation(request(3), [lot], [], TODAY)
    assert usable == 3 and lines[0]["quantity"] == 3
    view = lot_view(lot, [], TODAY)
    assert view["expired"] is False and view["status"] == "expiring_soon"
    assert lot_view(lot, [], date(2027, 1, 1))["status"] == "expired"


def test_item_and_unit_must_both_match_case_insensitively():
    tins = make_lot("DEL-1", "2027-03-01", quantity=10, unit="tins")
    packs = make_lot("DEL-2", "2027-02-01", quantity=10, unit="4-packs")
    lines, usable = plan_allocation(
        request(6, item="baked BEANS", unit="TINS"), [tins, packs], [], TODAY)
    assert usable == 10
    assert [line["lot_id"] for line in lines] == [tins["id"]]


def test_remaining_is_derived_and_cancel_frees_stock():
    lot = make_lot("DEL-1", "2027-03-01", quantity=10)
    fields = request(7)
    lines, _ = plan_allocation(fields, [lot], [], TODAY)
    allocation = build_allocation(fields, lines, NOW)
    view = lot_view(lot, [allocation], TODAY)
    assert view["allocated_quantity"] == 7
    assert view["remaining_quantity"] == 3
    cancelled = {**allocation, "cancelled_at": NOW.isoformat()}
    view = lot_view(lot, [cancelled], TODAY)
    assert view["allocated_quantity"] == 0
    assert view["remaining_quantity"] == 10


def test_status_precedence_depleted_beats_expired():
    lot = make_lot("DEL-1", "2026-12-01", quantity=2)  # expired, empty below
    allocation = build_allocation(request(2), [
        {"lot_id": lot["id"], "quantity": 2, "expiry_date": "2026-12-01"}], NOW)
    view = lot_view(lot, [allocation], TODAY)
    assert view["status"] == "depleted" and view["expired"] is True
    assert lot_view(lot, [], TODAY)["status"] == "expired"
    soon = make_lot("DEL-2", "2027-01-07", quantity=1)  # exactly 7 days
    assert lot_view(soon, [], TODAY)["status"] == "expiring_soon"
    later = make_lot("DEL-3", "2027-01-08", quantity=1)  # 8 days
    assert lot_view(later, [], TODAY)["status"] == "available"


def test_stock_summary_separates_usable_soon_and_expired():
    lots = [
        make_lot("DEL-1", "2027-06-01", quantity=20),
        make_lot("DEL-2", "2027-01-05", quantity=6),    # expiring soon
        make_lot("DEL-3", "2026-12-01", quantity=9),    # expired waste
        make_lot("DEL-4", "2027-06-01", quantity=5, item="Rice", unit="kg"),
    ]
    summary = stock_summary(lots, [], TODAY)
    beans = next(g for g in summary if g["item"] == "Baked beans")
    assert beans["usable_quantity"] == 26
    assert beans["expiring_soon_quantity"] == 6
    assert beans["expired_quantity"] == 9
    assert beans["lot_count"] == 3
    rice = next(g for g in summary if g["item"] == "Rice")
    assert rice["usable_quantity"] == 5 and rice["unit"] == "kg"


def test_allocation_validation():
    with pytest.raises(ValidationError):
        validate_allocation({"reference": "H-1", "item": "Rice", "unit": "kg",
                             "quantity": 0, "recipient_name": "Sam"})
    with pytest.raises(ValidationError):
        validate_allocation({"item": "Rice", "unit": "kg", "quantity": 1,
                             "recipient_name": "Sam"})  # no ticket reference
