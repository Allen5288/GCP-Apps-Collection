"""Image resize on GCP — Cloud Functions (2nd gen), GCS trigger.

An upload to the bucket triggers this function, which writes three
thumbnails (128, 256, 512 px) under ``thumbs/`` in the same bucket.
The social app / cafe uploads photos for feeds and lists; the feed
needs small images, and generating them by hand does not scale — so
the upload itself is the trigger, and the thumbnails appear without
anyone asking for them.

Commit 2 (this commit) is the real resize: the handler downloads
the original, resizes it with Pillow to ``resize.TARGET_SIZES``,
and uploads each thumbnail. The storage side is behind a small
seam — ``StorageClient`` with ``download`` / ``upload`` — so the
handler never imports ``google.cloud.storage`` at module level and
never needs credentials to be tested: ``LocalStorage`` is a
filesystem-backed fake (objects live at
``<root>/<bucket>/<blob>``) and is what the tests and local runs
use. ``GcsStorage`` is the real client, imported lazily inside its
constructor, and is what the deployed function uses (commit 4 wires
it up with the deploy script and IAM). Set the environment variable
``IMAGE_RESIZE_LOCAL_ROOT`` to point the default storage at a local
directory instead of GCS.

Deploy (commit 4 adds deploy.sh):
    gcloud functions deploy resize-image --gen2 --runtime python312 \\
        --trigger-bucket <bucket> --entry-point resize_image
"""

import logging
import os
from pathlib import Path

import functions_framework

import resize

logger = logging.getLogger(__name__)


class StorageClient:
    """The storage seam: what the handler needs from a bucket.

    Two methods, nothing else. ``download`` returns the object's
    bytes; ``upload`` stores ``data`` under ``blob`` with the given
    content type. Any implementation that honours those two is a
    valid backend — GCS in production, the local filesystem in
    tests. Keeping the handler to this interface is what lets the
    whole download → resize → upload flow be tested with no
    credentials and no network.
    """

    def download(self, bucket, blob):
        """Return the object's bytes. Raises if it does not exist."""
        raise NotImplementedError

    def upload(self, bucket, blob, data, content_type):
        """Store ``data`` under ``blob`` with ``content_type``."""
        raise NotImplementedError


class LocalStorage(StorageClient):
    """Filesystem-backed storage for local runs and tests.

    Objects live at ``<root>/<bucket>/<blob>``. A blob name that
    tries to escape the root (``..`` segments) is refused — blob
    names come from event data, and event data is untrusted input.
    """

    def __init__(self, root):
        self.root = Path(root)

    def _path(self, bucket, blob):
        root = self.root.resolve()
        path = (root / bucket / blob).resolve()
        if path != root and root not in path.parents:
            raise ValueError(f"blob escapes storage root: {blob!r}")
        return path

    def download(self, bucket, blob):
        try:
            return self._path(bucket, blob).read_bytes()
        except FileNotFoundError:
            raise FileNotFoundError(
                f"local object not found: {bucket}/{blob}"
            ) from None

    def upload(self, bucket, blob, data, content_type):
        # content_type is accepted for interface parity with GCS;
        # the filesystem has nowhere to store it.
        path = self._path(bucket, blob)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)


class GcsStorage(StorageClient):
    """The real GCS client, for the deployed function.

    The ``google.cloud.storage`` import is lazy (inside the
    constructor) so that importing this module never pulls in the
    GCP libraries — tests and local runs stay credential-free. A
    pre-built client can be injected for tests that want to stub
    the GCS surface without credentials.
    """

    def __init__(self, client=None):
        if client is None:
            from google.cloud import storage

            client = storage.Client()
        self._client = client

    def download(self, bucket, blob):
        return self._client.bucket(bucket).blob(blob).download_as_bytes()

    def upload(self, bucket, blob, data, content_type):
        self._client.bucket(bucket).blob(blob).upload_from_string(
            data, content_type=content_type
        )


def _default_storage():
    """The storage the handler uses when none is passed in.

    ``IMAGE_RESIZE_LOCAL_ROOT`` set → ``LocalStorage`` rooted there
    (local runs, no credentials). Unset → ``GcsStorage`` (the
    deployed function, where Application Default Credentials apply).
    """
    root = os.environ.get("IMAGE_RESIZE_LOCAL_ROOT")
    if root:
        return LocalStorage(root)
    return GcsStorage()


@functions_framework.cloud_event
def resize_image(cloud_event, storage=None):
    """GCS-triggered entry point.

    Returns a dict ``{"source", "bucket", "thumbnails": [...]}``
    with one entry per thumbnail (``{"key", "size", "format"}``),
    or ``None`` for a skipped event or a failed one. The return
    value is for tests and local runs — Cloud Functions ignores it.

    A skipped event is logged with its reason and dropped — never
    an exception, because a poison file that crashes the function
    is retried forever. The same applies to a download failure or
    bytes Pillow cannot read: log the error and return ``None``.
    (Commit 3 adds the poison-file report + quarantine; today the
    file is simply left alone and the failure is logged.)
    """
    event = resize.parse_event(cloud_event.data)
    ok, reason = resize.should_process(event)
    if not ok:
        name = event["name"] if event else None
        logger.info("resize_image: skipping %r (%s)", name, reason)
        return None
    storage = storage or _default_storage()
    try:
        source_bytes = storage.download(event["bucket"], event["name"])
    except Exception as exc:
        logger.error(
            "resize_image: download failed for %s/%s: %s",
            event["bucket"],
            event["name"],
            exc,
        )
        return None
    thumbnails = []
    for size in resize.TARGET_SIZES:
        try:
            thumb_bytes, new_size, fmt = resize.resize_image_bytes(
                source_bytes, size, size
            )
        except ValueError as exc:
            logger.error(
                "resize_image: cannot resize %s/%s: %s",
                event["bucket"],
                event["name"],
                exc,
            )
            return None
        key = resize.output_key(event["name"], size)
        storage.upload(
            event["bucket"],
            key,
            thumb_bytes,
            resize.FORMAT_CONTENT_TYPES[fmt.upper()],
        )
        thumbnails.append({"key": key, "size": new_size, "format": fmt})
        logger.info(
            "resize_image: wrote %s (%sx%s, %s)",
            key,
            new_size[0],
            new_size[1],
            fmt,
        )
    return {
        "source": event["name"],
        "bucket": event["bucket"],
        "thumbnails": thumbnails,
    }
