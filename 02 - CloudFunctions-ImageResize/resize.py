"""Pure rules for the image-resize case — no GCP imports, no I/O.

A Cloud Storage upload triggers a 2nd-gen function that writes three
thumbnails (128, 256, 512 px on the long edge) next to the original,
under ``thumbs/`` in the same bucket. This module decides *whether*
an upload should be resized and *where* each thumbnail goes, and —
from commit 2 — *how* the resize itself is done
(``resize_image_bytes``, Pillow, no network). It never downloads or
uploads anything: the storage side lives in ``main.py`` behind the
``StorageClient`` seam, so the resize can be tested with bytes in and
bytes out and no bucket anywhere near it.

Why the rules live here, not in the handler: every one of them is a
decision a bad file can trigger, and a bad file must be skipped with
a logged reason, not crash the function — a crash is retried, and a
retry of a file that will never resize is a loop. Keeping the rules
pure means they can be tested with no credentials, no bucket, and
no network (see ``tests/test_resize.py`` and
``tests/test_resize_pillow.py``).

Two guards against re-processing thumbnails. ``should_process``
rejects anything already under ``thumbs/`` before the handler does
any work, and ``output_key`` raises ``ValueError`` for a ``thumbs/``
source as well — so a direct caller that skips the check still
cannot write a thumbnail of a thumbnail. Both guards exist on
purpose: the first is the gate, the second is the defence in depth.

The same shape guards the quarantine prefix from commit 3: a file
already under ``quarantine/`` is rejected as
``'already-quarantined'`` before its content type is looked at.
That matters because the quarantined copy *is* a valid image with
a valid content type — without this check its own upload would
trigger the function again and re-quarantine itself forever.
"""

import io
import warnings

from PIL import Image, ImageOps

from quarantine import is_quarantined

# Decompression-bomb guard: Pillow warns above this many pixels and
# raises DecompressionBombError above twice this. A tiny PNG can
# declare a huge canvas, so the cap is explicit rather than left to
# a Pillow default. Warnings are escalated to errors in resize.
MAX_IMAGE_PIXELS = 50_000_000
Image.MAX_IMAGE_PIXELS = MAX_IMAGE_PIXELS

# The three sizes every image gets, in pixels on the long edge.
TARGET_SIZES = (128, 256, 512)

# 10 MiB. A phone photo is typically 2–5 MiB; anything bigger is
# either a raw camera file or a mistake, and resizing it in a
# 256 MiB function is the slow path nobody asked for.
MAX_SOURCE_BYTES = 10 * 1024 * 1024

# Only these three are resized. A PDF, a video, or a file with no
# content type at all is not an image for this function — it is
# skipped, not failed, because the bucket holds other things too.
IMAGE_CONTENT_TYPES = {"image/jpeg", "image/png", "image/webp"}

# Thumbnails live under this prefix in the same bucket. Any source
# already under it is a thumbnail, not an original.
THUMBNAIL_PREFIX = "thumbs/"

# JPEG quality for thumbnails. 85 is the usual compromise: visibly
# clean at 128–512 px, and roughly a third of the bytes of
# quality 95 for a phone photo. PNG and WebP ignore it (PNG is
# lossless; WebP takes its own quality in the same call).
DEFAULT_JPEG_QUALITY = 85

# Pillow format (upper case, as ``Image.format`` reports it) ->
# content type for the thumbnail upload in ``main.py``.
FORMAT_CONTENT_TYPES = {"JPEG": "image/jpeg", "PNG": "image/png", "WEBP": "image/webp"}


def _coerce_size(value):
    """Return the size as an int, or None if it is not a number.

    GCS sends ``size`` as a string (``"12345"``) in the event data;
    local tests may pass an int. Anything else is malformed.
    """
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        try:
            return int(value)
        except ValueError:
            return None
    return None


def parse_event(data):
    """Pull the fields the rules need out of a GCS CloudEvent's data.

    Returns ``{"bucket", "name", "content_type", "size"}`` or ``None``
    for a malformed event: non-dict data, a missing ``name`` or
    ``bucket``, or a ``size`` that is not a number. A missing
    ``contentType`` is *not* malformed — the file may genuinely have
    none — it comes back as ``None`` and ``should_process`` skips it
    as not-an-image.
    """
    if not isinstance(data, dict):
        return None
    name = data.get("name")
    bucket = data.get("bucket")
    if not name or not bucket:
        return None
    size = _coerce_size(data.get("size"))
    if size is None:
        return None
    return {
        "bucket": bucket,
        "name": name,
        "content_type": data.get("contentType"),
        "size": size,
    }


