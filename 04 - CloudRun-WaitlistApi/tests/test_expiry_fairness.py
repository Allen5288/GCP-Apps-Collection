"""Day 3 expiry and fairness: stale dates, one active offer, lapse."""
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from main import InMemoryStore, handle_request  # noqa: E402
from waitlist import active_offer, sweep_expired  # noqa: E402

NOW = datetime(2026, 12, 18, 9, 0, tzinfo=timezone.utc)
DATE = "2026-12-20"
AFTER = datetime(2026, 12, 21, 9, 0, tzinfo=timezone.utc)


def join(store, name, email, minutes=0, **over):
    body = {"name": name, "email": email, "service": "physio",
            "preferred_date": DATE, **over}
    status, payload = handle_request(
        "POST", "/waitlist", body, store, now=NOW + timedelta(minutes=minutes))
    assert status == 201
    return payload


def seeded():
    store = InMemoryStore()
    a = join(store, "Ana", "ana@example.com", 0)
    b = join(store, "Ben", "ben@example.com", 5)
    c = join(store, "Cid", "cid@example.com", 10)
    return store, a, b, c


def test_stale_queue_drops_out_on_list():
    store, a, b, _ = seeded()
    handle_request("POST", f"/waitlist/{a['id']}/offer", {}, store, now=NOW)
    status, payload = handle_request(
        "GET", f"/waitlist?service=physio&preferred_date={DATE}",
        None, store, now=AFTER)
    assert status == 200 and payload["count"] == 0
    assert payload["waiting"] == [] and payload["offered"] is None
    for entry_id in (a["id"], b["id"]):
        stored = store.get(entry_id)
        assert stored["status"] == "expired"
        assert stored["expired_reason"] == "preferred_date_passed"


def test_sweep_leaves_history_and_live_entries_alone():
    base = {"service": "physio", "preferred_date": DATE,
            "joined_at": NOW.isoformat()}
    entries = [
        {**base, "id": "wl-booked", "status": "booked",
         "preferred_date": "2026-12-17"},
        {**base, "id": "wl-cancelled", "status": "cancelled",
         "preferred_date": "2026-12-17"},
        {**base, "id": "wl-waiting", "status": "waiting"},
        {**base, "id": "wl-offered", "status": "offered",
         "offer_expires_at": (NOW + timedelta(hours=1)).isoformat()},
        {**base, "id": "wl-lapsed", "status": "offered",
         "offer_expires_at": (NOW - timedelta(minutes=1)).isoformat()},
    ]
    updated = sweep_expired(entries, now=NOW)
    assert [e["id"] for e in updated] == ["wl-lapsed"]
    assert updated[0]["expired_reason"] == "offer_lapsed"


def test_one_active_offer_per_service_and_date():
    store, a, b, _ = seeded()
    handle_request("POST", f"/waitlist/{a['id']}/offer", {}, store, now=NOW)
    # Ben is now head of the waiting queue, but the slot is
    # already offered to Ana — he cannot be offered it too.
    status, body = handle_request(
        "POST", f"/waitlist/{b['id']}/offer", {}, store, now=NOW)
    assert status == 409 and body["offered"]["id"] == a["id"]
    assert store.get(b["id"])["status"] == "waiting"
    # The queue listing shows who holds the offer.
    _, payload = handle_request(
        "GET", f"/waitlist?service=physio&preferred_date={DATE}",
        None, store, now=NOW)
    assert payload["offered"]["id"] == a["id"]
    assert payload["waiting"][0]["id"] == b["id"]
    # Cancelling the offered entry frees the slot for Ben.
    handle_request("DELETE", f"/waitlist/{a['id']}", None, store, now=NOW)
    status, body = handle_request(
        "POST", f"/waitlist/{b['id']}/offer", {}, store, now=NOW)
    assert status == 200 and body["status"] == "offered"


def test_other_queues_can_hold_their_own_offer():
    store, a, _, _ = seeded()
    massage = join(store, "Dee", "dee@example.com", 15, service="massage")
    next_day = join(store, "Eli", "eli@example.com", 20,
                    preferred_date="2026-12-21")
    for entry in (a, massage, next_day):
        status, body = handle_request(
            "POST", f"/waitlist/{entry['id']}/offer", {}, store, now=NOW)
        assert status == 200 and body["status"] == "offered"


def test_lapsed_offer_frees_next_without_touching_it():
    store, a, b, _ = seeded()
    handle_request("POST", f"/waitlist/{a['id']}/offer",
                   {"expires_in_minutes": 30}, store, now=NOW)
    late = NOW + timedelta(minutes=31)
    # Reception offers Ben directly; Ana's lapse is swept first.
    status, body = handle_request(
        "POST", f"/waitlist/{b['id']}/offer", {}, store, now=late)
    assert status == 200 and body["status"] == "offered"
    stored = store.get(a["id"])
    assert stored["status"] == "expired"
    assert stored["expired_reason"] == "offer_lapsed"


def test_accept_after_preferred_date_passes_expires():
    store, a, b, _ = seeded()
    handle_request("POST", f"/waitlist/{a['id']}/offer",
                   {"expires_in_minutes": 1440}, store, now=NOW)
    status, body = handle_request(
        "POST", f"/waitlist/{a['id']}/accept", {}, store, now=AFTER)
    assert status == 409 and body["error"] == "preferred date has passed"
    assert body["entry"]["expired_reason"] == "preferred_date_passed"
    # The rest of that queue is stale too, so nobody is next.
    assert body["next"] is None
    assert store.get(b["id"])["status"] == "expired"


def test_offer_stale_waiting_entry_expires_it():
    store, a, b, _ = seeded()
    status, body = handle_request(
        "POST", f"/waitlist/{a['id']}/offer", {}, store, now=AFTER)
    assert status == 409 and body["error"] == "preferred date has passed"
    assert body["next"] is None
    assert store.get(a["id"])["status"] == "expired"
    assert store.get(b["id"])["status"] == "expired"


def test_rejoin_after_lapse_goes_to_the_back():
    store, a, _, _ = seeded()
    handle_request("POST", f"/waitlist/{a['id']}/offer",
                   {"expires_in_minutes": 30}, store, now=NOW)
    late = NOW + timedelta(minutes=31)
    status, body = handle_request(
        "POST", "/waitlist",
        {"name": "Ana", "email": "ana@example.com", "service": "physio",
         "preferred_date": DATE},
        store, now=late)
    assert status == 201 and body["status"] == "waiting"
    assert body["position"] == 3


def test_active_offer_helper_ignores_lapsed_and_stale():
    base = {"service": "physio", "preferred_date": DATE,
            "joined_at": NOW.isoformat(), "status": "offered"}
    lapsed = {**base, "id": "wl-lapsed",
              "offer_expires_at": (NOW - timedelta(minutes=1)).isoformat()}
    stale = {**base, "id": "wl-stale", "preferred_date": "2026-12-17",
             "offer_expires_at": (NOW + timedelta(hours=1)).isoformat()}
    assert active_offer([lapsed], "physio", DATE, now=NOW) is None
    assert active_offer([stale], "physio", "2026-12-17", now=NOW) is None
    live = {**base, "id": "wl-live",
            "offer_expires_at": (NOW + timedelta(hours=1)).isoformat()}
    assert active_offer([lapsed, live], "physio", DATE, now=NOW)["id"] == "wl-live"
