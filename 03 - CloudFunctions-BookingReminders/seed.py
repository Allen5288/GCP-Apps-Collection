"""Seed bookings for the BookingReminders case (day 2).

Ten realistic physio-clinic bookings, all timed *relative to a
reference ``now``* so the seed never goes stale: run it today, next
week or next month and the 24h / 2h / too-early split is the same.
Every name, phone number and email below is fictional — the clinic
is the same one as the AI Apps Physio Clinic Assistant, but these
patients are invented for local testing.

The seed covers every decision the scan can make, so the smoke test
can assert exact counts:

- due a 24h reminder: 20h away, and exactly 24h away (boundary)
- due a 2h reminder: 1h away, and exactly 2h away (boundary)
- too early to list: 30h away (``list_upcoming`` drops it)
- skipped with a reason: cancelled (5h), completed (3h),
  not-confirmed / pending (4h)
- never listed: in the past (-1h), missing ``start_time``

One full scan of this seed sends 4 reminders, skips 3, errors 0.
A second scan in the same process sends 0 and skips 7 (4
already-sent + the same 3 skips) — that is the idempotency the
smoke test proves.

Usage (from the case folder, no GCP credentials, no network)::

    python seed.py                    # dry-run table: what the scan would do
    python seed.py --out seed_bookings.json   # write the seed as JSON
    python seed.py --now 2026-12-12T09:00:00Z --dry-run   # anchored run

The JSON file is what the Functions Framework smoke test loads:
``BOOKING_REMINDERS_SEED_FILE=seed_bookings.json`` with
``BOOKING_REMINDERS_USE_LOCAL=1``. It is generated, not committed
(see ``.gitignore``) — a committed copy would be in the past within
a day. The ``--now`` flag exists so tests and repeatable runs can
anchor the seed instead of using the wall clock.
"""

import argparse
import json
from datetime import datetime, timedelta, timezone

import reminders

# (booking id, patient, contact phone, service, hours from now, status)
# ``start_time`` is None for the one booking that has none.
_SEED_ROWS = (
    ("bk-seed-24h", "Mia Thompson", "+61 400 100 001",
     "Physio — follow-up", 20, "confirmed"),
    ("bk-seed-2h", "Jack Wilson", "+61 400 100 002",
     "Physio — initial assessment", 1, "confirmed"),
    ("bk-seed-24h-edge", "Priya Patel", "+61 400 100 003",
     "Clinical Pilates", 24, "confirmed"),
    ("bk-seed-2h-edge", "Liam Chen", "+61 400 100 004",
     "Dry needling", 2, "confirmed"),
    ("bk-seed-early", "Emma Roberts", "+61 400 100 005",
     "Sports massage", 30, "confirmed"),
    ("bk-seed-cancelled", "Noah Kim", "+61 400 100 006",
     "Physio — follow-up", 5, "cancelled"),
    ("bk-seed-completed", "Olivia Brown", "+61 400 100 007",
     "Physio — initial assessment", 3, "completed"),
    ("bk-seed-past", "Lucas Taylor", "+61 400 100 008",
     "Physio — follow-up", -1, "confirmed"),
    ("bk-seed-pending", "Ava White", "+61 400 100 009",
     "Sports massage", 4, "pending"),
    ("bk-seed-nostart", "Ethan Lee", "+61 400 100 010",
     "Physio — follow-up", None, "confirmed"),
)


def _utcnow():
    return datetime.now(timezone.utc)


def _iso(moment):
    """UTC datetime -> ISO 8601 with a ``Z`` suffix, as bookings store it."""
    return moment.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def seed_bookings(now=None):
    """Build the seed bookings relative to ``now`` (default: wall clock).

    Returns a list of booking dicts in the shape Firestore holds:
    ``id``, ``patient_name``, ``contact`` (email), ``phone``,
    ``service``, ``start_time`` (ISO 8601, ``Z``) and ``status``.
    The one booking without a start time omits the key entirely,
    the way a half-written booking would look in Firestore.
    """
    now = now or _utcnow()
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    bookings = []
    for booking_id, patient, phone, service, hours, status in _SEED_ROWS:
        booking = {
            "id": booking_id,
            "patient_name": patient,
            "contact": f"{patient.lower().replace(' ', '.')}@example.com",
            "phone": phone,
            "service": service,
            "status": status,
        }
        if hours is not None:
            booking["start_time"] = _iso(now + timedelta(hours=hours))
        bookings.append(booking)
    return bookings


