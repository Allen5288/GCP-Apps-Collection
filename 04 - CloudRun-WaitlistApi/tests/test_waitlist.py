import sys
from datetime import date, datetime, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from waitlist import (  # noqa: E402
    ValidationError,
    build_entry,
    entry_id,
    position_of,
    queue_for,
    validate_join,
    with_positions,
)

TODAY = date(2026, 12, 16)
NOW = datetime(2026, 12, 16, 9, 0, tzinfo=timezone.utc)
GOOD = {"name": "Sam Lee", "email": "Sam@Example.com",
        "service": "physio", "preferred_date": "2026-12-20"}


def test_validate_join_cleans_input():
    cleaned = validate_join({**GOOD, "name": "  Sam Lee "}, today=TODAY)
    assert cleaned == {"name": "Sam Lee", "email": "sam@example.com",
                       "service": "physio", "preferred_date": "2026-12-20"}


@pytest.mark.parametrize("patch", [
    {"name": ""}, {"name": "x" * 81}, {"email": "not-an-email"},
    {"email": None}, {"service": "chiro"}, {"preferred_date": "20/12/2026"},
    {"preferred_date": "2026-12-15"}, {"preferred_date": None},
])
def test_validate_join_rejects_bad_input(patch):
    with pytest.raises(ValidationError):
        validate_join({**GOOD, **patch}, today=TODAY)


def test_validate_join_rejects_non_object():
    with pytest.raises(ValidationError):
        validate_join(["nope"], today=TODAY)


def test_entry_id_is_deterministic_and_scoped():
    cleaned = validate_join(GOOD, today=TODAY)
    assert entry_id(cleaned) == entry_id(dict(cleaned))
    other_day = {**cleaned, "preferred_date": "2026-12-21"}
    assert entry_id(other_day) != entry_id(cleaned)


def _entry(email, joined_hour, **over):
    cleaned = validate_join({**GOOD, "email": email, **over}, today=TODAY)
    return build_entry(cleaned, now=NOW.replace(hour=joined_hour))


def test_queue_is_fifo_and_positions_derive():
    a, b, c = _entry("a@example.com", 9), _entry("b@example.com", 10), _entry("c@example.com", 11)
    queue = with_positions(queue_for([c, a, b], "physio", "2026-12-20"))
    assert [e["email"] for e in queue] == ["a@example.com", "b@example.com", "c@example.com"]
    assert [e["position"] for e in queue] == [1, 2, 3]


def test_cancelled_and_other_queues_are_excluded():
    a = _entry("a@example.com", 9)
    b = {**_entry("b@example.com", 10), "status": "cancelled"}
    other = _entry("c@example.com", 8, service="massage")
    entries = [a, b, other]
    assert [e["id"] for e in queue_for(entries, "physio", "2026-12-20")] == [a["id"]]
    assert position_of(entries, a) == 1
    assert position_of(entries, b) is None
