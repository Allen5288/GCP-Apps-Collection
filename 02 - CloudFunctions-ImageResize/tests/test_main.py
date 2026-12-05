"""Tests for the resize_image handler — no GCP credentials, no network.

A small stub stands in for the CloudEvent the Functions Framework
would hand the function: only ``.data`` matters, so that is all
the stub carries.
"""

import logging

import pytest

from main import resize_image


class FakeCloudEvent:
    def __init__(self, data):
        self.data = data


def _due_event():
    return FakeCloudEvent(
        {
            "bucket": "cafe-uploads",
            "name": "uploads/menu.jpg",
            "contentType": "image/jpeg",
            "size": "12345",
        }
    )


def test_non_image_event_returns_without_error(caplog):
    with caplog.at_level(logging.INFO):
        resize_image(
            FakeCloudEvent(
                {
                    "bucket": "cafe-uploads",
                    "name": "uploads/menu.pdf",
                    "contentType": "application/pdf",
                    "size": "999",
                }
            )
        )
    assert "not-an-image" in caplog.text


def test_malformed_event_returns_without_error(caplog):
    with caplog.at_level(logging.INFO):
        resize_image(FakeCloudEvent(None))
    assert "malformed-event" in caplog.text


def test_missing_name_event_returns_without_error(caplog):
    with caplog.at_level(logging.INFO):
        resize_image(
            FakeCloudEvent({"bucket": "cafe-uploads", "size": "10"})
        )
    assert "malformed-event" in caplog.text


def test_thumbnail_event_returns_without_error(caplog):
    with caplog.at_level(logging.INFO):
        resize_image(
            FakeCloudEvent(
                {
                    "bucket": "cafe-uploads",
                    "name": "thumbs/128/menu.jpg",
                    "contentType": "image/jpeg",
                    "size": "1234",
                }
            )
        )
    assert "already-a-thumbnail" in caplog.text


def test_empty_file_event_returns_without_error(caplog):
    with caplog.at_level(logging.INFO):
        resize_image(
            FakeCloudEvent(
                {
                    "bucket": "cafe-uploads",
                    "name": "uploads/empty.jpg",
                    "contentType": "image/jpeg",
                    "size": "0",
                }
            )
        )
    assert "empty-file" in caplog.text


def test_due_image_event_logs_would_resize(caplog):
    with caplog.at_level(logging.INFO):
        resize_image(_due_event())
    assert "would resize" in caplog.text
    assert "uploads/menu.jpg" in caplog.text
    assert "thumbs/128/menu.jpg" in caplog.text
    assert "thumbs/256/menu.jpg" in caplog.text
    assert "thumbs/512/menu.jpg" in caplog.text


def test_due_image_event_does_not_touch_storage(monkeypatch):
    # Commit 1 must not import google.cloud.storage at all: the
    # resize path does not exist yet. If a future commit adds the
    # import, this test fails loudly instead of silently needing
    # credentials.
    import sys

    assert "google.cloud.storage" not in sys.modules
    resize_image(_due_event())
    assert "google.cloud.storage" not in sys.modules
