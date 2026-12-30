"""API tests through handle_request with the in-memory store."""

import os
import sys
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import main  # noqa: E402
from main import InMemoryStore, handle_request  # noqa: E402

NOW = datetime(2026, 12, 31, 9, 0, tzinfo=timezone.utc)


def add_lot(store, reference="DEL-1", expiry="2027-03-01", quantity=10,
            item="Baked beans", unit="tins", now=NOW):
    return handle_request("POST", "/lots", {
        "reference": reference, "item": item, "category": "Tinned food",
        "quantity": quantity, "unit": unit, "expiry_date": expiry,
        "donor": "Community drive",
    }, store, now)


def allocate(store, reference="HAMPER-1", quantity=4, item="Baked beans",
             unit="tins", recipient="Sam", now=NOW):
    return handle_request("POST", "/allocations", {
        "reference": reference, "item": item, "unit": unit,
        "quantity": quantity, "recipient_name": recipient,
    }, store, now)


def test_health():
    status, payload = handle_request("GET", "/health", None, InMemoryStore(), NOW)
    assert status == 200 and payload["service"] == "pantry-stock-api"


def test_add_lot_retry_same_reference_and_conflict_on_different_details():
    store = InMemoryStore()
    status, lot = add_lot(store)
    assert status == 201 and lot["remaining_quantity"] == 10
    assert lot["status"] == "available"
    status, again = add_lot(store)
    assert status == 200 and again["id"] == lot["id"]
    # Same delivery note, different quantity: a data-entry clash, 409.
    status, payload = add_lot(store, quantity=99)
    assert status == 409 and "reference" in payload["error"]
    status, payload = handle_request("GET", "/lots", None, store, NOW)
    assert len(payload["lots"]) == 1


def test_allocation_is_fefo_and_reduces_derived_remaining():
    store = InMemoryStore()
    _, late = add_lot(store, "DEL-1", "2027-06-01", quantity=10)
    _, early = add_lot(store, "DEL-2", "2027-01-10", quantity=6)
    status, allocation = allocate(store, quantity=9)
    assert status == 201 and allocation["status"] == "active"
    assert [(line["lot_id"], line["quantity"]) for line in allocation["lines"]] == [
        (early["id"], 6), (late["id"], 3)]
    status, payload = handle_request("GET", "/stock", None, store, NOW)
    beans = payload["stock"][0]
    assert beans["usable_quantity"] == 7
    assert beans["allocated_quantity"] == 9
    assert beans["expiring_soon_quantity"] == 0  # early lot fully allocated


def test_allocation_retry_is_idempotent_and_never_double_promises():
    store = InMemoryStore()
    add_lot(store, quantity=10)
    status, first = allocate(store, quantity=4)
    assert status == 201
    status, retry = allocate(store, quantity=4)
    assert status == 200 and retry["id"] == first["id"]
    status, _ = allocate(store, quantity=5)  # same ticket, other details
    assert status == 409
    _, payload = handle_request("GET", "/stock", None, store, NOW)
    assert payload["stock"][0]["usable_quantity"] == 6


def test_insufficient_usable_stock_is_409_with_numbers_and_no_partial():
    store = InMemoryStore()
    add_lot(store, "DEL-1", "2026-12-01", quantity=50)  # expired
    add_lot(store, "DEL-2", "2027-03-01", quantity=3)
    status, payload = allocate(store, quantity=10)
    assert status == 409
    assert payload["requested_quantity"] == 10
    assert payload["usable_quantity"] == 3  # expired 50 never counted
    _, payload = handle_request("GET", "/allocations", None, store, NOW)
    assert payload["allocations"] == []  # nothing half-promised


def test_cancel_frees_stock_idempotently_and_ticket_can_be_reissued():
    store = InMemoryStore()
    add_lot(store, quantity=5)
    _, allocation = allocate(store, quantity=5)
    status, _ = allocate(store, "HAMPER-2", quantity=1, recipient="Jo")
    assert status == 409  # shelf fully promised
    status, cancelled = handle_request(
        "POST", f"/allocations/{allocation['id']}/cancel", {}, store, NOW)
    assert status == 200 and cancelled["status"] == "cancelled"
    status, again = handle_request(
        "POST", f"/allocations/{allocation['id']}/cancel", {}, store, NOW)
    assert status == 200 and again["cancelled_at"] == cancelled["cancelled_at"]
    # The freed stock can go to the next hamper...
    status, _ = allocate(store, "HAMPER-2", quantity=5, recipient="Jo")
    assert status == 201
    # ...and the cancelled ticket itself can be re-issued later.
    handle_request("POST", "/allocations/" +
                   allocate(store, "HAMPER-2", quantity=5, recipient="Jo")[1]["id"] +
                   "/cancel", {}, store, NOW)
    status, reissued = allocate(store, quantity=2)
    assert status == 201 and reissued["status"] == "active"


def test_lot_listing_filters_and_expiry_views_over_time():
    store = InMemoryStore()
    add_lot(store, "DEL-1", "2027-01-03", quantity=4)   # soon
    add_lot(store, "DEL-2", "2027-09-01", quantity=4)   # available
    add_lot(store, "DEL-3", "2027-09-01", quantity=4, item="Rice", unit="kg")
    _, payload = handle_request("GET", "/lots?status=expiring_soon", None, store, NOW)
    assert [lot["reference"] for lot in payload["lots"]] == ["DEL-1"]
    _, payload = handle_request("GET", "/lots?item=rice", None, store, NOW)
    assert [lot["reference"] for lot in payload["lots"]] == ["DEL-3"]
    status, _ = handle_request("GET", "/lots?status=stale", None, store, NOW)
    assert status == 400
    # A week later the soon lot has crossed its expiry date.
    later = NOW + timedelta(days=8)
    _, payload = handle_request("GET", "/lots?status=expired", None, store, later)
    assert [lot["reference"] for lot in payload["lots"]] == ["DEL-1"]
    _, payload = handle_request("GET", "/stock", None, store, later)
    beans = next(g for g in payload["stock"] if g["item"] == "Baked beans")
    assert beans["usable_quantity"] == 4 and beans["expired_quantity"] == 4


def test_errors_are_clean():
    store = InMemoryStore()
    status, _ = handle_request("GET", "/lots/nope", None, store, NOW)
    assert status == 404
    status, _ = handle_request("GET", "/allocations/nope", None, store, NOW)
    assert status == 404
    status, _ = handle_request("POST", "/allocations/nope/cancel", {}, store, NOW)
    assert status == 404
    status, payload = handle_request("POST", "/lots", {"item": "Rice"}, store, NOW)
    assert status == 400 and "reference" in payload["error"]
    status, _ = handle_request("DELETE", "/lots", None, store, NOW)
    assert status == 404


def test_default_store_must_be_chosen_explicitly(monkeypatch):
    monkeypatch.setattr(main, "_default_store", None)
    monkeypatch.setenv("PANTRY_USE_LOCAL", "yes")  # typo stops startup
    try:
        main.default_store()
        raise AssertionError("expected ValueError")
    except ValueError as exc:
        assert "PANTRY_USE_LOCAL" in str(exc)
    monkeypatch.setattr(main, "_default_store", None)
    monkeypatch.setenv("PANTRY_USE_LOCAL", "1")
    assert isinstance(main.default_store(), InMemoryStore)
    monkeypatch.setattr(main, "_default_store", None)
    monkeypatch.delenv("PANTRY_USE_LOCAL")
    store = main.default_store()
    assert isinstance(store, main.FirestoreStore)  # lazy: no client yet
    assert store._prefix == "pantry_"
