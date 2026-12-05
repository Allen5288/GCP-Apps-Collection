"""Image resize on GCP — Cloud Functions (2nd gen), GCS trigger.

An upload to the bucket triggers this function, which writes three
thumbnails (128, 256, 512 px) under ``thumbs/`` in the same bucket.
The social app / cafe uploads photos for feeds and lists; the feed
needs small images, and generating them by hand does not scale —
so the upload itself is the trigger, and the thumbnails appear
without anyone asking for them.

Commit 1 (this commit) is the scaffold + the pure rules only:
``resize.py`` decides whether an upload should be resized and
where each thumbnail goes, and this handler applies those rules
and logs the decision. The actual resize does NOT happen yet —
for a due event the handler logs "would resize ..." and returns
without touching Storage. The Pillow resize + GCS download/upload
land in commit 2; that is why there is no ``google.cloud.storage``
import at the top of this file today — importing it now would make
the tests need the package for a code path that does not exist yet.

Deploy (commit 4 adds deploy.sh):
    gcloud functions deploy resize-image --gen2 --runtime python312 \
        --trigger-bucket <bucket> --entry-point resize_image
"""

import logging

import functions_framework

import resize

logger = logging.getLogger(__name__)


@functions_framework.cloud_event
def resize_image(cloud_event):
    """GCS-triggered entry point. Returns nothing.

    A skipped event is logged with its reason and dropped — never
    an exception, because a poison file that crashes the function
    is retried forever. A due event is logged and returned today;
    commit 2 replaces the "would resize" log line with the real
    download → resize → upload, at which point the storage client
    is imported lazily inside that path.
    """
    event = resize.parse_event(cloud_event.data)
    ok, reason = resize.should_process(event)
    if not ok:
        name = event["name"] if event else None
        logger.info("resize_image: skipping %r (%s)", name, reason)
        return
    # Day 2: download event["name"] from event["bucket"], resize
    # with Pillow to resize.TARGET_SIZES, upload each thumbnail to
    # resize.output_key(name, size). Today: log the decision only.
    targets = ", ".join(
        resize.output_key(event["name"], size)
        for size in resize.TARGET_SIZES
    )
    logger.info(
        "resize_image: would resize %s -> %s", event["name"], targets
    )
