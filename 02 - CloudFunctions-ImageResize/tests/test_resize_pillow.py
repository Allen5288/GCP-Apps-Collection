"""Tests for resize_image_bytes — Pillow in, bytes out, no I/O.

All test images are built in memory with Pillow, so the suite
needs no fixture files and no network. The point of each test is
a promise the feed depends on: the aspect ratio survives, a small
image is never blown up, a JPEG stays a JPEG, and bytes that are
not an image raise instead of producing a corrupt thumbnail.
"""

import io

import pytest
from PIL import Image

from resize import resize_image_bytes


def _make_image(width, height, fmt="JPEG", mode="RGB", color=(200, 30, 40),
                exif_orientation=None):
    """Build an image in memory and return its encoded bytes."""
    image = Image.new(mode, (width, height), color)
    out = io.BytesIO()
    kwargs = {}
    if exif_orientation is not None:
        exif = Image.Exif()
        exif[274] = exif_orientation  # 274 is the Orientation tag.
        kwargs["exif"] = exif
    image.save(out, format=fmt, **kwargs)
    return out.getvalue()


def _size_of(data):
    with Image.open(io.BytesIO(data)) as image:
        return image.size


def _format_of(data):
    with Image.open(io.BytesIO(data)) as image:
        return image.format


# --- aspect ratio + no upscale ------------------------------------

def test_jpeg_downscale_preserves_aspect_ratio():
    data, size, fmt = resize_image_bytes(_make_image(800, 400), 128, 128)
    assert size == (128, 64)
    assert _size_of(data) == (128, 64)
    assert fmt == "jpeg"


def test_tall_image_fits_max_height():
    data, size, fmt = resize_image_bytes(_make_image(400, 800), 128, 128)
    assert size == (64, 128)
    assert _size_of(data) == (64, 128)
    assert fmt == "jpeg"


def test_small_image_is_never_upscaled():
    data, size, fmt = resize_image_bytes(_make_image(64, 32), 512, 512)
    assert size == (64, 32)
    assert _size_of(data) == (64, 32)
    assert fmt == "jpeg"


def test_exact_size_image_unchanged():
    data, size, fmt = resize_image_bytes(_make_image(128, 128), 128, 128)
    assert size == (128, 128)
    assert fmt == "jpeg"


def test_non_square_max_box_uses_smaller_scale():
    # 800x400 into a 256x128 box: the width binds first.
    _, size, _ = resize_image_bytes(_make_image(800, 400), 256, 128)
    assert size == (256, 128)


# --- format handling ----------------------------------------------

def test_jpeg_stays_jpeg():
    data, _, fmt = resize_image_bytes(_make_image(400, 300), 128, 128)
    assert fmt == "jpeg"
    assert data[:2] == b"\xff\xd8"  # JPEG magic bytes
    assert _format_of(data) == "JPEG"


def test_png_stays_png():
    data, size, fmt = resize_image_bytes(
        _make_image(400, 300, fmt="PNG"), 128, 128
    )
    assert fmt == "png"
    assert data[:8] == b"\x89PNG\r\n\x1a\n"  # PNG magic bytes
    assert size == (128, 96)


def test_png_with_alpha_stays_png():
    data, _, fmt = resize_image_bytes(
        _make_image(400, 300, fmt="PNG", mode="RGBA",
                    color=(200, 30, 40, 128)),
        128,
        128,
    )
    assert fmt == "png"
    with Image.open(io.BytesIO(data)) as image:
        assert image.mode == "RGBA"


def test_webp_supported():
    data, size, fmt = resize_image_bytes(
        _make_image(400, 300, fmt="WEBP"), 128, 128
    )
    assert fmt == "webp"
    assert size == (128, 96)
    assert _format_of(data) == "WEBP"


def test_grayscale_jpeg_resizes():
    data, size, fmt = resize_image_bytes(
        _make_image(400, 300, mode="L", color=128), 128, 128
    )
    assert fmt == "jpeg"
    assert size == (128, 96)


# --- bad input ----------------------------------------------------

def test_non_image_bytes_raise_value_error():
    with pytest.raises(ValueError, match="not a readable image"):
        resize_image_bytes(b"this is not an image at all", 128, 128)


def test_empty_bytes_raise_value_error():
    with pytest.raises(ValueError, match="empty image bytes"):
        resize_image_bytes(b"", 128, 128)


def test_truncated_jpeg_raises_value_error():
    full = _make_image(400, 300)
    with pytest.raises(ValueError, match="not a readable image"):
        resize_image_bytes(full[: len(full) // 2], 128, 128)


def test_invalid_max_size_raises_value_error():
    with pytest.raises(ValueError, match="must be positive"):
        resize_image_bytes(_make_image(100, 100), 0, 128)


# --- EXIF orientation ---------------------------------------------

def test_exif_orientation_is_honoured():
    # 400x200 stored with orientation 6 (rotate 90 deg clockwise):
    # the real picture is 200x400, so the thumbnail is 64x128,
    # not 128x64. Without exif_transpose this test fails.
    data = _make_image(400, 200, exif_orientation=6)
    out_data, size, _ = resize_image_bytes(data, 128, 128)
    assert size == (64, 128)
    assert _size_of(out_data) == (64, 128)


# --- quality ------------------------------------------------------

def test_lower_quality_produces_smaller_jpeg():
    # Noise compresses badly, so the quality setting shows up
    # clearly in the byte count — a flat colour would not.
    noisy = Image.effect_noise((400, 300), 100).convert("RGB")
    out = io.BytesIO()
    noisy.save(out, format="JPEG", quality=95)
    source = out.getvalue()
    small, _, _ = resize_image_bytes(source, 256, 256, quality=10)
    large, _, _ = resize_image_bytes(source, 256, 256, quality=90)
    assert len(small) < len(large)
