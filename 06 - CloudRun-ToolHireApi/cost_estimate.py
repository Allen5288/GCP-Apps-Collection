"""Monthly cost estimator for ToolHireApi (day 5, case close-out).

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

The volume model, per day. ``T``, ``H`` and ``R`` are the average
document counts in the tools, hires and reservations collections,
history included, because ``FirestoreStore.list_all`` streams a
whole collection and ``main.py`` derives status in Python.
Nothing ever deletes a returned hire or a cancelled/fulfilled
reservation, so ``H`` and ``R`` only grow; that retained history,
not the day's traffic, is what eventually moves the bill.

Reads per successful request (a document get counts as one read;
inside a transaction, ``list_all`` caches what it streamed, so a
later get of a streamed document adds nothing):

- Checkout (``POST /hires``): tool get + hire get, then stream
  hires and reservations for the overlap checks: ``2 + H + R``
  reads, 2 writes (the hire, plus the ``hire_version`` bump on
  the tool document). A checkout that fulfils the member's own
  reservation writes that reservation too: 3 writes. An
  idempotent retry reads only the two gets; a 409 reads the same
  streams and writes nothing. Neither is modelled separately.
- Return (``POST /hires/{id}/return``): hire get + tool get,
  2 reads, 2 writes (returned hire + version bump). This is the
  cheapest mutation in the API because it streams nothing.
- Reserve (``POST /reservations``): tool get + reservation get,
  then stream hires and reservations: ``2 + H + R`` reads,
  2 writes (reservation + version bump).
- Cancel reservation: reservation get + tool get, 2 reads,
  2 writes.
- Create tool (``POST /tools``, new tool): 1 read (the existence
  get), 1 write. Re-adding an existing tool streams hires and
  reservations for its status payload and writes nothing; not
  modelled separately.
- Catalogue (``GET /tools``): stream all three collections,
  ``T + H + R`` reads. The single most expensive read in the
  API, and the desk's most natural refresh.
- Tool detail (``GET /tools/{id}``): ``1 + H + R`` reads.
- Hire list (``GET /hires``, the overdue chase-up list):
  stream tools and hires, ``T + H`` reads.
- Reservation list (``GET /reservations``): ``R`` reads.
  Reservation detail: 1 read.
- ``GET /health`` touches no store and is not counted.
- Transaction retries under contention re-read inside the
  transaction; excluded here (at library volume they should be
  rare, and the version bump means a retry re-decides correctly
  rather than double-hiring -- see failure modes in the README).

Cloud Run compute is an upper bound: ``requests * request_seconds``
at the deployed 1 CPU / 256Mi, as if no two requests ever shared
an instance. ``deploy.sh`` sets concurrency 10 and
``--min-instances 0``, so idle time costs nothing and real
instance-time at library volume is lower; ``request_seconds`` is
assumed, not measured. Egress, Artifact Registry storage and
Cloud Build minutes for deploys are excluded -- at this size
they are rounding, but they are not literally zero on a real
bill.

Run it:

    python cost_estimate.py                    # one library
    python cost_estimate.py --scenario grown   # same library, later
    python cost_estimate.py --scenario large   # five branches, shared
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass, field, replace


@dataclass(frozen=True)
class Rates:
    """Assumed unit prices in USD -- verify before quoting."""

    run_request_per_million: float = 0.40
    run_vcpu_second: float = 0.000024
    run_gib_second: float = 0.0000025
    firestore_read_per_100k: float = 0.03
    firestore_write_per_100k: float = 0.09


@dataclass(frozen=True)
class FreeTier:
    """Assumed monthly free allowances -- verify before quoting.

    Firestore's free quota is daily; ``firestore_reads_per_day``
    and ``firestore_writes_per_day`` are multiplied by the number
    of days in the estimate, which assumes usage is spread evenly
    enough that no single day spills over while others sit idle.
    A library open only on weekends would spill sooner.
    """

    run_requests: int = 2_000_000
    run_vcpu_seconds: float = 180_000
    run_gib_seconds: float = 360_000
    firestore_reads_per_day: int = 50_000
    firestore_writes_per_day: int = 20_000


@dataclass(frozen=True)
class Assumptions:
    """One established community tool library.

    250 tools on the shelf, ~20 checkouts and ~18 returns a day,
    8 reservations a day. Document counts are averages over the
    month for a library that already has some history (hires
    averaging 300, reservations 120) and deletes nothing.
    """

    checkouts_per_day: float = 20
    # Subset of checkouts: the member picking up their own
    # reservation, which writes the fulfilled reservation too.
    checkouts_fulfilling_reservation_per_day: float = 4
    returns_per_day: float = 18
    reservations_per_day: float = 8
    reservation_cancels_per_day: float = 1
    tools_created_per_day: float = 0.5
    catalogue_requests_per_day: float = 40
    tool_detail_requests_per_day: float = 10
    hire_list_requests_per_day: float = 20
    reservation_list_requests_per_day: float = 15
    reservation_detail_requests_per_day: float = 5
    avg_tool_docs: float = 250
    avg_hire_docs: float = 300
    avg_reservation_docs: float = 120
    days: int = 30
    cpu: float = 1.0  # deploy.sh --cpu 1
    memory_gib: float = 0.25  # deploy.sh --memory 256Mi
    request_seconds: float = 0.2  # assumed, not measured
    rates: Rates = field(default_factory=Rates)
    free: FreeTier = field(default_factory=FreeTier)

    def __post_init__(self):
        for name in (
            "checkouts_per_day",
            "checkouts_fulfilling_reservation_per_day",
            "returns_per_day", "reservations_per_day",
            "reservation_cancels_per_day", "tools_created_per_day",
            "catalogue_requests_per_day",
            "tool_detail_requests_per_day",
            "hire_list_requests_per_day",
            "reservation_list_requests_per_day",
            "reservation_detail_requests_per_day",
            "avg_tool_docs", "avg_hire_docs", "avg_reservation_docs",
            "request_seconds",
        ):
            if getattr(self, name) < 0:
                raise ValueError(f"{name} must be >= 0")
        if (self.checkouts_fulfilling_reservation_per_day
                > self.checkouts_per_day):
            raise ValueError(
                "checkouts_fulfilling_reservation_per_day must be "
                "<= checkouts_per_day (fulfilments are modelled "
                "inside checkouts)")
        if self.days <= 0:
            raise ValueError("days must be > 0")
        if self.cpu <= 0 or self.memory_gib <= 0:
            raise ValueError("cpu and memory_gib must be > 0")


# Same library roughly five months later: identical traffic, but
# five more months of returned hires (20/day) and reservations
# (8/day) sit in every collection stream, and the catalogue has
# grown a little. Nothing was archived or deleted.
GROWN = replace(
    Assumptions(),
    avg_tool_docs=300, avg_hire_docs=3_300, avg_reservation_docs=1_320,
)

# Five branches sharing one deployment and one set of collections:
# traffic and retained documents both scale by five. This is what
# the current code would do, not a forecast -- scope the queries
# per tool (or per branch) before running it this way.
LARGE = replace(
    Assumptions(),
    checkouts_per_day=100,
    checkouts_fulfilling_reservation_per_day=20,
    returns_per_day=90,
    reservations_per_day=40,
    reservation_cancels_per_day=5,
    tools_created_per_day=2.5,
    catalogue_requests_per_day=200,
    tool_detail_requests_per_day=50,
    hire_list_requests_per_day=100,
    reservation_list_requests_per_day=75,
    reservation_detail_requests_per_day=25,
    avg_tool_docs=1_250, avg_hire_docs=1_500,
    avg_reservation_docs=600,
)

SCENARIOS = {"library": Assumptions(), "grown": GROWN, "large": LARGE}


def estimate(a: Assumptions = Assumptions()) -> dict:
    """Return monthly volumes, billable amounts and assumed cost."""
    t, h, r = a.avg_tool_docs, a.avg_hire_docs, a.avg_reservation_docs
    reads_per_day = (
        a.checkouts_per_day * (2 + h + r)
        + a.returns_per_day * 2
        + a.reservations_per_day * (2 + h + r)
        + a.reservation_cancels_per_day * 2
        + a.tools_created_per_day * 1
        + a.catalogue_requests_per_day * (t + h + r)
        + a.tool_detail_requests_per_day * (1 + h + r)
        + a.hire_list_requests_per_day * (t + h)
        + a.reservation_list_requests_per_day * r
        + a.reservation_detail_requests_per_day * 1
    )
    writes_per_day = (
        a.checkouts_per_day * 2          # hire + version bump
        + a.checkouts_fulfilling_reservation_per_day * 1
        + a.returns_per_day * 2          # returned hire + bump
        + a.reservations_per_day * 2     # reservation + bump
        + a.reservation_cancels_per_day * 2
        + a.tools_created_per_day * 1
    )
    requests_per_day = (
        a.checkouts_per_day + a.returns_per_day
        + a.reservations_per_day + a.reservation_cancels_per_day
        + a.tools_created_per_day + a.catalogue_requests_per_day
        + a.tool_detail_requests_per_day
        + a.hire_list_requests_per_day
        + a.reservation_list_requests_per_day
        + a.reservation_detail_requests_per_day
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
    rates = a.rates
    cost = {
        "run_requests": billable["run_requests"] / 1e6
        * rates.run_request_per_million,
        "run_vcpu_seconds": billable["run_vcpu_seconds"]
        * rates.run_vcpu_second,
        "run_gib_seconds": billable["run_gib_seconds"]
        * rates.run_gib_second,
        "firestore_reads": billable["firestore_reads"] / 1e5
        * rates.firestore_read_per_100k,
        "firestore_writes": billable["firestore_writes"] / 1e5
        * rates.firestore_write_per_100k,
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


def format_report(a: Assumptions, est: dict,
                  scenario: str = "library") -> str:
    lines = [
        f"ToolHireApi monthly cost estimate [{scenario}] "
        f"({est['requests_per_day']:g} requests/day, {a.days} days, "
        f"{a.avg_tool_docs:g}/{a.avg_hire_docs:g}/"
        f"{a.avg_reservation_docs:g} tool/hire/reservation docs)",
        "Rates and free allowances are assumptions to verify "
        "against current pricing; request seconds are assumed, "
        "not measured; compute is an upper bound (no concurrency "
        "sharing); egress/build/storage excluded; nothing is "
        "deployed, so this is not a bill.",
        f"  Cloud Run requests              : {est['run_requests']:,.0f}",
        f"  vCPU-seconds (upper bound)      : {est['vcpu_seconds']:,.0f}",
        f"  memory-time (GiB-seconds)       : {est['gib_seconds']:,.0f}",
        f"  Firestore reads                 : {est['firestore_reads']:,.0f}"
        f"  ({est['reads_per_day']:,.1f}/day)",
        f"  Firestore writes                : {est['firestore_writes']:,.0f}"
        f"  ({est['writes_per_day']:,.1f}/day)",
        f"  assumed cost after free tier    : ${est['total_usd']:.4f}/month",
    ]
    return "\n".join(lines)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--scenario", choices=sorted(SCENARIOS),
                        default="library")
    parser.add_argument("--catalogue-requests-per-day", type=float,
                        default=None)
    parser.add_argument("--avg-hire-docs", type=float, default=None)
    parser.add_argument("--days", type=int, default=None)
    args = parser.parse_args(argv)
    a = SCENARIOS[args.scenario]
    overrides = {}
    if args.catalogue_requests_per_day is not None:
        overrides["catalogue_requests_per_day"] = (
            args.catalogue_requests_per_day)
    if args.avg_hire_docs is not None:
        overrides["avg_hire_docs"] = args.avg_hire_docs
    if args.days is not None:
        overrides["days"] = args.days
    if overrides:
        a = replace(a, **overrides)
    print(format_report(a, estimate(a), args.scenario))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
