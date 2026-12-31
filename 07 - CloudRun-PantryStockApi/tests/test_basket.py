"""Day-2 tests: hamper baskets, pantry-local expiry, collect, write-off."""

import os
import sys
from datetime import date, datetime, timezone

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import main  # noqa: E402
from main import InMemoryStore, handle_request  # noqa: E402
from pantry import (  # noqa: E402
    ValidationError,
    allocation_view,
    build_allocation,
    build_lot,
    local_today,
    lot_view,
    plan_basket,
    stock_summary,
    validate_allocation,
    validate_lot,
)

TODAY = date(2027, 1, 1)
NOW = datetime(2027, 1, 1, 9, 0, tzinfo=timezone.utc)
# 13:30 UTC on 31 Dec is 00:30 on 1 Jan in Sydney (AEDT, UTC+11):
# the local date has rolled over, the UTC date has not.
SYDNEY_NEW_YEAR = datetime(2026, 12, 31, 13, 30, tzinfo=timezone.utc)


def make_lot(reference, expiry, quantity=10, item="Baked beans", unit="tins"):
    fields = validate_lot({
        "reference": reference, "item": item, "category": "Tinned food",
        "quantity": quantity, "unit": unit, "expiry_date": expiry,
    }, TODAY)
    return build_lot(fields, NOW)


def basket(*items, reference="HAMPER-1", recipient="Sam"):
    return validate_allocation({
        "reference": reference, "recipient_name": recipient,
        "items": [{"item": item, "unit": unit, "quantity": quantity}
                  for item, unit, quantity in items],
    })


def add_lot(store, reference="DEL-1", expiry="2027-03-01", quantity=10,
            item="Baked beans", unit="tins", now=NOW):
    return handle_request("POST", "/lots", {
        "reference": reference, "item": item, "category": "Tinned food",
        "quantity": quantity, "unit": unit, "expiry_date": expiry,
    }, store, now)


def allocate_basket(store, items, reference="HAMPER-1", recipient="Sam",
                    now=NOW):
    return handle_request("POST", "/allocations", {
        "reference": reference, "recipient_name": recipient,
        "items": [{"item": item, "unit": unit, "quantity": quantity}
                  for item, unit, quantity in items],
    }, store, now)


def test_basket_validation_merges_duplicates_and_rejects_ambiguity():
    fields = basket(("Baked beans", "tins", 2), ("baked BEANS", "TINS", 3),
                    ("Rice", "kg", 1))
    assert fields["items"] == [
        {"item": "Baked beans", "unit": "tins", "quantity": 5},
        {"item": "Rice", "unit": "kg", "quantity": 1},
    ]
    # Day-1 single-item form normalises to a one-item basket.
    legacy = validate_allocation({
        "reference": "H-2", "item": "Rice", "unit": "kg", "quantity": 2,
        "recipient_name": "Sam"})
    assert legacy["items"] == [{"item": "Rice", "unit": "kg", "quantity": 2}]
    for bad in (
            {"reference": "H-3", "recipient_name": "Sam", "items": []},
            {"reference": "H-3", "recipient_name": "Sam", "items": "Rice"},
            {"reference": "H-3", "recipient_name": "Sam",
             "items": [{"item": "Rice", "unit": "kg", "quantity": True}]},
            {"reference": "H-3", "recipient_name": "Sam", "item": "Rice",
             "unit": "kg", "quantity": 1,
             "items": [{"item": "Rice", "unit": "kg", "quantity": 1}]},
            {"reference": "H-3", "recipient_name": "Sam",
             "items": [{"item": f"Item {n}", "unit": "tins", "quantity": 1}
                       for n in range(21)]},
    ):
        with pytest.raises(ValidationError):
            validate_allocation(bad)


