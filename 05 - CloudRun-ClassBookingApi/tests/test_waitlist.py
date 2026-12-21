import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from main import InMemoryStore, handle_request  # noqa: E402

NOW = datetime(2026, 12, 22, 9, 0, tzinfo=timezone.utc)


def at(minutes):
    return NOW + timedelta(minutes=minutes)


def make_full_class(store, capacity=1):
    status, doc = handle_request(
        "POST", "/classes",
        {"title": "Sunrise Yoga", "instructor": "Mia",
         "starts_at": "2026-12-23T07:00:00+11:00", "capacity": capacity},
        store, now=NOW)
    assert status == 201
    for i in range(capacity):
        status, _ = book(store, doc["id"], f"member{i}@example.com", now=at(i))
        assert status == 201
    return doc


def book(store, class_id, email, *, now=NOW):
    return handle_request("POST", f"/classes/{class_id}/bookings",
                          {"name": "Sam Lee", "email": email}, store, now=now)


def join(store, class_id, email, *, now=NOW):
    return handle_request("POST", f"/classes/{class_id}/waitlist",
                          {"name": "Sam Lee", "email": email}, store, now=now)


def queue(store, class_id):
    status, payload = handle_request(
        "GET", f"/classes/{class_id}/waitlist", None, store, now=NOW)
    assert status == 200
    return payload


def test_join_full_class_gets_position_in_join_order():
    store = InMemoryStore()
    doc = make_full_class(store)
    status, first = join(store, doc["id"], "a@example.com", now=at(5))
    assert status == 201 and first["position"] == 1 and first["status"] == "waiting"
    status, second = join(store, doc["id"], "b@example.com", now=at(6))
    assert status == 201 and second["position"] == 2
    payload = queue(store, doc["id"])
    assert [e["email"] for e in payload["waitlist"]] == ["a@example.com", "b@example.com"]
    assert [e["position"] for e in payload["waitlist"]] == [1, 2]
    assert payload["spots_left"] == 0


def test_join_is_idempotent_and_booked_member_cannot_join():
    store = InMemoryStore()
    doc = make_full_class(store)
    _, first = join(store, doc["id"], "a@example.com", now=at(5))
    status, again = join(store, doc["id"], "A@example.com", now=at(9))
    assert status == 200 and again["id"] == first["id"] and again["position"] == 1
    assert queue(store, doc["id"])["count"] == 1
    status, payload = join(store, doc["id"], "member0@example.com", now=at(10))
    assert status == 409 and "already booked" in payload["error"]


def test_join_with_spots_available_says_book_directly():
    store = InMemoryStore()
    status, doc = handle_request(
        "POST", "/classes",
        {"title": "Pilates", "instructor": "Ava",
         "starts_at": "2026-12-23T07:00:00+11:00", "capacity": 2},
        store, now=NOW)
    assert status == 201
    status, payload = join(store, doc["id"], "a@example.com")
    assert status == 409 and payload["spots_left"] == 2


def test_full_booking_response_points_at_waitlist():
    store = InMemoryStore()
    doc = make_full_class(store)
    status, payload = book(store, doc["id"], "late@example.com", now=at(5))
    assert status == 409 and payload["waitlist_available"] is True


def test_cancellation_promotes_head_and_moves_queue_up():
    store = InMemoryStore()
    doc = make_full_class(store)
    join(store, doc["id"], "a@example.com", now=at(5))
    join(store, doc["id"], "b@example.com", now=at(6))
    _, bookings = handle_request("GET", f"/classes/{doc['id']}/bookings", None, store)
    status, cancelled = handle_request(
        "DELETE", f"/bookings/{bookings['bookings'][0]['id']}", None, store, now=at(7))
    assert status == 200 and cancelled["status"] == "cancelled"
    assert [p["email"] for p in cancelled["promoted"]] == ["a@example.com"]
    # Capacity invariant: still exactly one active booking, no spot left.
    _, after = handle_request("GET", f"/classes/{doc['id']}", None, store)
    assert after["booked_count"] == 1 and after["spots_left"] == 0
    assert after["waitlist_count"] == 1
    payload = queue(store, doc["id"])
    assert [(e["email"], e["position"]) for e in payload["waitlist"]] == [("b@example.com", 1)]


def test_promoted_member_booking_retry_returns_existing_booking():
    store = InMemoryStore()
    doc = make_full_class(store)
    join(store, doc["id"], "a@example.com", now=at(5))
    _, bookings = handle_request("GET", f"/classes/{doc['id']}/bookings", None, store)
    handle_request("DELETE", f"/bookings/{bookings['bookings'][0]['id']}",
                   None, store, now=at(6))
    status, booking = book(store, doc["id"], "a@example.com", now=at(7))
    assert status == 200 and booking["status"] == "booked"
    _, after = handle_request("GET", f"/classes/{doc['id']}", None, store)
    assert after["booked_count"] == 1  # never a second spot


def test_leave_waitlist_moves_everyone_up_and_is_idempotent():
    store = InMemoryStore()
    doc = make_full_class(store)
    _, first = join(store, doc["id"], "a@example.com", now=at(5))
    join(store, doc["id"], "b@example.com", now=at(6))
    status, left = handle_request("DELETE", f"/waitlist/{first['id']}", None, store, now=at(7))
    assert status == 200 and left["status"] == "left"
    status, again = handle_request("DELETE", f"/waitlist/{first['id']}", None, store, now=at(8))
    assert status == 200 and again["status"] == "left"
    payload = queue(store, doc["id"])
    assert [(e["email"], e["position"]) for e in payload["waitlist"]] == [("b@example.com", 1)]
    # Rejoining after leaving goes to the back of the queue.
    status, rejoined = join(store, doc["id"], "a@example.com", now=at(9))
    assert status == 201 and rejoined["position"] == 2


def test_waitlist_validation_and_not_found():
    store = InMemoryStore()
    doc = make_full_class(store)
    assert join(store, "cls-missing", "a@example.com")[0] == 404
    assert join(store, doc["id"], "not-an-email")[0] == 400
    assert handle_request("DELETE", "/waitlist/wl-missing", None, store)[0] == 404
    assert handle_request("GET", "/classes/cls-missing/waitlist", None, store)[0] == 404


def test_no_promotion_into_started_class():
    store = InMemoryStore()
    doc = make_full_class(store)
    join(store, doc["id"], "a@example.com", now=at(5))
    _, bookings = handle_request("GET", f"/classes/{doc['id']}/bookings", None, store)
    after_start = datetime(2026, 12, 23, 0, 0, tzinfo=timezone.utc)
    status, cancelled = handle_request(
        "DELETE", f"/bookings/{bookings['bookings'][0]['id']}", None, store, now=after_start)
    assert status == 200 and cancelled["promoted"] == []
    assert queue(store, doc["id"])["count"] == 1
