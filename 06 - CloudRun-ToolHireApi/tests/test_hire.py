"""Pure-rule tests: validation, deterministic ids, derived status."""

import os
import sys
from datetime import datetime, timedelta, timezone

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from hire import (  # noqa: E402
    ValidationError,
    build_hire,
    build_tool,
    hire_view,
    late_days,
    validate_hire,
    validate_tool,
    with_status,
)

NOW = datetime(2026, 12, 26, 9, 0, tzinfo=timezone.utc)


def make_tool(**overrides):
    fields = validate_tool({"name": "Cordless Drill", "category": "Power tools",
                            "daily_rate_cents": 500, "deposit_cents": 5000, **overrides})
    return build_tool(fields, NOW)


def make_hire(tool_id="drill-1", due_days=3, member="Sam"):
    fields = validate_hire(
        {"tool_id": tool_id, "member_name": member,
         "due_at": (NOW + timedelta(days=due_days)).isoformat()}, NOW)
    return build_hire(fields, NOW)


def test_tool_id_deterministic_and_defaults():
    a, b = make_tool(), make_tool()
    assert a["id"] == b["id"] and a["id"].startswith("cordless-drill-")
    bare = build_tool(validate_tool({"name": "Ladder", "category": "Access"}), NOW)
    assert bare["daily_rate_cents"] == 0 and bare["deposit_cents"] == 0


@pytest.mark.parametrize("body", [
    {}, {"name": "Drill"}, {"name": " ", "category": "Power"},
    {"name": "Drill", "category": "Power", "daily_rate_cents": -1},
    {"name": "Drill", "category": "Power", "daily_rate_cents": 5.5},
    {"name": "Drill", "category": "Power", "deposit_cents": True},
    "not a dict",
])
def test_validate_tool_rejects(body):
    with pytest.raises(ValidationError):
        validate_tool(body)


@pytest.mark.parametrize("due", [
    None, "next Friday", "2026-12-29T09:00:00",  # no timezone
    (NOW - timedelta(hours=1)).isoformat(),      # past
    (NOW + timedelta(days=29)).isoformat(),      # beyond max hire
])
def test_validate_hire_rejects_bad_due(due):
    with pytest.raises(ValidationError):
        validate_hire({"tool_id": "t", "member_name": "Sam", "due_at": due}, NOW)


def test_hire_id_deterministic_per_member_and_due():
    assert make_hire()["id"] == make_hire()["id"]
    assert make_hire(member="Jo")["id"] != make_hire()["id"]


def test_status_derived_from_hires_not_stored():
    tool = make_tool()
    assert with_status(tool, [], NOW)["status"] == "available"
    hire = make_hire(tool_id=tool["id"])
    view = with_status(tool, [hire], NOW)
    assert view["status"] == "on_hire" and view["overdue"] is False
    assert view["current_hire_id"] == hire["id"]
    later = NOW + timedelta(days=4)
    assert with_status(tool, [hire], later)["overdue"] is True
    returned = {**hire, "returned_at": NOW.isoformat()}
    assert with_status(tool, [returned], later)["status"] == "available"


def test_late_days_counts_started_days():
    hire = make_hire(due_days=2)
    due = NOW + timedelta(days=2)
    assert late_days(hire, due) == 0
    assert late_days(hire, due + timedelta(hours=1)) == 1
    assert late_days(hire, due + timedelta(days=2)) == 2


def test_hire_view_late_fee_uses_tool_rate():
    tool = make_tool()
    hire = make_hire(tool_id=tool["id"], due_days=2)
    view = hire_view(hire, tool, NOW + timedelta(days=5))
    assert view["status"] == "overdue"
    assert view["late_days"] == 3 and view["late_fee_cents"] == 1500
    on_time = hire_view({**hire, "returned_at": NOW.isoformat()}, tool, NOW)
    assert on_time["status"] == "returned" and on_time["late_fee_cents"] == 0


# --- day 2: reservations -------------------------------------------------

from hire import (  # noqa: E402
    build_reservation,
    reservation_conflict,
    reservation_view,
    validate_reservation,
    windows_overlap,
)