def _is_thumbnail(name):
    return name.startswith(THUMBNAIL_PREFIX) or name == "thumbs"


def should_process(event):
    """Decide whether an upload should be resized.

    Returns ``(True, "")`` for a due image, or ``(False, reason)``
    with one of: ``'malformed-event'``, ``'already-a-thumbnail'``,
    ``'already-quarantined'``, ``'not-an-image'``, ``'empty-file'``,
    ``'source-too-large'``. The order matters: a malformed event is
    checked first because nothing else can be decided about it, and
    a thumbnail — or a quarantined file — is rejected before its
    content type is looked at, because neither must ever be
    re-processed whatever it is.
    """
    if event is None:
        return False, "malformed-event"
    if _is_thumbnail(event["name"]):
        return False, "already-a-thumbnail"
    if is_quarantined(event["name"]):
        return False, "already-quarantined"
    if event["content_type"] not in IMAGE_CONTENT_TYPES:
        return False, "not-an-image"
    if event["size"] == 0:
        return False, "empty-file"
    if event["size"] > MAX_SOURCE_BYTES:
        return False, "source-too-large"
    return True, ""


def output_key(source_key, size):
    """Where the thumbnail for ``source_key`` at ``size`` goes.

    ``thumbs/<size>/<basename>`` — the basename is the last path
    segment, so ``uploads/cafe/menu.jpg`` at 128 becomes
    ``thumbs/128/menu.jpg``. The folder structure is deliberately
    flattened: the feed reads ``thumbs/128/`` as a flat list, and
    nobody has to guess which subfolder a thumbnail landed in.

    Raises ``ValueError`` for a source already under ``thumbs/`` —
    see the module docstring; ``should_process`` rejects those
    first, this is the guard for a direct caller.
    """
    if _is_thumbnail(source_key):
        raise ValueError(
            f"refusing to thumbnail a thumbnail: {source_key!r}"
        )
    basename = source_key.rstrip("/").split("/")[-1]
    return f"{THUMBNAIL_PREFIX}{size}/{basename}"


def resize_image_bytes(data, max_width, max_height, quality=DEFAULT_JPEG_QUALITY):
    """Resize image bytes to fit inside ``max_width`` x ``max_height``.

    Returns ``(resized_bytes, (width, height), format)`` where
    ``format`` is lower case (``"jpeg"``, ``"png"`` or ``"webp"``).
    The aspect ratio is preserved and the image is never upscaled:
    a 64 px source asked for 512 px stays 64 px. JPEG output uses
    ``quality`` (default 85); PNG stays PNG (lossless, alpha kept);
    WebP stays WebP. EXIF orientation is honoured before sizing, so
    a phone photo stored sideways comes out the right way up.

    Raises ``ValueError`` for empty bytes, bytes that are not a
    readable image, a truncated image, an unsupported format
    (anything outside JPEG/PNG/WebP), or a non-positive max size.
    The handler treats that as a poison file: log it and quarantine
    it (commit 3), never crash the function.
    """
    if max_width <= 0 or max_height <= 0:
        raise ValueError(
            f"max size must be positive, got {max_width}x{max_height}"
        )
    if not data:
        raise ValueError("empty image bytes: nothing to resize")
    try:
        Image.MAX_IMAGE_PIXELS = MAX_IMAGE_PIXELS
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            image = Image.open(io.BytesIO(data))
            image.load()  # force the decode now, so a truncated file
            # raises here instead of halfway through the resize.
    except Exception as exc:
        raise ValueError(f"not a readable image: {exc}") from exc
    # Read the format before the transpose: exif_transpose returns
    # a new image and the format tag does not always survive it.
    image_format = (image.format or "").upper()
    if image_format not in FORMAT_CONTENT_TYPES:
        raise ValueError(f"unsupported image format: {image_format or 'unknown'}")
    image = ImageOps.exif_transpose(image)
    width, height = image.size
    scale = min(1.0, max_width / width, max_height / height)
    if scale < 1.0:
        new_size = (
            max(1, round(width * scale)),
            max(1, round(height * scale)),
        )
        image = image.resize(new_size, Image.LANCZOS)
    out = io.BytesIO()
    save_kwargs = {}
    if image_format in ("JPEG", "WEBP"):
        save_kwargs["quality"] = quality
    if image_format == "JPEG" and (
        image.mode in ("RGBA", "LA", "PA")
        or (image.mode == "P" and "transparency" in image.info)
    ):
        # JPEG has no alpha channel; drop it rather than failing.
        image = image.convert("RGB")
    image.save(out, format=image_format, **save_kwargs)
    return out.getvalue(), image.size, image_format.lower()
