"""Monthly cost estimator for WaitlistApi (day 5, case close-out).

Stdlib only, no GCP imports, no network. This module does the
*volume* arithmetic exactly from the request paths in ``main.py``
and the sizing in ``deploy.sh``, then multiplies by rates the
caller supplies.

Every default rate and free allowance below is an ASSUMPTION TO
VERIFY against current Google Cloud pricing for
``australia-southeast1`` before quoting a number to anyone. They
are indicative published-style figures, not measured billing:
nothing has been deployed, so there is no bill and no measured
request duration to calibrate against. Pass your own ``Rates`` /
``FreeTier`` once you have checked.

The volume model, per day. ``N`` is ``avg_collection_docs`` — every
document in the ``waitlist`` collection, history included, because
``FirestoreStore.list_all`` streams the whole collection and
``main.py`` filters in Python. Nothing ever deletes a booked,
cancelled, declined or expired entry, so ``N`` only grows; that,
not the request count, is the meter that moves.

- Join (``POST /waitlist``): the expiry sweep streams the
  collection (``N`` reads), then ``get`` (1), then ``position_of``
  streams it again (``N``): ``2N + 1`` reads, 1 write (0 for an
  idempotent re-join, not modelled separately).
- List (``GET /waitlist``): sweep (``N``) + the listing stream
  (``N``): ``2N`` reads, no write of its own.
- Cancel (``DELETE /waitlist/<id>``): sweep (``N``) + ``get`` (1):
  ``N + 1`` reads, 1 write.
- Offer (``POST .../offer``): ``get`` (1) + sweep (``N``) +
  ``get`` (1) + ``active_offer`` stream (``N``) + ``next_waiting``
  stream (``N``): ``3N + 2`` reads, 1 write. The offer route is
  the most expensive request in the API.
- Accept / decline: accept is ``get`` + sweep + ``get``
  (``N + 2``); decline adds the ``next_waiting`` stream
  (``2N + 2``). Modelled together at their average, ``1.5N + 2``.
- Expiry writes: the sweep writes only entries that actually
  expire; ``expiry_writes_per_day`` is a flat allowance for them.
- ``GET /health`` touches no store and is not counted; add it to
  ``list_requests_per_day`` if a probe hits it often (its reads
  would be overstated, its request count would not).

Cloud Run compute is an upper bound: ``requests * request_seconds``
at the deployed 1 CPU / 256Mi, as if no two requests ever shared an
instance. ``deploy.sh`` sets concurrency 10 and
``--min-instances=0``, so real instance-time at clinic volume is
lower and idle time costs nothing; ``request_seconds`` is assumed,
not measured. Egress, Artifact Registry storage and Cloud Build
minutes for deploys are excluded — at this size they are rounding,
but they are not literally zero on a real bill.

Run it:

    python cost_estimate.py                      # clinic defaults
    python cost_estimate.py --avg-collection-docs 5000
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass, field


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
    joins_per_day: float = 20
    list_requests_per_day: float = 20
    cancels_per_day: float = 2
    offers_per_day: float = 5
    accept_decline_per_day: float = 5
    expiry_writes_per_day: float = 5
    avg_collection_docs: float = 200  # history included, see docstring
    days: int = 30
    cpu: float = 1.0  # deploy.sh --cpu=1
    memory_gib: float = 0.25  # deploy.sh --memory=256Mi
    request_seconds: float = 0.2  # assumed, not measured
    rates: Rates = field(default_factory=Rates)
    free: FreeTier = field(default_factory=FreeTier)

    def __post_init__(self):
        for name in (
            "joins_per_day", "list_requests_per_day", "cancels_per_day",
            "offers_per_day", "accept_decline_per_day",
            "expiry_writes_per_day", "avg_collection_docs",
            "request_seconds",
        ):
            if getattr(self, name) < 0:
                raise ValueError(f"{name} must be >= 0")
        if self.days <= 0:
            raise ValueError("days must be > 0")
        if self.cpu <= 0 or self.memory_gib <= 0:
            raise ValueError("cpu and memory_gib must be > 0")


def estimate(a: Assumptions = Assumptions()) -> dict:
    """Return monthly volumes, billable amounts and assumed cost."""
    n = a.avg_collection_docs
    reads_per_day = (
        a.joins_per_day * (2 * n + 1)
        + a.list_requests_per_day * (2 * n)
        + a.cancels_per_day * (n + 1)
        + a.offers_per_day * (3 * n + 2)
        + a.accept_decline_per_day * (1.5 * n + 2)
    )
    writes_per_day = (
        a.joins_per_day + a.cancels_per_day + a.offers_per_day
        + a.accept_decline_per_day + a.expiry_writes_per_day
    )
    requests_per_day = (
        a.joins_per_day + a.list_requests_per_day + a.cancels_per_day
        + a.offers_per_day + a.accept_decline_per_day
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


def format_report(a: Assumptions, est: dict) -> str:
    lines = [
        "WaitlistApi monthly cost estimate "
        f"({est['requests_per_day']:g} requests/day, {a.days} days, "
        f"{a.avg_collection_docs:g} docs in collection)",
        "Rates and free allowances are assumptions to verify "
        "against current pricing; request seconds are assumed, "
        "not measured; compute is an upper bound (no concurrency "
        "sharing); egress/build/storage excluded.",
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
    parser.add_argument("--joins-per-day", type=float, default=20)
    parser.add_argument("--list-requests-per-day", type=float, default=20)
    parser.add_argument("--avg-collection-docs", type=float, default=200)
    parser.add_argument("--days", type=int, default=30)
    args = parser.parse_args(argv)
    a = Assumptions(
        joins_per_day=args.joins_per_day,
        list_requests_per_day=args.list_requests_per_day,
        avg_collection_docs=args.avg_collection_docs,
        days=args.days,
    )
    print(format_report(a, estimate(a)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
