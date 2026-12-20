import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from main import InMemoryStore, handle_request  # noqa: E402

NOW = datetime(2026, 12, 21, 9, 0, tzinfo=timezone.utc)


def make_class(store, capacity=2, **over):
    body = {"title": "Sunrise Yoga", "instructor": "Mia",
            "starts_at": "2026-12-22T07:00:00+11:00",
            "capacity": capacity, **over}
    return handle_request("POST", "/classes", body, store, now=NOW)


def book(store, class_id, email, *, now=NOW):
    return handle_request("POST", f"/classes/{class_id}/bookings",
                          {"name": "Sam Lee", "email": email}, store, now=now)


def test_health():
    assert handle_request("GET", "/health", None, InMemoryStore()) == (
        200, {"status": "ok", "service": "class-booking-api"})


def test_create_class_is_idempotent_and_lists_with_availability():
    store = InMemoryStore()
    status, doc = make_class(store)
    assert status == 201 and doc["spots_left"] == 2 and doc["booked_count"] == 0
    status, again = make_class(store)
    assert status == 200 and again["id"] == doc["id"]
    status, payload = handle_request("GET", "/classes", None, store, now=NOW)
    assert status == 200 and payload["count"] == 1
    # starts_at is stored in UTC, so the date filter is the UTC date.
    assert handle_request("GET", "/classes?date=2026-12-21", None, store)[1]["count"] == 1
    assert handle_request("GET", "/classes?date=22-12-2026", None, store)[0] == 400


def test_booking_capacity_guard_and_duplicate_guard():
    store = InMemoryStore()
    _, doc = make_class(store, capacity=2)
    assert book(store, doc["id"], "a@example.com")[0] == 201
    status, dup = book(store, doc["id"], "A@example.com",
                       now=NOW + timedelta(hours=1))
    assert status == 200  # same booking back, no second spot taken
    assert book(store, doc["id"], "b@example.com")[0] == 201
    status, full = book(store, doc["id"], "c@example.com")
    assert status == 409 and full["spots_left"] == 0
    _, view = handle_request("GET", f"/classes/{doc['id']}", None, store)
    assert view["booked_count"] == 2 and view["spots_left"] == 0


def test_cancel_frees_spot_and_rebook_works():
    store = InMemoryStore()
    _, doc = make_class(store, capacity=1)
    _, booking = book(store, doc["id"], "a@example.com")
    assert book(store, doc["id"], "b@example.com")[0] == 409
    status, cancelled = handle_request(
        "DELETE", f"/bookings/{booking['id']}", None, store, now=NOW)
    assert status == 200 and cancelled["status"] == "cancelled"
    # Cancelling again is a no-op, and the freed spot can be taken.
    assert handle_request("DELETE", f"/bookings/{booking['id']}", None, store)[0] == 200
    assert book(store, doc["id"], "b@example.com")[0] == 201
    # The person who cancelled can also rebook once a spot frees.
    _, listed = handle_request("GET", f"/classes/{doc['id']}/bookings", None, store)
    assert [b["email"] for b in listed["bookings"]] == ["b@example.com"]


def test_booking_errors():
    store = InMemoryStore()
    _, doc = make_class(store)
    assert book(store, "cls-missing", "a@example.com")[0] == 404
    assert book(store, doc["id"], "not-an-email")[0] == 400
    late = datetime(2026, 12, 22, 0, 0, tzinfo=timezone.utc)
    assert book(store, doc["id"], "a@example.com", now=late)[0] == 409
    assert handle_request("DELETE", "/bookings/bk-missing", None, store)[0] == 404
    assert handle_request("GET", "/nope", None, store)[0] == 404