def test_plan_basket_picks_fefo_per_item():
    late = make_lot("DEL-1", "2027-06-01", quantity=10)
    early = make_lot("DEL-2", "2027-01-10", quantity=6)
    rice = make_lot("DEL-3", "2027-05-01", quantity=8, item="Rice", unit="kg")
    fields = basket(("Baked beans", "tins", 12), ("Rice", "kg", 4))
    lines, shortages = plan_basket(fields, [late, early, rice], [], TODAY)
    assert shortages == []
    assert [(line["item"], line["lot_id"], line["quantity"])
            for line in lines] == [
        ("Baked beans", early["id"], 6),
        ("Baked beans", late["id"], 6),
        ("Rice", rice["id"], 4),
    ]


def test_plan_basket_is_all_or_nothing_and_names_every_shortage():
    beans = make_lot("DEL-1", "2027-03-01", quantity=2)
    rice = make_lot("DEL-2", "2027-03-01", quantity=1, item="Rice", unit="kg")
    fields = basket(("Baked beans", "tins", 5), ("Rice", "kg", 3))
    lines, shortages = plan_basket(fields, [beans, rice], [], TODAY)
    assert lines == []  # nothing half-promised
    assert shortages == [
        {"item": "Baked beans", "unit": "tins",
         "requested_quantity": 5, "usable_quantity": 2},
        {"item": "Rice", "unit": "kg",
         "requested_quantity": 3, "usable_quantity": 1},
    ]


def test_local_today_uses_pantry_timezone_not_utc():
    assert local_today(SYDNEY_NEW_YEAR, "Australia/Sydney") == date(2027, 1, 1)
    assert local_today(SYDNEY_NEW_YEAR, "UTC") == date(2026, 12, 31)
    # Perth is UTC+8 year-round: still 31 Dec at that instant.
    assert local_today(SYDNEY_NEW_YEAR, "Australia/Perth") == date(2026, 12, 31)
    with pytest.raises(ValidationError):
        local_today(SYDNEY_NEW_YEAR, "Australia/Sidney")  # typo


def test_collected_allocation_keeps_counting_against_the_lot():
    lot = make_lot("DEL-1", "2027-03-01", quantity=10)
    fields = basket(("Baked beans", "tins", 7))
    lines, _ = plan_basket(fields, [lot], [], TODAY)
    allocation = build_allocation(fields, lines, NOW)
    collected = {**allocation, "collected_at": NOW.isoformat()}
    assert allocation_view(collected)["status"] == "collected"
    view = lot_view(lot, [collected], TODAY)
    assert view["allocated_quantity"] == 7
    assert view["remaining_quantity"] == 3  # food left; never returns


def test_written_off_lot_leaves_expired_view_but_stays_reported():
    lot = make_lot("DEL-1", "2026-12-01", quantity=9)  # expired
    written_off = {**lot, "written_off_at": NOW.isoformat(),
                   "write_off_reason": "past expiry, binned"}
    view = lot_view(written_off, [], TODAY)
    assert view["status"] == "written_off"
    assert view["written_off_quantity"] == 9
    assert view["remaining_quantity"] == 9  # audit figure stays
    beans = stock_summary([written_off], [], TODAY)[0]
    assert beans["expired_quantity"] == 0
    assert beans["written_off_quantity"] == 9
    assert beans["usable_quantity"] == 0


def test_basket_allocation_reduces_stock_for_every_item():
    store = InMemoryStore()
    add_lot(store, "DEL-1", quantity=10)
    add_lot(store, "DEL-2", quantity=8, item="Rice", unit="kg")
    status, allocation = allocate_basket(
        store, [("Baked beans", "tins", 4), ("Rice", "kg", 3)])
    assert status == 201 and allocation["status"] == "active"
    assert [(line["item"], line["quantity"]) for line in allocation["lines"]] == [
        ("Baked beans", 4), ("Rice", 3)]
    _, payload = handle_request("GET", "/stock", None, store, NOW)
    usable = {g["item"]: g["usable_quantity"] for g in payload["stock"]}
    assert usable == {"Baked beans": 6, "Rice": 5}


