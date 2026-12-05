"""Pure rules for the image-resize case — no GCP imports, no I/O.

A Cloud Storage upload triggers a 2nd-gen function that writes three
thumbnails (128, 256, 512 px on the long edge) next to the original,
under ``thumbs/`` in the same bucket. This module decides *whether*
an upload should be resized and *where* each thumbnail goes. It
never downloads, resizes, or uploads anything — the Pillow resize +
GCS download/upload land in commit 2 (see ``main.py``).

Why the rules live here, not in the handler: every one of them is a
decision a bad file can trigger, and a bad file must be skipped with
a logged reason, not crash the function — a crash is retried, and a
retry of a file that will never resize is a loop. Keeping the rules
pure means they can be tested with no credentials, no bucket, and
no network (see ``tests/test_resize.py``).

Two guards against re-processing thumbnails. ``should_process``
rejects anything already under ``thumbs/`` before the handler does
any work, and ``output_key`` raises ``ValueError`` for a ``thumbs/``
source as well — so a direct caller that skips the check still
cannot write a thumbnail of a thumbnail. Both guards exist on
purpose: the first is the gate, the second is the defence in depth.
"""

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
    ``'not-an-image'``, ``'empty-file'``, ``'source-too-large'``.
    The order matters: a malformed event is checked first because
    nothing else can be decided about it, and a thumbnail is
    rejected before its content type is looked at — a thumbnail
    must never be re-processed whatever it is.
    """
    if event is None:
        return False, "malformed-event"
    if _is_thumbnail(event["name"]):
        return False, "already-a-thumbnail"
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
