"""Tests for the resize_image handler — no GCP credentials, no network.

A small stub stands in for the CloudEvent the Functions Framework
would hand the function: only ``.data`` matters, so that is all
the stub carries. Storage is the ``LocalStorage`` fake rooted in a
pytest ``tmp_path`` — the handler's real download → resize →
upload flow runs end to end against the filesystem, never GCS.
"""

import io
import logging

import pytest
from PIL import Image

from main import GcsStorage, LocalStorage, resize_image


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


def _make_jpeg(width=800, height=400):
    image = Image.new("RGB", (width, height), (200, 30, 40))
    out = io.BytesIO()
    image.save(out, format="JPEG")
    return out.getvalue()


def _make_png(width=400, height=300):
    image = Image.new("RGB", (width, height), (30, 120, 200))
    out = io.BytesIO()
    image.save(out, format="PNG")
    return out.getvalue()


def _seed(storage, data=None):
    storage.upload(
        "cafe-uploads", "uploads/menu.jpg", data or _make_jpeg(), "image/jpeg"
    )


def _thumb_size(storage, key):
    data = storage.download("cafe-uploads", key)
    with Image.open(io.BytesIO(data)) as image:
        return image.size, image.format


# --- skipped events: logged, never an exception -------------------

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


def test_skipped_event_returns_none_and_touches_nothing(tmp_path):
    storage = LocalStorage(tmp_path)
    result = resize_image(
        FakeCloudEvent(
            {
                "bucket": "cafe-uploads",
                "name": "uploads/menu.pdf",
                "contentType": "application/pdf",
                "size": "999",
            }
        ),
        storage=storage,
    )
    assert result is None
    assert list(tmp_path.rglob("*")) == []


# --- the download -> resize -> upload flow ------------------------

def test_due_image_event_uploads_three_thumbnails(tmp_path):
    storage = LocalStorage(tmp_path)
    _seed(storage)
    result = resize_image(_due_event(), storage=storage)
    assert result["source"] == "uploads/menu.jpg"
    assert result["bucket"] == "cafe-uploads"
    assert [t["key"] for t in result["thumbnails"]] == [
        "thumbs/128/menu.jpg",
        "thumbs/256/menu.jpg",
        "thumbs/512/menu.jpg",
    ]
    # 800x400 source: long edge scales, short edge follows.
    assert [t["size"] for t in result["thumbnails"]] == [
        (128, 64),
        (256, 128),
        (512, 256),
    ]
    assert all(t["format"] == "jpeg" for t in result["thumbnails"])
    assert _thumb_size(storage, "thumbs/128/menu.jpg") == ((128, 64), "JPEG")
    assert _thumb_size(storage, "thumbs/256/menu.jpg") == ((256, 128), "JPEG")
    assert _thumb_size(storage, "thumbs/512/menu.jpg") == ((512, 256), "JPEG")


def test_due_png_event_uploads_png_thumbnails(tmp_path):
    storage = LocalStorage(tmp_path)
    storage.upload("cafe-uploads", "uploads/menu.jpg", _make_png(), "image/png")
    result = resize_image(_due_event(), storage=storage)
    assert all(t["format"] == "png" for t in result["thumbnails"])
    size, fmt = _thumb_size(storage, "thumbs/128/menu.jpg")
    assert (size, fmt) == ((128, 96), "PNG")


def test_non_image_bytes_logged_and_no_thumbnails(tmp_path, caplog):
    storage = LocalStorage(tmp_path)
    _seed(storage, data=b"definitely not an image")
    with caplog.at_level(logging.ERROR):
        result = resize_image(_due_event(), storage=storage)
    assert result is None
    assert "cannot resize" in caplog.text
    assert not (tmp_path / "cafe-uploads" / "thumbs").exists()


def test_missing_source_blob_logged_and_no_crash(tmp_path, caplog):
    storage = LocalStorage(tmp_path)
    with caplog.at_level(logging.ERROR):
        result = resize_image(_due_event(), storage=storage)
    assert result is None
    assert "download failed" in caplog.text


def test_default_storage_uses_local_root_env_var(tmp_path, monkeypatch):
    monkeypatch.setenv("IMAGE_RESIZE_LOCAL_ROOT", str(tmp_path))
    storage = LocalStorage(tmp_path)
    _seed(storage)
    # No storage passed in: the env var picks LocalStorage.
    result = resize_image(_due_event())
    assert result is not None
    assert len(result["thumbnails"]) == 3
    assert (tmp_path / "cafe-uploads" / "thumbs" / "512" / "menu.jpg").exists()


def test_due_image_event_logs_each_thumbnail(caplog, tmp_path):
    storage = LocalStorage(tmp_path)
    _seed(storage)
    with caplog.at_level(logging.INFO):
        resize_image(_due_event(), storage=storage)
    assert "wrote thumbs/128/menu.jpg (128x64, jpeg)" in caplog.text
    assert "wrote thumbs/256/menu.jpg (256x128, jpeg)" in caplog.text
    assert "wrote thumbs/512/menu.jpg (512x256, jpeg)" in caplog.text


# --- the storage seam ---------------------------------------------

def test_local_storage_round_trip_and_missing(tmp_path):
    storage = LocalStorage(tmp_path)
    storage.upload("bkt", "a/b.jpg", b"bytes", "image/jpeg")
    assert storage.download("bkt", "a/b.jpg") == b"bytes"
    with pytest.raises(FileNotFoundError):
        storage.download("bkt", "nope.jpg")


def test_local_storage_refuses_path_escape(tmp_path):
    storage = LocalStorage(tmp_path)
    with pytest.raises(ValueError, match="escapes storage root"):
        storage.upload("bkt", "../../escape.txt", b"x", "text/plain")


def test_gcs_storage_uses_injected_client():
    class FakeBlob:
        def __init__(self):
            self.data = None
            self.content_type = None

        def download_as_bytes(self):
            return self.data

        def upload_from_string(self, data, content_type=None):
            self.data = data
            self.content_type = content_type

    class FakeBucket:
        def __init__(self):
            self.blobs = {}

        def blob(self, name):
            return self.blobs.setdefault(name, FakeBlob())

    class FakeClient:
        def __init__(self):
            self.buckets = {}

        def bucket(self, name):
            return self.buckets.setdefault(name, FakeBucket())

    client = FakeClient()
    storage = GcsStorage(client=client)
    storage.upload("bkt", "a.jpg", b"img", "image/jpeg")
    assert storage.download("bkt", "a.jpg") == b"img"
    assert client.bucket("bkt").blob("a.jpg").content_type == "image/jpeg"


def test_importing_main_does_not_import_gcs():
    # Commit 1's guard, kept: importing main must not pull in
    # google.cloud.storage — the import is lazy inside GcsStorage.
    # No test in this module may call the handler without storage
    # (or the env var) or this fails loudly instead of silently
    # needing credentials.
    import sys

    assert "google.cloud.storage" not in sys.modules
