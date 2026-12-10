"""Tests for the booking-reminder rules (reminders.py).

Stdlib only — no GCP imports, no network, no credentials.
Run:  python -m pytest tests/test_reminders.py -v
"""

from datetime import datetime, timedelta, timezone

import pytest

import reminders


NOW = datetime(2026, 12, 11, 9, 0, 0, tzinfo=timezone.utc)


def booking(**overrides):
    data = {
        "id": "bk-001",
        "patient_name": "Mia Chen",
        "contact": "mia@example.com",
        "service": "Physio — initial consult",
        "start_time": (NOW + timedelta(hours=20)).isoformat(),
        "status": "confirmed",
    }
    data.update(overrides)
    return data


# --- parse_time ---


def test_parse_time_z_suffix():
    assert reminders.parse_time("2026-12-12T09:00:00Z") == datetime(
        2026, 12, 12, 9, 0, 0, tzinfo=timezone.utc
    )


def test_parse_time_with_offset_converts_to_utc():
    # 20:00 in Sydney (+11:00) is 09:00 UTC.
    assert reminders.parse_time("2026-12-12T20:00:00+11:00") == datetime(
        2026, 12, 12, 9, 0, 0, tzinfo=timezone.utc
    )


def test_parse_time_naive_assumed_utc():
    assert reminders.parse_time("2026-12-12T09:00:00") == datetime(
        2026, 12, 12, 9, 0, 0, tzinfo=timezone.utc
    )


def test_parse_time_rejects_garbage():
    with pytest.raises(ValueError):
        reminders.parse_time("tomorrow morning")


def test_parse_time_rejects_empty():
    with pytest.raises(ValueError):
        reminders.parse_time("")


def test_parse_time_rejects_non_string():
    with pytest.raises(ValueError):
        reminders.parse_time(20261212)


# --- reminder_key ---


def test_reminder_key_format():
    assert reminders.reminder_key("bk-001", "24h") == "bk-001__24h"
    assert reminders.reminder_key("bk-001", "2h") == "bk-001__2h"


def test_reminder_key_rejects_slash_in_id():
    with pytest.raises(ValueError):
        reminders.reminder_key("a/b", "24h")


def test_reminder_key_rejects_unknown_window():
    with pytest.raises(ValueError):
        reminders.reminder_key("bk-001", "1h")


def test_reminder_key_rejects_empty_id():
    with pytest.raises(ValueError):
        reminders.reminder_key("", "24h")


# --- reminder_due ---


def test_due_24h_when_20_hours_away():
    assert reminders.reminder_due(booking(), NOW) == "24h"


def test_due_2h_when_90_minutes_away():
    assert (
        reminders.reminder_due(
            booking(start_time=(NOW + timedelta(minutes=90)).isoformat()), NOW
        )
        == "2h"
    )


def test_smallest_window_wins_when_both_apply():
    # 90 minutes away is inside both windows — the 2h reminder is
    # the truthful one, so it wins; the patient gets one message.
    assert (
        reminders.reminder_due(
            booking(start_time=(NOW + timedelta(minutes=90)).isoformat()), NOW
        )
        == "2h"
    )


def test_due_at_exact_24h_boundary():
    assert (
        reminders.reminder_due(
            booking(start_time=(NOW + timedelta(hours=24)).isoformat()), NOW
        )
        == "24h"
    )


def test_due_at_exact_2h_boundary():
    assert (
        reminders.reminder_due(
            booking(start_time=(NOW + timedelta(hours=2)).isoformat()), NOW
        )
        == "2h"
    )


def test_not_due_when_25_hours_away():
    assert (
        reminders.reminder_due(
            booking(start_time=(NOW + timedelta(hours=25)).isoformat()), NOW
        )
        is None
    )


def test_not_due_when_starting_now():
    assert (
        reminders.reminder_due(booking(start_time=NOW.isoformat()), NOW) is None
    )


def test_not_due_when_in_the_past():
    assert (
        reminders.reminder_due(
            booking(start_time=(NOW - timedelta(minutes=5)).isoformat()), NOW
        )
        is None
    )


def test_due_with_naive_now():
    naive_now = datetime(2026, 12, 11, 9, 0, 0)
    assert reminders.reminder_due(booking(), naive_now) == "24h"


# --- should_remind ---


def test_should_remind_confirmed_and_due():
    ok, window, reason = reminders.should_remind(booking(), NOW, set())
    assert (ok, window, reason) == (True, "24h", "")


def test_skip_cancelled():
    ok, window, reason = reminders.should_remind(
        booking(status="cancelled"), NOW, set()
    )
    assert (ok, reason) == (False, "cancelled")


def test_skip_completed():
    ok, window, reason = reminders.should_remind(
        booking(status="completed"), NOW, set()
    )
    assert (ok, reason) == (False, "completed")


def test_skip_other_status():
    ok, window, reason = reminders.should_remind(
        booking(status="tentative"), NOW, set()
    )
    assert (ok, reason) == (False, "not-confirmed")


def test_skip_too_early():
    ok, window, reason = reminders.should_remind(
        booking(start_time=(NOW + timedelta(hours=30)).isoformat()), NOW, set()
    )
    assert (ok, reason) == (False, "too-early")


def test_skip_in_the_past():
    ok, window, reason = reminders.should_remind(
        booking(start_time=(NOW - timedelta(hours=1)).isoformat()), NOW, set()
    )
    assert (ok, reason) == (False, "in-the-past")


def test_skip_already_sent():
    ok, window, reason = reminders.should_remind(
        booking(), NOW, {"bk-001__24h"}
    )
    assert (ok, reason) == (False, "already-sent")


def test_other_window_sent_does_not_block():
    # The 2h reminder already went out, the 24h one is a different
    # key — but this booking is 20h away so only 24h is due anyway.
    ok, window, _ = reminders.should_remind(booking(), NOW, {"bk-001__2h"})
    assert (ok, window) == (True, "24h")


def test_skip_missing_id():
    data = booking()
    del data["id"]
    ok, window, reason = reminders.should_remind(data, NOW, set())
    assert (ok, reason) == (False, "missing-id")


def test_skip_missing_start_time():
    data = booking()
    del data["start_time"]
    ok, window, reason = reminders.should_remind(data, NOW, set())
    assert (ok, reason) == (False, "missing-start_time")


def test_skip_bad_start_time():
    ok, window, reason = reminders.should_remind(
        booking(start_time="not a time"), NOW, set()
    )
    assert (ok, reason) == (False, "bad-start_time")


# --- build_reminder ---


def test_build_reminder_fields():
    reminder = reminders.build_reminder(booking(), "24h", NOW)
    assert reminder["reminder_key"] == "bk-001__24h"
    assert reminder["booking_id"] == "bk-001"
    assert reminder["window"] == "24h"
    assert reminder["patient_name"] == "Mia Chen"
    assert reminder["start_time"] == booking()["start_time"]
    assert reminder["status"] == "pending"
    assert reminder["created_at"] == "2026-12-11T09:00:00Z"


def test_build_reminder_rejects_unknown_window():
    with pytest.raises(ValueError):
        reminders.build_reminder(booking(), "1h", NOW)
