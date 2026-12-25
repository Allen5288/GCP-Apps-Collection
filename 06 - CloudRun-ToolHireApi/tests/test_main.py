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
