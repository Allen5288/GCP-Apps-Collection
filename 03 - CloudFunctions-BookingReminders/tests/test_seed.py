"""Tests for the seed bookings (seed.py).

Stdlib + the in-memory fakes only — no GCP imports, no network, no
credentials. The seed is anchored to a fixed ``now`` here, so the
expected 24h / 2h / skip split is exact, not time-of-day dependent.
Run:  python -m pytest tests/test_seed.py -v
"""

import json
from datetime import datetime, timedelta, timezone

import main
import reminders
import seed

NOW = datetime(2026, 12, 12, 9, 0, 0, tzinfo=timezone.utc)

# booking id -> (hours from NOW, expected decision)
# decision is "24h" / "2h" for a reminder, "skip: <reason>" for a
# listed skip, or "not listed: <why>" for a booking list_upcoming
# never returns.
EXPECTED = {
    "bk-seed-24h": (20, "24h"),
    "bk-seed-2h": (1, "2h"),
    "bk-seed-24h-edge": (24, "24h"),
    "bk-seed-2h-edge": (2, "2h"),
    "bk-seed-early": (30, "not listed: too early"),
    "bk-seed-cancelled": (5, "skip: cancelled"),
    "bk-seed-completed": (3, "skip: completed"),
    "bk-seed-past": (-1, "not listed: in the past"),
    "bk-seed-pending": (4, "skip: not-confirmed"),
    "bk-seed-nostart": (None, "not listed: missing start_time"),
}


def test_seed_has_ten_bookings_with_unique_ids():
    bookings = seed.seed_bookings(NOW)
    assert len(bookings) == 10
    ids = [booking["id"] for booking in bookings]
    assert len(set(ids)) == 10
    assert set(ids) == set(EXPECTED)


def test_seed_bookings_are_relative_to_now():
    bookings = {booking["id"]: booking for booking in seed.seed_bookings(NOW)}
    for booking_id, (hours, _decision) in EXPECTED.items():
        booking = bookings[booking_id]
        if hours is None:
            assert "start_time" not in booking
        else:
            assert reminders.parse_time(booking["start_time"]) == (
                NOW + timedelta(hours=hours)
            )


def test_seed_decisions_match_the_plan():
    _summary, decisions = seed.dry_run(NOW)
    got = {booking["id"]: decision for booking, decision in decisions}
    for booking_id, (_hours, expected) in EXPECTED.items():
        if expected in ("24h", "2h"):
            assert got[booking_id] == f"send {expected}", booking_id
        else:
            assert got[booking_id] == expected, booking_id


def test_seed_store_lists_seven_upcoming():
    store = main.InMemoryStore()
    assert seed.seed_store(store, NOW) == 10
    ids = {booking["id"] for booking in store.list_upcoming(NOW)}
    # 30h out, in the past, and missing start_time never list.
    assert ids == {
        "bk-seed-24h",
        "bk-seed-2h",
        "bk-seed-24h-edge",
        "bk-seed-2h-edge",
        "bk-seed-cancelled",
        "bk-seed-completed",
        "bk-seed-pending",
    }


def test_seed_data_is_complete_and_realistic():
    for booking in seed.seed_bookings(NOW):
        assert booking["patient_name"].strip()
        assert booking["service"].strip()
        assert booking["status"] in {
            "confirmed",
            "cancelled",
            "completed",
            "pending",
        }
        # Fictional contact details, in the shape the sender (day 3)
        # will need: an email and an Australian mobile.
        assert booking["contact"].endswith("@example.com")
        assert booking["phone"].startswith("+61 400 100 0")


def test_write_seed_file_round_trips_json(tmp_path):
    path = tmp_path / "seed_bookings.json"
    assert seed.write_seed_file(str(path), NOW) == 10
    with open(path, encoding="utf-8") as handle:
        loaded = json.load(handle)
    assert [booking["id"] for booking in loaded] == [
        booking["id"] for booking in seed.seed_bookings(NOW)
    ]
    # Every value is a plain string, so the file needs no date parsing
    # on the way back in.
    for booking in loaded:
        assert all(isinstance(value, str) for value in booking.values())


def test_dry_run_prints_every_booking_and_totals(capsys):
    summary = seed.print_dry_run(NOW)
    assert summary == {
        "sent": 4,
        "skipped": 3,
        "errors": 0,
        "skip_reasons": {
            "cancelled": 1,
            "completed": 1,
            "not-confirmed": 1,
        },
    }
    out = capsys.readouterr().out
    for booking_id in EXPECTED:
        assert booking_id in out
    assert "would send 4, skip 3, errors 0" in out


def test_seed_is_deterministic_for_a_fixed_now():
    assert seed.seed_bookings(NOW) == seed.seed_bookings(NOW)


def test_seed_cli_writes_file_and_reports_count(tmp_path, capsys):
    path = tmp_path / "seed_bookings.json"
    assert seed.main(["--now", "2026-12-12T09:00:00Z", "--out", str(path)]) == 0
    assert json.loads(path.read_text(encoding="utf-8"))[0]["id"] == "bk-seed-24h"
    assert "wrote 10 seed bookings" in capsys.readouterr().out