def make_reservation(tool_id="drill-1", start_days=5, end_days=7, member="Jo"):
    fields = validate_reservation(
        {"tool_id": tool_id, "member_name": member,
         "starts_at": (NOW + timedelta(days=start_days)).isoformat(),
         "ends_at": (NOW + timedelta(days=end_days)).isoformat()}, NOW)
    return build_reservation(fields, NOW)


@pytest.mark.parametrize("start,end", [
    (5, 5), (7, 5), (-3, -1), (91, 92), (5, 34),  # empty/backwards/past/lead/length
])
def test_validate_reservation_rejects_bad_windows(start, end):
    with pytest.raises(ValidationError):
        validate_reservation(
            {"tool_id": "t", "member_name": "Jo",
             "starts_at": (NOW + timedelta(days=start)).isoformat(),
             "ends_at": (NOW + timedelta(days=end)).isoformat()}, NOW)


def test_reservation_id_deterministic():
    assert make_reservation()["id"] == make_reservation()["id"]
    assert make_reservation(member="Sam")["id"] != make_reservation()["id"]


def test_half_open_windows_allow_back_to_back():
    t = NOW
    assert windows_overlap(t, t + timedelta(days=2),
                           t + timedelta(days=2), t + timedelta(days=4)) is False
    assert windows_overlap(t, t + timedelta(days=2),
                           t + timedelta(days=1), t + timedelta(days=3)) is True


def test_conflict_against_reservation_and_cancelled_ignored():
    res = make_reservation()
    start, end = NOW + timedelta(days=6), NOW + timedelta(days=8)
    hit = reservation_conflict("drill-1", start, end, [], [res], NOW)
    assert hit["kind"] == "reservation" and hit["member_name"] == "Jo"
    cancelled = {**res, "cancelled_at": NOW.isoformat()}
    assert reservation_conflict("drill-1", start, end, [], [cancelled], NOW) is None
    # Adjacent window right after is free.
    assert reservation_conflict(
        "drill-1", NOW + timedelta(days=7), NOW + timedelta(days=9),
        [], [res], NOW) is None


def test_conflict_against_hire_uses_due_then_overdue_blocks_all():
    hire = make_hire(due_days=3)  # out now, due NOW+3
    # Window starting at the due instant: fine, tool should be back.
    assert reservation_conflict(
        "drill-1", NOW + timedelta(days=3), NOW + timedelta(days=5),
        [hire], [], NOW) is None
    # Window overlapping the hire: blocked.
    assert reservation_conflict(
        "drill-1", NOW + timedelta(days=2), NOW + timedelta(days=5),
        [hire], [], NOW)["kind"] == "hire"
    # Same hire, still unreturned a day after its due date: now a
    # later window is blocked too, because the return is unknown.
    assert reservation_conflict(
        "drill-1", NOW + timedelta(days=10), NOW + timedelta(days=12),
        [hire], [], NOW + timedelta(days=4))["kind"] == "hire"
    returned = {**hire, "returned_at": NOW.isoformat()}
    assert reservation_conflict(
        "drill-1", NOW + timedelta(days=10), NOW + timedelta(days=12),
        [returned], [], NOW + timedelta(days=4)) is None


def test_reservation_status_derived():
    res = make_reservation()
    assert reservation_view(res, NOW)["status"] == "upcoming"
    assert reservation_view(res, NOW + timedelta(days=6))["status"] == "current"
    assert reservation_view(res, NOW + timedelta(days=7))["status"] == "expired"
    cancelled = {**res, "cancelled_at": NOW.isoformat()}
    assert reservation_view(cancelled, NOW)["status"] == "cancelled"
    fulfilled = {**res, "fulfilled_at": NOW.isoformat()}
    assert reservation_view(fulfilled, NOW)["status"] == "fulfilled"


def test_tool_view_shows_next_reservation():
    tool = make_tool()
    res = make_reservation(tool_id=tool["id"])
    view = with_status(tool, [], NOW, [res])
    assert view["status"] == "available"
    assert view["next_reservation_id"] == res["id"]
    assert view["next_reservation_at"] == res["starts_at"]
