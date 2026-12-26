"""API tests through handle_request with the in-memory store."""

import os
import sys
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from main import InMemoryStore, handle_request  # noqa: E402

NOW = datetime(2026, 12, 26, 9, 0, tzinfo=timezone.utc)


def setup_tool(store):
    status, tool = handle_request(
        "POST", "/tools",
        {"name": "Cordless Drill", "category": "Power tools",
         "daily_rate_cents": 500, "deposit_cents": 5000}, store, NOW)
    assert status == 201
    return tool


def checkout(store, tool_id, member="Sam", due_days=3, now=NOW):
    return handle_request(
        "POST", "/hires",
        {"tool_id": tool_id, "member_name": member,
         "due_at": (now + timedelta(days=due_days)).isoformat()}, store, now)


def test_health():
    status, payload = handle_request("GET", "/health", None, InMemoryStore(), NOW)
    assert status == 200 and payload["service"] == "tool-hire-api"


def test_add_tool_idempotent_and_listed_available():
    store = InMemoryStore()
    tool = setup_tool(store)
    status, again = handle_request(
        "POST", "/tools",
        {"name": "Cordless Drill", "category": "Power tools"}, store, NOW)
    assert status == 200 and again["id"] == tool["id"]
    status, payload = handle_request("GET", "/tools?status=available", None, store, NOW)
    assert [t["id"] for t in payload["tools"]] == [tool["id"]]


def test_checkout_conflict_retry_and_return_flow():
    store = InMemoryStore()
    tool = setup_tool(store)
    status, hire = checkout(store, tool["id"])
    assert status == 201 and hire["status"] == "active"

    # Retried checkout lands on the same hire; another member gets 409.
    status, retry = checkout(store, tool["id"])
    assert status == 200 and retry["id"] == hire["id"]
    status, _ = checkout(store, tool["id"], member="Jo")
    assert status == 409

    status, payload = handle_request("GET", "/tools?status=on_hire", None, store, NOW)
    assert [t["id"] for t in payload["tools"]] == [tool["id"]]

    late = NOW + timedelta(days=5)
    status, payload = handle_request("GET", "/hires?status=overdue", None, store, late)
    assert [h["id"] for h in payload["hires"]] == [hire["id"]]
    assert payload["hires"][0]["late_fee_cents"] == 1000  # 2 days x 500

    status, returned = handle_request(
        "POST", f"/hires/{hire['id']}/return", {}, store, late)
    assert status == 200 and returned["status"] == "returned"
    assert returned["late_days"] == 2

    # Return is idempotent, and the tool can go out again.
    status, again = handle_request(
        "POST", f"/hires/{hire['id']}/return", {}, store, late + timedelta(days=1))
    assert status == 200 and again["returned_at"] == returned["returned_at"]
    status, _ = checkout(store, tool["id"], member="Jo", now=late)
    assert status == 201


def test_errors_are_clean():
    store = InMemoryStore()
    assert handle_request("POST", "/tools", {}, store, NOW)[0] == 400
    assert handle_request("GET", "/tools/nope", None, store, NOW)[0] == 404
    assert handle_request("GET", "/tools?status=missing", None, store, NOW)[0] == 400
    assert checkout(store, "nope")[0] == 404
    assert handle_request("POST", "/hires/nope/return", {}, store, NOW)[0] == 404
    assert handle_request("GET", "/unknown", None, store, NOW)[0] == 404


def test_return_before_checkout_rejected():
    store = InMemoryStore()
    tool = setup_tool(store)
    _, hire = checkout(store, tool["id"])
    status, _ = handle_request(
        "POST", f"/hires/{hire['id']}/return",
        {"returned_at": (NOW - timedelta(days=1)).isoformat()}, store, NOW)
    assert status == 400


# --- day 2: reservations -------------------------------------------------

def reserve(store, tool_id, member="Jo", start_days=5, end_days=7, now=NOW):
    return handle_request(
        "POST", "/reservations",
        {"tool_id": tool_id, "member_name": member,
         "starts_at": (now + timedelta(days=start_days)).isoformat(),
         "ends_at": (now + timedelta(days=end_days)).isoformat()}, store, now)


