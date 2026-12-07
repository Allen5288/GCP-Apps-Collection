"""Tests for the pure resize rules — no GCP, no credentials, no network."""

import pytest

from resize import (
    IMAGE_CONTENT_TYPES,
    MAX_SOURCE_BYTES,
    TARGET_SIZES,
    output_key,
    parse_event,
    should_process,
)


def _event(**overrides):
    event = {
        "bucket": "cafe-uploads",
        "name": "uploads/menu.jpg",
        "content_type": "image/jpeg",
        "size": 1_000_000,
    }
    event.update(overrides)
    return event


# --- target sizes -------------------------------------------------

def test_all_three_target_sizes_exist():
    assert TARGET_SIZES == (128, 256, 512)


# --- output_key ---------------------------------------------------

def test_output_key_naming():
    assert output_key("menu.jpg", 128) == "thumbs/128/menu.jpg"
    assert output_key("menu.jpg", 256) == "thumbs/256/menu.jpg"
    assert output_key("menu.jpg", 512) == "thumbs/512/menu.jpg"


def test_output_key_flattens_nested_source_paths():
    assert output_key("uploads/cafe/menu.jpg", 128) == "thumbs/128/menu.jpg"
    assert output_key("a/b/c/photo.png", 512) == "thumbs/512/photo.png"


def test_output_key_rejects_thumbnail_source():
    with pytest.raises(ValueError):
        output_key("thumbs/128/menu.jpg", 256)


# --- parse_event --------------------------------------------------

def test_parse_event_happy_path():
    parsed = parse_event(
        {
            "bucket": "cafe-uploads",
            "name": "uploads/menu.jpg",
            "contentType": "image/jpeg",
            "size": "12345",  # GCS sends size as a string
        }
    )
    assert parsed == {
        "bucket": "cafe-uploads",
        "name": "uploads/menu.jpg",
        "content_type": "image/jpeg",
        "size": 12345,
    }


def test_parse_event_missing_content_type_is_not_malformed():
    parsed = parse_event(
        {"bucket": "b", "name": "f.jpg", "size": 100}
    )
    assert parsed is not None
    assert parsed["content_type"] is None


@pytest.mark.parametrize("data", [None, "not-a-dict", 42, ["x"]])
def test_parse_event_non_dict_is_malformed(data):
    assert parse_event(data) is None


def test_parse_event_missing_name_is_malformed():
    assert parse_event({"bucket": "b", "size": 100}) is None


def test_parse_event_missing_bucket_is_malformed():
    assert parse_event({"name": "f.jpg", "size": 100}) is None


def test_parse_event_unparseable_size_is_malformed():
    assert parse_event(
        {"bucket": "b", "name": "f.jpg", "size": "big"}
    ) is None


# --- should_process -----------------------------------------------

def test_due_image_is_processed():
    assert should_process(_event()) == (True, "")


@pytest.mark.parametrize("content_type", sorted(IMAGE_CONTENT_TYPES))
def test_each_image_content_type_is_processed(content_type):
    assert should_process(_event(content_type=content_type)) == (True, "")


def test_non_image_content_type_skipped():
    assert should_process(_event(content_type="application/pdf")) == (
        False,
        "not-an-image",
    )


def test_missing_content_type_skipped():
    assert should_process(_event(content_type=None)) == (
        False,
        "not-an-image",
    )


def test_thumbnail_source_rejected():
    assert should_process(_event(name="thumbs/128/menu.jpg")) == (
        False,
        "already-a-thumbnail",
    )


def test_quarantined_source_rejected():
    # Commit 3: the quarantined copy is a valid image, so without
    # this check its own upload would re-trigger the function and
    # re-quarantine itself forever.
    assert should_process(_event(name="quarantine/menu.jpg")) == (
        False,
        "already-quarantined",
    )


def test_quarantine_checked_before_content_type():
    # The report object is JSON, but it is quarantined first and
    # foremost — the prefix check runs before the content-type one.
    assert should_process(
        _event(
            name="quarantine/menu.jpg.report.json",
            content_type="application/json",
        )
    ) == (
        False,
        "already-quarantined",
    )


def test_empty_file_skipped():
    assert should_process(_event(size=0)) == (False, "empty-file")


def test_oversize_file_skipped():
    assert should_process(_event(size=MAX_SOURCE_BYTES + 1)) == (
        False,
        "source-too-large",
    )


def test_exactly_max_size_is_allowed():
    assert should_process(_event(size=MAX_SOURCE_BYTES)) == (True, "")


def test_malformed_event_not_processed():
    assert should_process(None) == (False, "malformed-event")
