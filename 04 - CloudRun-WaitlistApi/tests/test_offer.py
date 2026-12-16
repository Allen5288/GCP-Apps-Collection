"""Day 2 offer flow: offer head only, accept, decline, expiry."""
from datetime import datetime, timedelta, timezone

from main import InMemoryStore, handle_request
from waitlist import validate_offer, ValidationError
import pytest

NOW = datetime(2026, 12, 17, 9, 0, tzinfo=timezone.utc)
DATE = "2026-12-20"


def join(store, name, email, minutes=0):
    status, body = handle_request(
        "POST", "/waitlist",
        {"name": name, "email": email, "service": "physio", "preferred_date": DATE},
        store, now=NOW + timedelta(minutes=minutes))
    assert status == 201
    return body


def seeded():
    store = InMemoryStore()
    a = join(store, "Ana", "ana@example.com", 0)
    b = join(store, "Ben", "ben@example.com", 5)
    c = join(store, "Cid", "cid@example.com", 10)
    return store, a, b, c


def test_offer_only_head_of_queue():
    store, a, b, _ = seeded()
    status, body = handle_request("POST", f"/waitlist/{b['id']}/offer", {}, store, now=NOW)
    assert status == 409 and body["next"]["id"] == a["id"]
    status, body = handle_request("POST", f"/waitlist/{a['id']}/offer", {}, store, now=NOW)
    assert status == 200 and body["status"] == "offered"
    assert body["offer_expires_at"] == (NOW + timedelta(minutes=120)).isoformat()


def test_offer_window_validation():
    assert validate_offer(None) == 120
    assert validate_offer({"expires_in_minutes": 30}) == 30
    for bad in ({"expires_in_minutes": 1}, {"expires_in_minutes": 9999},
                {"expires_in_minutes": "30"}, {"note": "x"}):
        with pytest.raises(ValidationError):
            validate_offer(bad)


def test_accept_books_and_frees_next_offer():
    store, a, b, _ = seeded()
    handle_request("POST", f"/waitlist/{a['id']}/offer", {}, store, now=NOW)
    status, body = handle_request("POST", f"/waitlist/{a['id']}/accept", {}, store, now=NOW)
    assert status == 200 and body["status"] == "booked"
    status, _ = handle_request("POST", f"/waitlist/{a['id']}/accept", {}, store, now=NOW)
    assert status == 409
    status, body = handle_request("POST", f"/waitlist/{b['id']}/offer", {}, store, now=NOW)
    assert status == 200 and body["status"] == "offered"


def test_decline_moves_to_next_person():
    store, a, b, _ = seeded()
    handle_request("POST", f"/waitlist/{a['id']}/offer", {}, store, now=NOW)
    status, body = handle_request("POST", f"/waitlist/{a['id']}/decline", {}, store, now=NOW)
    assert status == 200 and body["entry"]["status"] == "declined"
    assert body["next"]["id"] == b["id"] and body["next"]["position"] == 1


def test_expired_offer_cannot_be_accepted_and_next_is_named():
    store, a, b, _ = seeded()
    handle_request("POST", f"/waitlist/{a['id']}/offer",
                   {"expires_in_minutes": 30}, store, now=NOW)
    late = NOW + timedelta(minutes=31)
    status, body = handle_request("POST", f"/waitlist/{a['id']}/accept", {}, store, now=late)
    assert status == 409 and body["entry"]["status"] == "expired"
    assert body["next"]["id"] == b["id"]
    # The next person can now be offered.
    status, body = handle_request("POST", f"/waitlist/{b['id']}/offer", {}, store, now=late)
    assert status == 200


def test_offer_unknown_and_not_waiting():
    store, a, _, _ = seeded()
    assert handle_request("POST", "/waitlist/wl-nope/offer", {}, store, now=NOW)[0] == 404
    handle_request("DELETE", f"/waitlist/{a['id']}", None, store, now=NOW)
    assert handle_request("POST", f"/waitlist/{a['id']}/offer", {}, store, now=NOW)[0] == 409


def test_offered_entry_can_still_cancel():
    store, a, b, _ = seeded()
    handle_request("POST", f"/waitlist/{a['id']}/offer", {}, store, now=NOW)
    status, body = handle_request("DELETE", f"/waitlist/{a['id']}", None, store, now=NOW)
    assert status == 200 and body["status"] == "cancelled"