def test_basket_shortage_is_409_with_shortages_and_no_partial_promise():
    store = InMemoryStore()
    add_lot(store, "DEL-1", quantity=2)
    add_lot(store, "DEL-2", quantity=8, item="Rice", unit="kg")
    status, payload = allocate_basket(
        store, [("Baked beans", "tins", 5), ("Rice", "kg", 3)])
    assert status == 409
    assert payload["shortages"] == [
        {"item": "Baked beans", "unit": "tins",
         "requested_quantity": 5, "usable_quantity": 2}]
    _, payload = handle_request("GET", "/allocations", None, store, NOW)
    assert payload["allocations"] == []
    _, payload = handle_request("GET", "/stock", None, store, NOW)
    usable = {g["item"]: g["usable_quantity"] for g in payload["stock"]}
    assert usable == {"Baked beans": 2, "Rice": 8}  # rice untouched too


def test_basket_retry_is_idempotent_and_conflict_on_different_basket():
    store = InMemoryStore()
    add_lot(store, "DEL-1", quantity=10)
    add_lot(store, "DEL-2", quantity=8, item="Rice", unit="kg")
    items = [("Baked beans", "tins", 4), ("Rice", "kg", 3)]
    status, first = allocate_basket(store, items)
    assert status == 201
    status, retry = allocate_basket(store, items)
    assert status == 200 and retry["id"] == first["id"]
    status, _ = allocate_basket(
        store, [("Baked beans", "tins", 4), ("Rice", "kg", 4)])
    assert status == 409  # same ticket, different basket
    _, payload = handle_request("GET", "/stock", None, store, NOW)
    usable = {g["item"]: g["usable_quantity"] for g in payload["stock"]}
    assert usable == {"Baked beans": 6, "Rice": 5}  # promised once only


def test_collect_is_idempotent_and_blocks_cancel():
    store = InMemoryStore()
    add_lot(store, quantity=5)
    _, allocation = allocate_basket(store, [("Baked beans", "tins", 5)])
    status, collected = handle_request(
        "POST", f"/allocations/{allocation['id']}/collect", {}, store, NOW)
    assert status == 200 and collected["status"] == "collected"
    status, again = handle_request(
        "POST", f"/allocations/{allocation['id']}/collect", {}, store, NOW)
    assert status == 200 and again["collected_at"] == collected["collected_at"]
    status, _ = handle_request(
        "POST", f"/allocations/{allocation['id']}/cancel", {}, store, NOW)
    assert status == 409  # handed over; cannot be un-promised
    _, payload = handle_request("GET", "/stock", None, store, NOW)
    assert payload["stock"][0]["usable_quantity"] == 0
    _, payload = handle_request(
        "GET", "/allocations?status=collected", None, store, NOW)
    assert [a["id"] for a in payload["allocations"]] == [allocation["id"]]


def test_cancelled_allocation_cannot_be_collected():
    store = InMemoryStore()
    add_lot(store, quantity=5)
    _, allocation = allocate_basket(store, [("Baked beans", "tins", 2)])
    handle_request("POST", f"/allocations/{allocation['id']}/cancel",
                   {}, store, NOW)
    status, _ = handle_request(
        "POST", f"/allocations/{allocation['id']}/collect", {}, store, NOW)
    assert status == 409
    status, _ = handle_request(
        "POST", "/allocations/nope/collect", {}, store, NOW)
    assert status == 404


def test_write_off_expired_lot_through_api():
    store = InMemoryStore()
    _, expired = add_lot(store, "DEL-1", expiry="2026-12-01", quantity=9)
    _, fresh = add_lot(store, "DEL-2", expiry="2027-06-01", quantity=4)
    # Fresh stock cannot be written off; that would hide real food.
    status, _ = handle_request(
        "POST", f"/lots/{fresh['id']}/write-off", {"reason": "oops"}, store, NOW)
    assert status == 409
    status, written_off = handle_request(
        "POST", f"/lots/{expired['id']}/write-off",
        {"reason": "past expiry, binned"}, store, NOW)
    assert status == 200 and written_off["status"] == "written_off"
    assert written_off["write_off_reason"] == "past expiry, binned"
    status, again = handle_request(
        "POST", f"/lots/{expired['id']}/write-off", {}, store, NOW)
    assert status == 200
    assert again["written_off_at"] == written_off["written_off_at"]
    _, payload = handle_request("GET", "/stock", None, store, NOW)
    beans = payload["stock"][0]
    assert beans["usable_quantity"] == 4
    assert beans["expired_quantity"] == 0
    assert beans["written_off_quantity"] == 9
    _, payload = handle_request(
        "GET", "/lots?status=written_off", None, store, NOW)
    assert [lot["reference"] for lot in payload["lots"]] == ["DEL-1"]
    status, _ = handle_request(
        "POST", "/lots/nope/write-off", {}, store, NOW)
    assert status == 404


