"""Monthly cost estimator for ClassBookingApi (day 5, case close-out).

Stdlib only, no GCP imports, no network. This module does the
*volume* arithmetic exactly from the request paths in ``main.py``
and the sizing in ``deploy.sh``, then multiplies by rates the
caller supplies.

Every default rate and free allowance below is an ASSUMPTION TO
VERIFY against current Google Cloud pricing for
``australia-southeast1`` before quoting a number to anyone (rates
as assumed December 2026, following the earlier cases in this
collection). They are indicative published-style figures, not
measured billing: nothing has been deployed, so there is no bill
and no measured request duration to calibrate against. Pass your
own ``Rates`` / ``FreeTier`` once you have checked.

The volume model, per day. ``C``, ``B`` and ``W`` are the average
document counts in the classes, bookings and waitlist
collections, history included, because ``FirestoreStore.list_all``
streams a whole collection and ``main.py`` filters in Python.
Nothing ever deletes a past class, a cancelled booking or a
promoted/left waitlist entry, so all three only grow. ``K`` is
``classes_listed_per_request``: how many classes one timetable
listing returns (6 = one day via ``?date=``; an unfiltered
listing returns every class ever created, so ``K`` = ``C``).

- List classes (``GET /classes``): stream classes (``C``), then
  ``_availability`` per listed class streams bookings and
  waitlist again (``B + W`` each): ``C + K(B + W)`` reads. This
  fan-out is the most expensive request in the API by far, and
  the plain-GET path has no per-request cache (the transactional
  view caches, the read path does not).
- Class detail (``GET /classes/{id}`` and friends): ``1 + B + W``
  reads (the bookings sub-resource streams bookings twice,
  ``1 + 2B``; modelled at the detail figure).
- Book (``POST /classes/{id}/bookings``, success): class get +
  booking get + promotion check streams bookings and waitlist
  (cached inside the transaction after that): ``2 + B + W``
  reads, 2 writes (the booking, plus the ``booking_version``
  bump on the class document). A full-class 409 reads ``2 + B``
  and writes nothing; not modelled separately.
- Join waitlist (``POST /classes/{id}/waitlist``): three gets
  plus both collection streams: ``3 + B + W`` reads, 2 writes
  (entry + version bump).
- Cancel (``DELETE /bookings/{id}``): booking get + class get +
  both streams: ``2 + B + W`` reads, 2 writes (cancelled booking
  + version bump). Each promotion inside a cancellation adds
  1 read (the promoted member's booking get) and 2 writes (their
  new booking + their waitlist entry flipped to promoted), so a
  cancel-and-promote is 4 writes in one transaction.
- Leave waitlist (``DELETE /waitlist/{id}``): 2 reads, 2 writes.
- Create class (``POST /classes``): ``1 + B + W`` reads (the
  availability payload streams both collections), 1 write.
- ``GET /health`` touches no store and is not counted.
- Transaction retries under contention re-read inside the
  transaction; excluded here (at studio volume they should be
  rare, and the version bump means a retry re-decides correctly
  rather than double-booking — see failure modes in the README).

Cloud Run compute is an upper bound: ``requests * request_seconds``
at the deployed 1 CPU / 256Mi, as if no two requests ever shared
an instance. ``deploy.sh`` sets concurrency 10 and
``--min-instances 0``, so idle time costs nothing and real
instance-time at studio volume is lower; ``request_seconds`` is
assumed, not measured. Egress, Artifact Registry storage and
Cloud Build minutes for deploys are excluded — at this size they
are rounding, but they are not literally zero on a real bill.

Run it:

    python cost_estimate.py                    # small studio, month 1
    python cost_estimate.py --scenario grown   # same studio, month 6
    python cost_estimate.py --scenario large   # five sites, month 1
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass, field, replace


@dataclass(frozen=True)
class Rates:
    """Assumed unit prices in USD — verify before quoting."""

    run_request_per_million: float = 0.40
    run_vcpu_second: float = 0.000024
    run_gib_second: float = 0.0000025
    firestore_read_per_100k: float = 0.03
    firestore_write_per_100k: float = 0.09


@dataclass(frozen=True)
class FreeTier:
    """Assumed monthly free allowances — verify before quoting.

    Firestore's free quota is daily; ``firestore_reads_per_day``
    and ``firestore_writes_per_day`` are multiplied by the number
    of days in the estimate, which assumes usage is spread evenly
    enough that no single day spills over while others sit idle.
    """

    run_requests: int = 2_000_000
    run_vcpu_seconds: float = 180_000
    run_gib_seconds: float = 360_000
    firestore_reads_per_day: int = 50_000
    firestore_writes_per_day: int = 20_000


@dataclass(frozen=True)
class Assumptions:
    """Small-studio defaults: 6 classes a day, ~40 bookings a day.

    Document counts are averages over the first month, consistent
    with that traffic and nothing ever being deleted (bookings
    reach ~1,200 by day 30, so they average ~600).
    """

    bookings_per_day: float = 40
    waitlist_joins_per_day: float = 5
    cancels_per_day: float = 4
    promotions_per_day: float = 2  # subset of cancels, see docstring
    waitlist_leaves_per_day: float = 1
    classes_created_per_day: float = 6
    list_requests_per_day: float = 60
    detail_requests_per_day: float = 20
    avg_class_docs: float = 90
    avg_booking_docs: float = 600
    avg_waitlist_docs: float = 75
    classes_listed_per_request: float = 6  # one day via ?date=
    days: int = 30
    cpu: float = 1.0  # deploy.sh --cpu 1
    memory_gib: float = 0.25  # deploy.sh --memory 256Mi
    request_seconds: float = 0.2  # assumed, not measured
    rates: Rates = field(default_factory=Rates)
    free: FreeTier = field(default_factory=FreeTier)

    def __post_init__(self):
        for name in (
            "bookings_per_day", "waitlist_joins_per_day",
            "cancels_per_day", "promotions_per_day",
            "waitlist_leaves_per_day", "classes_created_per_day",
            "list_requests_per_day", "detail_requests_per_day",
            "avg_class_docs", "avg_booking_docs", "avg_waitlist_docs",
            "classes_listed_per_request", "request_seconds",
        ):
            if getattr(self, name) < 0:
                raise ValueError(f"{name} must be >= 0")
        if self.promotions_per_day > self.cancels_per_day:
            raise ValueError(
                "promotions_per_day must be <= cancels_per_day "
                "(promotions are modelled inside cancellations)")
        if self.days <= 0:
            raise ValueError("days must be > 0")
        if self.cpu <= 0 or self.memory_gib <= 0:
            raise ValueError("cpu and memory_gib must be > 0")


# Same studio in month 6: identical traffic, but five more months
# of retained history sit in every collection stream.
GROWN = replace(
    Assumptions(),
    avg_class_docs=990, avg_booking_docs=6_600, avg_waitlist_docs=825,
)

# Five sites at the small-studio rate, first month: traffic and
# retained documents both scale by five, and a day's timetable
# across sites lists 30 classes. This is what the current code
# would do, not a forecast — fix the listing fan-out first.
LARGE = replace(
    Assumptions(),
    bookings_per_day=200, waitlist_joins_per_day=25,
    cancels_per_day=20, promotions_per_day=10,
    waitlist_leaves_per_day=5, classes_created_per_day=30,
    list_requests_per_day=300, detail_requests_per_day=100,
    avg_class_docs=450, avg_booking_docs=3_000,
    avg_waitlist_docs=375, classes_listed_per_request=30,
)

SCENARIOS = {"small": Assumptions(), "grown": GROWN, "large": LARGE}


def estimate(a: Assumptions = Assumptions()) -> dict:
    """Return monthly volumes, billable amounts and assumed cost."""
    c, b, w, k = (a.avg_class_docs, a.avg_booking_docs,
                  a.avg_waitlist_docs, a.classes_listed_per_request)
    reads_per_day = (
        a.list_requests_per_day * (c + k * (b + w))
        + a.detail_requests_per_day * (1 + b + w)
        + a.bookings_per_day * (2 + b + w)
        + a.waitlist_joins_per_day * (3 + b + w)
        + a.cancels_per_day * (2 + b + w)
        + a.promotions_per_day * 1
        + a.waitlist_leaves_per_day * 2
        + a.classes_created_per_day * (1 + b + w)
    )
    writes_per_day = (
        a.bookings_per_day * 2          # booking + version bump
        + a.waitlist_joins_per_day * 2  # entry + version bump
        + a.cancels_per_day * 2         # cancelled + version bump
        + a.promotions_per_day * 2      # new booking + entry flip
        + a.waitlist_leaves_per_day * 2
        + a.classes_created_per_day * 1
    )
    requests_per_day = (
        a.bookings_per_day + a.waitlist_joins_per_day
        + a.cancels_per_day + a.waitlist_leaves_per_day
        + a.classes_created_per_day + a.list_requests_per_day
        + a.detail_requests_per_day
    )

    firestore_reads = reads_per_day * a.days
    firestore_writes = writes_per_day * a.days
    run_requests = requests_per_day * a.days
    instance_seconds = run_requests * a.request_seconds
    vcpu_seconds = instance_seconds * a.cpu
    gib_seconds = instance_seconds * a.memory_gib

    billable = {
        "run_requests": max(0.0, run_requests - a.free.run_requests),
        "run_vcpu_seconds": max(0.0, vcpu_seconds - a.free.run_vcpu_seconds),
        "run_gib_seconds": max(0.0, gib_seconds - a.free.run_gib_seconds),
        "firestore_reads": max(
            0.0, firestore_reads - a.free.firestore_reads_per_day * a.days),
        "firestore_writes": max(
            0.0, firestore_writes - a.free.firestore_writes_per_day * a.days),
    }
    r = a.rates
    cost = {
        "run_requests": billable["run_requests"] / 1e6
        * r.run_request_per_million,
        "run_vcpu_seconds": billable["run_vcpu_seconds"] * r.run_vcpu_second,
        "run_gib_seconds": billable["run_gib_seconds"] * r.run_gib_second,
        "firestore_reads": billable["firestore_reads"] / 1e5
        * r.firestore_read_per_100k,
        "firestore_writes": billable["firestore_writes"] / 1e5
        * r.firestore_write_per_100k,
    }
    return {
        "requests_per_day": requests_per_day,
        "reads_per_day": reads_per_day,
        "writes_per_day": writes_per_day,
        "run_requests": run_requests,
        "vcpu_seconds": vcpu_seconds,
        "gib_seconds": gib_seconds,
        "firestore_reads": firestore_reads,
        "firestore_writes": firestore_writes,
        "billable": billable,
        "cost_usd": cost,
        "total_usd": sum(cost.values()),
    }


def format_report(a: Assumptions, est: dict, scenario: str = "small") -> str:
    lines = [
        f"ClassBookingApi monthly cost estimate [{scenario}] "
        f"({est['requests_per_day']:g} requests/day, {a.days} days, "
        f"{a.avg_class_docs:g}/{a.avg_booking_docs:g}/"
        f"{a.avg_waitlist_docs:g} class/booking/waitlist docs, "
        f"{a.classes_listed_per_request:g} classes listed per request)",
        "Rates and free allowances are assumptions to verify "
        "against current pricing; request seconds are assumed, "
        "not measured; compute is an upper bound (no concurrency "
        "sharing); egress/build/storage excluded; nothing is "
        "deployed, so this is not a bill.",
        f"  Cloud Run requests              : {est['run_requests']:,.0f}",
        f"  vCPU-seconds (upper bound)      : {est['vcpu_seconds']:,.0f}",
        f"  memory-time (GiB-seconds)       : {est['gib_seconds']:,.0f}",
        f"  Firestore reads                 : {est['firestore_reads']:,.0f}"
        f"  ({est['reads_per_day']:,.0f}/day)",
        f"  Firestore writes                : {est['firestore_writes']:,.0f}"
        f"  ({est['writes_per_day']:,.0f}/day)",
        f"  assumed cost after free tier    : ${est['total_usd']:.4f}/month",
    ]
    return "\n".join(lines)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--scenario", choices=sorted(SCENARIOS),
                        default="small")
    parser.add_argument("--list-requests-per-day", type=float, default=None)
    parser.add_argument("--avg-booking-docs", type=float, default=None)
    parser.add_argument("--days", type=int, default=None)
    args = parser.parse_args(argv)
    a = SCENARIOS[args.scenario]
    overrides = {}
    if args.list_requests_per_day is not None:
        overrides["list_requests_per_day"] = args.list_requests_per_day
    if args.avg_booking_docs is not None:
        overrides["avg_booking_docs"] = args.avg_booking_docs
    if args.days is not None:
        overrides["days"] = args.days
    if overrides:
        a = replace(a, **overrides)
    print(format_report(a, estimate(a), args.scenario))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
