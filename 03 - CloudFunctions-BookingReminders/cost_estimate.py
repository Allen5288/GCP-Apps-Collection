"""Monthly cost estimator for BookingReminders (day 5).

Stdlib only, no GCP imports, no network. This module does the
*volume* arithmetic exactly from the architecture in ``main.py``
and ``deploy.sh``, then multiplies by rates the caller supplies.

Every default rate and free allowance below is an ASSUMPTION TO
VERIFY against current Google Cloud pricing for
``australia-southeast1`` before quoting a number to anyone. They
are indicative published-style figures, not measured billing: the
deploy script has not been run against a real project, so there
is no bill and no measured execution time to calibrate against.
Pass your own ``Rates`` / ``FreeTier`` once you have checked.

The volume model, per month:

- Scans: Cloud Scheduler fires every 15 minutes, so
  ``96 * days`` HTTP invocations whether or not any booking is due.
  The clock, not the clinic, sets this floor.
- Reminders: ``bookings_per_day * days * reminders_per_booking``
  (2 by default: the 24h and 2h windows). Each reminder is one
  Pub/Sub publish and one sender invocation (times
  ``sender_attempts``, which is 1.0 with no retries/redeliveries).
- Firestore reads — the meter that actually moves. A booking
  enters the scan's 24-hour query window a day before it starts
  and is re-read on every scan until it starts: up to
  ``scans_per_booking`` (96) list reads, and ``run_reminders``
  also does two ``reminder_exists`` document gets (one per
  window) for every listed booking on every scan. So one booking
  costs up to ``96 * (1 + 2) = 288`` reads before its appointment,
  plus one sender ``get_reminder`` per reminder. Bookings made
  less than 24 hours ahead are scanned fewer times; lower
  ``scans_per_booking`` to model that.
- Firestore writes: one ``record_reminder`` per reminder from the
  scan, plus one sender update (``pending`` -> ``sent``). Failure
  paths write an extra attempts update; not modelled.
- Function compute: memory-time only, from assumed execution
  seconds (NOT measured — see above). vCPU-time is excluded
  because the vCPU allocated to a 256Mi gen2 function is set by
  the platform; add it from the pricing page or a first bill.

Run it:

    python cost_estimate.py                 # 40 bookings/day
    python cost_estimate.py --bookings-per-day 200
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass, field

SCANS_PER_DAY = 96  # every 15 minutes, deploy.sh SCHEDULE default
WINDOWS_PER_BOOKING = 2  # 24h and 2h, reminders.WINDOWS
EXISTS_READS_PER_SCAN = 2  # one reminder_exists get per window


@dataclass(frozen=True)
class Rates:
    """Assumed unit prices in USD — verify before quoting."""

    function_request_per_million: float = 0.40
    gib_second: float = 0.0000025
    firestore_read_per_100k: float = 0.03
    firestore_write_per_100k: float = 0.09
    pubsub_per_gib: float = 40.0 / 1024  # ~$40 per TiB, assumed
    scheduler_job_month: float = 0.10


@dataclass(frozen=True)
class FreeTier:
    """Assumed monthly free allowances — verify before quoting.

    Firestore's free quota is daily; ``firestore_reads_per_day``
    and ``firestore_writes_per_day`` are multiplied by the number
    of days in the estimate, which assumes usage is spread evenly
    enough that no single day spills over while others sit idle.
    """

    function_requests: int = 2_000_000
    gib_seconds: float = 360_000
    firestore_reads_per_day: int = 50_000
    firestore_writes_per_day: int = 20_000
    pubsub_gib: float = 10.0
    scheduler_jobs: int = 3


@dataclass(frozen=True)
class Assumptions:
    bookings_per_day: float = 40
    days: int = 30
    reminders_per_booking: float = WINDOWS_PER_BOOKING
    scans_per_booking: float = SCANS_PER_DAY  # upper bound, see docstring
    sender_attempts: float = 1.0  # >1 models retries/redelivery
    memory_gib: float = 0.25  # 256Mi in deploy.sh
    scan_seconds: float = 1.0  # assumed, not measured
    sender_seconds: float = 0.5  # assumed, not measured
    pubsub_message_kib: float = 1.0  # assumed payload size
    scheduler_jobs: int = 1
    rates: Rates = field(default_factory=Rates)
    free: FreeTier = field(default_factory=FreeTier)

    def __post_init__(self):
        if self.bookings_per_day < 0:
            raise ValueError("bookings_per_day must be >= 0")
        if self.days <= 0:
            raise ValueError("days must be > 0")
        if self.reminders_per_booking < 0:
            raise ValueError("reminders_per_booking must be >= 0")
        if not 0 <= self.scans_per_booking <= SCANS_PER_DAY:
            raise ValueError(
                f"scans_per_booking must be within 0..{SCANS_PER_DAY}"
            )
        if self.sender_attempts < 1:
            raise ValueError("sender_attempts must be >= 1")
        if self.memory_gib <= 0 or self.scan_seconds < 0 or self.sender_seconds < 0:
            raise ValueError("memory_gib must be > 0 and seconds >= 0")


def estimate(a: Assumptions = Assumptions()) -> dict:
    """Return monthly volumes, billable amounts and assumed cost."""
    bookings = a.bookings_per_day * a.days
    reminders = bookings * a.reminders_per_booking
    scans = SCANS_PER_DAY * a.days
    sender_invocations = reminders * a.sender_attempts
    function_requests = scans + sender_invocations
    gib_seconds = a.memory_gib * (
        scans * a.scan_seconds + sender_invocations * a.sender_seconds
    )

    scan_reads = bookings * a.scans_per_booking * (1 + EXISTS_READS_PER_SCAN)
    firestore_reads = scan_reads + reminders  # sender get_reminder
    firestore_writes = reminders * 2  # record + pending->sent update
    pubsub_gib = reminders * a.pubsub_message_kib / (1024 * 1024)

    free_reads = a.free.firestore_reads_per_day * a.days
    free_writes = a.free.firestore_writes_per_day * a.days
    billable = {
        "function_requests": max(0.0, function_requests - a.free.function_requests),
        "gib_seconds": max(0.0, gib_seconds - a.free.gib_seconds),
        "firestore_reads": max(0.0, firestore_reads - free_reads),
        "firestore_writes": max(0.0, firestore_writes - free_writes),
        "pubsub_gib": max(0.0, pubsub_gib - a.free.pubsub_gib),
        "scheduler_jobs": max(0, a.scheduler_jobs - a.free.scheduler_jobs),
    }
    r = a.rates
    cost = {
        "function_requests": billable["function_requests"] / 1e6
        * r.function_request_per_million,
        "gib_seconds": billable["gib_seconds"] * r.gib_second,
        "firestore_reads": billable["firestore_reads"] / 1e5
        * r.firestore_read_per_100k,
        "firestore_writes": billable["firestore_writes"] / 1e5
        * r.firestore_write_per_100k,
        "pubsub_gib": billable["pubsub_gib"] * r.pubsub_per_gib,
        "scheduler_jobs": billable["scheduler_jobs"] * r.scheduler_job_month,
    }
    return {
        "bookings": bookings,
        "reminders": reminders,
        "scans": scans,
        "sender_invocations": sender_invocations,
        "function_requests": function_requests,
        "gib_seconds": gib_seconds,
        "firestore_reads": firestore_reads,
        "firestore_writes": firestore_writes,
        "pubsub_gib": pubsub_gib,
        "billable": billable,
        "cost_usd": cost,
        "total_usd": sum(cost.values()),
    }


def format_report(a: Assumptions, est: dict) -> str:
    lines = [
        "BookingReminders monthly cost estimate "
        f"({a.bookings_per_day:g} bookings/day, {a.days} days)",
        "Rates and free allowances are assumptions to verify "
        "against current pricing; execution seconds are assumed, "
        "not measured; vCPU-time excluded.",
        f"  scans (Scheduler, every 15 min) : {est['scans']:,.0f}",
        f"  reminders published + delivered : {est['reminders']:,.0f}",
        f"  function requests               : {est['function_requests']:,.0f}",
        f"  memory-time (GiB-seconds)       : {est['gib_seconds']:,.0f}",
        f"  Firestore reads                 : {est['firestore_reads']:,.0f}",
        f"  Firestore writes                : {est['firestore_writes']:,.0f}",
        f"  Pub/Sub volume (GiB)            : {est['pubsub_gib']:.4f}",
        f"  assumed cost after free tier    : ${est['total_usd']:.4f}/month",
    ]
    return "\n".join(lines)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--bookings-per-day", type=float, default=40)
    parser.add_argument("--days", type=int, default=30)
    parser.add_argument("--scans-per-booking", type=float, default=SCANS_PER_DAY)
    parser.add_argument("--sender-attempts", type=float, default=1.0)
    args = parser.parse_args(argv)
    a = Assumptions(
        bookings_per_day=args.bookings_per_day,
        days=args.days,
        scans_per_booking=args.scans_per_booking,
        sender_attempts=args.sender_attempts,
    )
    print(format_report(a, estimate(a)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