def test_expiry_is_judged_on_pantry_local_date(monkeypatch):
    monkeypatch.setenv("PANTRY_TIMEZONE", "Australia/Sydney")
    store = InMemoryStore()
    # Expires 31 Dec; at SYDNEY_NEW_YEAR it is already 1 Jan locally,
    # so the lot is expired even though the UTC date is still 31 Dec.
    add_lot(store, "DEL-1", expiry="2026-12-31", quantity=3,
            now=SYDNEY_NEW_YEAR)
    status, payload = allocate_basket(
        store, [("Baked beans", "tins", 1)], now=SYDNEY_NEW_YEAR)
    assert status == 409
    assert payload["shortages"][0]["usable_quantity"] == 0
    _, payload = handle_request("GET", "/health", None, store, SYDNEY_NEW_YEAR)
    assert payload["timezone"] == "Australia/Sydney"
    assert payload["local_date"] == "2027-01-01"
    # The same instant judged in UTC is still the expiry date itself,
    # so the lot is usable through it.
    monkeypatch.setenv("PANTRY_TIMEZONE", "UTC")
    status, _ = allocate_basket(
        store, [("Baked beans", "tins", 1)], now=SYDNEY_NEW_YEAR)
    assert status == 201


def test_mistyped_timezone_stops_startup_naming_the_variable(monkeypatch):
    monkeypatch.setenv("PANTRY_TIMEZONE", "Australia/Sidney")
    with pytest.raises(ValueError, match="PANTRY_TIMEZONE"):
        main.pantry_timezone()
    with pytest.raises(ValueError, match="PANTRY_TIMEZONE"):
        handle_request("GET", "/health", None, InMemoryStore(), NOW)
    monkeypatch.delenv("PANTRY_TIMEZONE")
    assert main.pantry_timezone() == "Australia/Sydney"


def test_single_item_shortage_keeps_day_one_fields():
    store = InMemoryStore()
    add_lot(store, quantity=3)
    status, payload = handle_request("POST", "/allocations", {
        "reference": "HAMPER-9", "item": "Baked beans", "unit": "tins",
        "quantity": 10, "recipient_name": "Sam",
    }, store, NOW)
    assert status == 409
    assert payload["requested_quantity"] == 10
    assert payload["usable_quantity"] == 3
    assert payload["shortages"][0]["item"] == "Baked beans"


def test_day_one_allocation_record_reads_back_as_basket():
    # A record stored before day 2: top-level item/unit/quantity,
    # no items list, no collected_at. It must still view, match a
    # retry, and count against its lot.
    store = InMemoryStore()
    _, lot = add_lot(store, quantity=10)
    store.put("allocations", {
        "id": "hamper-legacy", "reference": "HAMPER-OLD",
        "item": "Baked beans", "unit": "tins", "quantity": 4,
        "recipient_name": "Sam", "note": "",
        "lines": [{"lot_id": lot["id"], "quantity": 4,
                   "expiry_date": "2027-03-01"}],
        "cancelled_at": None, "created_at": NOW.isoformat(),
    })
    status, view = handle_request(
        "GET", "/allocations/hamper-legacy", None, store, NOW)
    assert status == 200 and view["status"] == "active"
    assert view["items"] == [
        {"item": "Baked beans", "unit": "tins", "quantity": 4}]
    _, payload = handle_request("GET", "/stock", None, store, NOW)
    assert payload["stock"][0]["usable_quantity"] == 6
