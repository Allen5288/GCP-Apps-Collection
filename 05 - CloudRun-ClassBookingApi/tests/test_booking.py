import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from booking import (  # noqa: E402
    ValidationError,
    active_bookings,
    build_booking,
    build_class,
    spots_left,
    validate_booking,
    validate_class,
)

NOW = datetime(2026, 12, 21, 9, 0, tzinfo=timezone.utc)
CLASS = {"title": "Sunrise Yoga", "instructor": "Mia",
         "starts_at": "2026-12-22T07:00:00+11:00", "capacity": 2}


def test_validate_class_normalises_start_to_utc():
    cleaned = validate_class(CLASS, now=NOW)
    assert cleaned["starts_at"] == "2026-12-21T20:00:00+00:00"
    assert cleaned["duration_minutes"] == 60


@pytest.mark.parametrize("over", [
    {"capacity": 0}, {"capacity": 101}, {"capacity": True},
    {"capacity": "12"}, {"duration_minutes": 5},
    {"starts_at": "2026-12-20T07:00:00+11:00"},  # in the past
    {"starts_at": "2026-12-22T07:00:00"},  # no timezone
    {"title": " "}, {"instructor": ""},
])
def test_validate_class_rejects_bad_input(over):
    with pytest.raises(ValidationError):
        validate_class({**CLASS, **over}, now=NOW)


def test_spots_left_derives_from_active_bookings_only():
    doc = build_class(validate_class(CLASS, now=NOW), now=NOW)
    a = build_booking(doc, validate_booking({"name": "A", "email": "a@example.com"}), now=NOW)
    b = build_booking(doc, validate_booking({"name": "B", "email": "b@example.com"}), now=NOW + timedelta(minutes=5))
    assert spots_left(doc, [a, b]) == 0
    assert spots_left(doc, [a, {**b, "status": "cancelled"}]) == 1
    assert [x["email"] for x in active_bookings([b, a], doc["id"])] == [
        "a@example.com", "b@example.com"]


def test_booking_id_is_one_per_person_per_class():
    doc = build_class(validate_class(CLASS, now=NOW), now=NOW)
    one = build_booking(doc, {"name": "A", "email": "a@example.com"}, now=NOW)
    two = build_booking(doc, {"name": "Ann", "email": "a@example.com"}, now=NOW)
    assert one["id"] == two["id"]
