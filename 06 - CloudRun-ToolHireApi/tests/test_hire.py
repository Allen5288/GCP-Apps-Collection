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
