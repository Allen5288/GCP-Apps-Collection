"""Poison-file quarantine — pure helpers, no GCP imports, no I/O.

A poison file is an upload that passes the ``resize.should_process``
gate (right content type, non-empty, under the size limit) but whose
bytes Pillow cannot read: not an image at all, truncated, or a format
we do not support. Retrying such a file is pointless — the bytes will
never become a readable image — so commit 3 quarantines it instead
of crashing the function (a crash is retried, and a retry of a file
that will never resize is a loop).

Quarantine means two objects written next to the original, under
``quarantine/`` in the same bucket:

- ``quarantine/<basename>`` — a copy of the poison bytes, so the
  file can be inspected later instead of vanishing into a log line.
- ``quarantine/<basename>.report.json`` — a small JSON report with
  the source, the reason, and when it happened, so whoever owns the
  bucket can see *which* upload failed and *why* without reading
  function logs.

Two rules keep the quarantine itself from causing a loop. A file
already under ``quarantine/`` is never re-processed (``resize.py``
rejects it in ``should_process`` before looking at its content
type — the quarantined copy is an image with a valid content type,
so without that guard its own upload would trigger the function
again and re-quarantine itself forever). And the original is left
in place on purpose: deleting a user's upload is destructive, and
the cafe may want to re-upload a fixed version.

Everything here is pure — keys and JSON in, keys and JSON out —
so it is tested with no credentials, no bucket, and no network
(see ``tests/test_quarantine.py``). The storage side is the same
``StorageClient`` seam ``main.py`` already uses.
"""

import json
from datetime import datetime, timezone

# Quarantined originals and their reports live under this prefix in
# the same bucket. Any source already under it is a quarantined
# file, not an original.
QUARANTINE_PREFIX = "quarantine/"

# Suffix for the JSON report written next to each quarantined copy.
REPORT_SUFFIX = ".report.json"


def is_quarantined(name):
    """True if ``name`` is already under the quarantine prefix."""
    return name.startswith(QUARANTINE_PREFIX) or name == "quarantine"


def quarantine_key(source_key):
    """Where the quarantined copy of ``source_key`` goes.

    ``quarantine/<basename>`` — the basename is the last path
    segment, so ``uploads/cafe/menu.jpg`` becomes
    ``quarantine/menu.jpg``, flattened the same way ``output_key``
    flattens thumbnails. The report sits next to it as
    ``quarantine/menu.jpg.report.json``.

    Raises ``ValueError`` for a source already under ``thumbs/`` or
    ``quarantine/`` — quarantining a thumbnail, or quarantining a
    file that is already quarantined, is a mistake, and a direct
    caller that skips the ``should_process`` check still cannot do
    it. (``resize.py`` rejects those sources first; this is the
    guard for a direct caller.)
    """
    if source_key.startswith("thumbs/") or source_key == "thumbs":
        raise ValueError(
            f"refusing to quarantine a thumbnail: {source_key!r}"
        )
    if is_quarantined(source_key):
        raise ValueError(
            f"refusing to quarantine an already-quarantined file: "
            f"{source_key!r}"
        )
    basename = source_key.rstrip("/").split("/")[-1]
    return f"{QUARANTINE_PREFIX}{basename}"


def report_key(source_key):
    """Where the JSON report for ``source_key`` goes.

    ``quarantine/<basename>.report.json`` — next to the quarantined
    copy, so one listing of ``quarantine/`` shows the file and its
    reason side by side. Same ``ValueError`` guards as
    ``quarantine_key``.
    """
    return quarantine_key(source_key) + REPORT_SUFFIX


def build_report(event, reason, detail, key):
    """Build the report dict for a quarantined file.

    ``event`` is a parsed event (``resize.parse_event`` shape);
    ``reason`` is a short machine-readable code — currently only
    ``"unreadable-image"``, the one permanent failure the handler
    quarantines — and ``detail`` is the human-readable error that
    caused it. ``key`` is the ``quarantine_key`` the copy was
    written to. ``quarantined_at`` is UTC ISO 8601, so the report
    is readable without knowing which timezone the function ran in.
    """
    return {
        "source": event["name"],
        "bucket": event["bucket"],
        "content_type": event["content_type"],
        "size": event["size"],
        "reason": reason,
        "detail": detail,
        "quarantine_key": key,
        "report_key": key + REPORT_SUFFIX,
        "quarantined_at": datetime.now(timezone.utc).isoformat(),
        "action": (
            "quarantined — the original is left in place and no "
            "retry will fix this file; re-upload a readable image"
        ),
    }


def report_json(report):
    """Serialise a report dict to indented JSON text."""
    return json.dumps(report, indent=2, sort_keys=True)