def test_reserve_overlap_adjacent_and_idempotent():
    store = InMemoryStore()
    tool = setup_tool(store)
    status, res = reserve(store, tool["id"])
    assert status == 201 and res["status"] == "upcoming"
    status, retry = reserve(store, tool["id"])
    assert status == 200 and retry["id"] == res["id"]
    assert reserve(store, tool["id"], member="Sam", start_days=6, end_days=8)[0] == 409
    # Back-to-back from the first reservation's end is fine.
    assert reserve(store, tool["id"], member="Sam", start_days=7, end_days=9)[0] == 201
    status, payload = handle_request(
        "GET", f"/reservations?tool_id={tool['id']}&status=upcoming",
        None, store, NOW)
    assert len(payload["reservations"]) == 2
    status, view = handle_request("GET", f"/tools/{tool['id']}", None, store, NOW)
    assert view["next_reservation_id"] == res["id"]


def test_reserve_against_active_and_overdue_hire():
    store = InMemoryStore()
    tool = setup_tool(store)
    checkout(store, tool["id"], due_days=3)
    # Overlapping the hire window conflicts; starting at due is fine.
    assert reserve(store, tool["id"], start_days=2, end_days=4)[0] == 409
    assert reserve(store, tool["id"], start_days=3, end_days=5)[0] == 201


def test_cancel_frees_window_and_rebook_revives():
    store = InMemoryStore()
    tool = setup_tool(store)
    _, res = reserve(store, tool["id"])
    status, cancelled = handle_request(
        "POST", f"/reservations/{res['id']}/cancel", {}, store, NOW)
    assert status == 200 and cancelled["status"] == "cancelled"
    status, again = handle_request(
        "POST", f"/reservations/{res['id']}/cancel", {}, store, NOW)
    assert status == 200 and again["cancelled_at"] == cancelled["cancelled_at"]
    # Another member can now take the window.
    assert reserve(store, tool["id"], member="Sam")[0] == 201


def test_walkin_cannot_steal_reserved_window_but_reserver_can_pick_up():
    store = InMemoryStore()
    tool = setup_tool(store)
    _, res = reserve(store, tool["id"], member="Jo", start_days=2, end_days=4)
    # Sam wants it for 3 days, overlapping Jo's booking: 409.
    assert checkout(store, tool["id"], member="Sam", due_days=3)[0] == 409
    # A short hire ending before Jo's window starts is fine.
    store2 = InMemoryStore()
    tool2 = setup_tool(store2)
    reserve(store2, tool2["id"], member="Jo", start_days=2, end_days=4)
    assert checkout(store2, tool2["id"], member="Sam", due_days=2)[0] == 201
    # Jo picks up early; the reservation becomes fulfilled.
    status, hire = checkout(store, tool["id"], member="jo", due_days=3)
    assert status == 201
    status, view = handle_request(
        "GET", f"/reservations/{res['id']}", None, store, NOW)
    assert view["status"] == "fulfilled"
    assert view["fulfilled_hire_id"] == hire["id"]
    assert handle_request(
        "POST", f"/reservations/{res['id']}/cancel", {}, store, NOW)[0] == 409


def test_reservation_errors_are_clean():
    store = InMemoryStore()
    tool = setup_tool(store)
    assert reserve(store, "nope")[0] == 404
    assert handle_request("GET", "/reservations/nope", None, store, NOW)[0] == 404
    assert handle_request(
        "POST", "/reservations/nope/cancel", {}, store, NOW)[0] == 404
    assert handle_request(
        "GET", "/reservations?status=missing", None, store, NOW)[0] == 400
    bad = {"tool_id": tool["id"], "member_name": "Jo",
           "starts_at": NOW.isoformat(), "ends_at": NOW.isoformat()}
    assert handle_request("POST", "/reservations", bad, store, NOW)[0] == 400