def seed_store(store, now=None):
    """Add the seed bookings to a store (``InMemoryStore`` in practice).

    Returns how many bookings were added.
    """
    bookings = seed_bookings(now)
    for booking in bookings:
        store.add_booking(booking)
    return len(bookings)


def write_seed_file(path, now=None):
    """Write the seed bookings as a JSON list, for the smoke test.

    Returns how many bookings were written. The file is plain JSON
    (all values are strings) so ``main._load_seed_bookings`` can read
    it back without any date parsing.
    """
    bookings = seed_bookings(now)
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(bookings, handle, indent=2)
        handle.write("\n")
    return len(bookings)


def dry_run(now=None):
    """Decide what one scan of the seed would do, without publishing.

    Returns ``(summary, decisions)`` where ``summary`` is the same
    dict ``main.run_reminders`` returns and ``decisions`` is one
    ``(booking, decision)`` pair per seed booking — ``decision`` is
    ``"send 24h"`` / ``"send 2h"`` for a reminder, ``"skip: <reason>"``
    for a listed booking that is skipped, or ``"not listed: <why>"``
    for a booking ``list_upcoming`` never returns. The scan itself
    runs against a throwaway in-memory store, so a dry run publishes
    nothing and records nothing outside this process.
    """
    import main

    now = now or _utcnow()
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    store = main.InMemoryStore(seed_bookings(now))
    publisher = main.LocalPublisher()
    summary = main.run_reminders(now, store, publisher)
    decisions = []
    for booking in seed_bookings(now):
        start_text = booking.get("start_time")
        if not start_text:
            decisions.append((booking, "not listed: missing start_time"))
            continue
        try:
            start = reminders.parse_time(start_text)
        except ValueError:
            decisions.append((booking, "not listed: bad start_time"))
            continue
        seconds = (start - now).total_seconds()
        if seconds <= 0:
            decisions.append((booking, "not listed: in the past"))
        elif seconds > 24 * 60 * 60:
            decisions.append((booking, "not listed: too early"))
        else:
            ok, window, reason = reminders.should_remind(booking, now, set())
            if ok:
                decisions.append((booking, f"send {window}"))
            else:
                decisions.append((booking, f"skip: {reason}"))
    return summary, decisions


def print_dry_run(now=None):
    """Print the dry-run table to stdout (the ``--dry-run`` output)."""
    now = now or _utcnow()
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    summary, decisions = dry_run(now)
    print(f"BookingReminders dry run — seed relative to {_iso(now)}")
    print(f"{'booking':<20} {'patient':<16} {'starts':<8} {'decision'}")
    for booking, decision in decisions:
        start_text = booking.get("start_time", "—")
        starts = start_text[11:16] + "Z" if start_text != "—" else "—"
        print(
            f"{booking['id']:<20} {booking['patient_name']:<16} "
            f"{starts:<8} {decision}"
        )
    print(
        f"would send {summary['sent']}, skip {summary['skipped']}, "
        f"errors {summary['errors']} "
        f"(skip reasons: {summary['skip_reasons'] or 'none'})"
    )
    return summary


def _parse_args(argv=None):
    parser = argparse.ArgumentParser(
        description="Seed bookings for the BookingReminders local smoke test."
    )
    parser.add_argument(
        "--now",
        default=None,
        help="anchor time as ISO 8601 (default: wall clock, UTC)",
    )
    parser.add_argument(
        "--out",
        default=None,
        metavar="FILE",
        help="write the seed bookings as JSON to FILE instead of "
        "printing the dry-run table",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="print what one scan of the seed would do (the default)",
    )
    return parser.parse_args(argv)


def main(argv=None):
    args = _parse_args(argv)
    now = reminders.parse_time(args.now) if args.now else None
    if args.out:
        count = write_seed_file(args.out, now)
        print(f"wrote {count} seed bookings to {args.out}")
        print(
            "run the smoke test with: "
            "BOOKING_REMINDERS_USE_LOCAL=1 "
            f"BOOKING_REMINDERS_SEED_FILE={args.out} "
            "python scripts/smoke_test.py"
        )
        return 0
    print_dry_run(now)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
