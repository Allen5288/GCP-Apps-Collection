"""Tests for the poison-file quarantine helpers — no GCP, no network.

Only stdlib is involved: keys and JSON in, keys and JSON out.
"""

import json
from datetime import datetime

import pytest

from quarantine import (
    QUARANTINE_PREFIX,
    build_report,
    is_quarantined,
    quarantine_key,
    report_json,
    report_key,
)


def _event(**overrides):
    event = {
        "bucket": "cafe-uploads",
        "name": "uploads/menu.jpg",
        "content_type": "image/jpeg",
        "size": 12345,
    }
    event.update(overrides)
    return event


# --- is_quarantined -------------------------------------------------

def test_quarantine_prefix():
    assert QUARANTINE_PREFIX == "quarantine/"


def test_quarantined_names_detected():
    assert is_quarantined("quarantine/menu.jpg")
    assert is_quarantined("quarantine/menu.jpg.report.json")
    assert is_quarantined("quarantine")


def test_ordinary_names_not_quarantined():
    assert not is_quarantined("uploads/menu.jpg")
    assert not is_quarantined("thumbs/128/menu.jpg")
    assert not is_quarantined("menu.jpg")


# --- quarantine_key / report_key ------------------------------------

def test_quarantine_key_naming():
    assert quarantine_key("menu.jpg") == "quarantine/menu.jpg"
    assert quarantine_key("uploads/cafe/menu.jpg") == "quarantine/menu.jpg"
    assert quarantine_key("a/b/c/photo.png") == "quarantine/photo.png"


def test_report_key_sits_next_to_quarantined_copy():
    assert report_key("uploads/cafe/menu.jpg") == (
        "quarantine/menu.jpg.report.json"
    )
    assert report_key("menu.jpg") == "quarantine/menu.jpg.report.json"


def test_quarantine_key_refuses_thumbnail_source():
    with pytest.raises(ValueError, match="thumbnail"):
        quarantine_key("thumbs/128/menu.jpg")


def test_quarantine_key_refuses_already_quarantined_source():
    with pytest.raises(ValueError, match="already-quarantined"):
        quarantine_key("quarantine/menu.jpg")


def test_report_key_refuses_already_quarantined_source():
    with pytest.raises(ValueError, match="already-quarantined"):
        report_key("quarantine/menu.jpg")


# --- build_report / report_json --------------------------------------

def test_build_report_carries_source_reason_and_keys():
    report = build_report(
        _event(), "unreadable-image", "not a readable image", "quarantine/menu.jpg"
    )
    assert report["source"] == "uploads/menu.jpg"
    assert report["bucket"] == "cafe-uploads"
    assert report["content_type"] == "image/jpeg"
    assert report["size"] == 12345
    assert report["reason"] == "unreadable-image"
    assert report["detail"] == "not a readable image"
    assert report["quarantine_key"] == "quarantine/menu.jpg"
    assert report["report_key"] == "quarantine/menu.jpg.report.json"
    assert "re-upload a readable image" in report["action"]


def test_build_report_timestamp_is_utc_iso8601():
    report = build_report(
        _event(), "unreadable-image", "bad bytes", "quarantine/menu.jpg"
    )
    parsed = datetime.fromisoformat(report["quarantined_at"])
    assert parsed.tzinfo is not None


def test_report_json_round_trips():
    report = build_report(
        _event(), "unreadable-image", "bad bytes", "quarantine/menu.jpg"
    )
    text = report_json(report)
    assert json.loads(text) == report
    assert '"reason": "unreadable-image"' in text
