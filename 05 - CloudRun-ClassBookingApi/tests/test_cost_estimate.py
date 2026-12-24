import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from cost_estimate import (  # noqa: E402
    SCENARIOS,
    Assumptions,
    FreeTier,
    Rates,
    estimate,
    format_report,
    main,
)

NO_FREE = FreeTier(
    run_requests=0,
    run_vcpu_seconds=0,
    run_gib_seconds=0,
    firestore_reads_per_day=0,
    firestore_writes_per_day=0,
)


def test_small_studio_defaults_reads_bind_first():
    # 136 requests/day is nothing for Cloud Run and 110 writes/day
    # is nothing for Firestore, but the listing fan-out already
    # crosses the assumed 50k reads/day free quota in month 1.
    est = estimate()
    assert est["requests_per_day"] == 136
    assert est["reads_per_day"] == 299_158
    assert est["writes_per_day"] == 110
    assert est["run_requests"] == 4_080
    assert est["firestore_reads"] == 8_974_740
    assert est["billable"]["run_requests"] == 0
    assert est["billable"]["run_vcpu_seconds"] == 0
    assert est["billable"]["firestore_writes"] == 0
    assert est["billable"]["firestore_reads"] == (299_158 - 50_000) * 30
    assert est["total_usd"] == pytest.approx(2.2424, abs=0.0001)


def test_volume_arithmetic_for_one_of_each_request():
    # C=10, B=20, W=5, K=2: list C+K(B+W)=60, detail 1+B+W=26,
    # book 2+B+W=27, join 3+B+W=28, cancel 2+B+W=27 plus 1 for
    # the promotion, leave 2, create 1+B+W=26.
    a = Assumptions(
        bookings_per_day=1, waitlist_joins_per_day=1, cancels_per_day=1,
        promotions_per_day=1, waitlist_leaves_per_day=1,
        classes_created_per_day=1, list_requests_per_day=1,
        detail_requests_per_day=1, avg_class_docs=10,
        avg_booking_docs=20, avg_waitlist_docs=5,
        classes_listed_per_request=2, days=1, request_seconds=1.0,
    )
    est = estimate(a)
    assert est["reads_per_day"] == 60 + 26 + 27 + 28 + 27 + 1 + 2 + 26
    # book/join/cancel/leave each write doc + version bump (2),
    # the promotion adds 2, creating a class writes 1.
    assert est["writes_per_day"] == 2 + 2 + 2 + 2 + 2 + 1
    assert est["run_requests"] == 7
    assert est["vcpu_seconds"] == 7.0  # 1 CPU in deploy.sh
    assert est["gib_seconds"] == 1.75  # 256Mi in deploy.sh


def test_listing_is_the_most_expensive_request():
    only = dict(
        bookings_per_day=0, waitlist_joins_per_day=0, cancels_per_day=0,
        promotions_per_day=0, waitlist_leaves_per_day=0,
        classes_created_per_day=0, list_requests_per_day=0,
        detail_requests_per_day=0, avg_class_docs=90,
        avg_booking_docs=600, avg_waitlist_docs=75,
        classes_listed_per_request=6, days=1,
    )
    listing = estimate(Assumptions(**{**only, "list_requests_per_day": 1}))
    booking = estimate(Assumptions(**{**only, "bookings_per_day": 1}))
    detail = estimate(Assumptions(**{**only, "detail_requests_per_day": 1}))
    assert listing["reads_per_day"] == 90 + 6 * 675
    assert booking["reads_per_day"] == 677
    assert detail["reads_per_day"] == 676
    # One timetable view costs as much as ~6 bookings.
    assert listing["reads_per_day"] > 6 * booking["reads_per_day"]


def test_retained_history_not_traffic_drives_the_bill():
    # Month 6, same studio, same traffic: only the retained
    # documents grew, and the assumed cost grows ~13x with them.
    small = estimate(SCENARIOS["small"])
    grown = estimate(SCENARIOS["grown"])
    assert grown["run_requests"] == small["run_requests"]
    assert grown["firestore_writes"] == small["firestore_writes"]
    assert grown["reads_per_day"] == 3_289_408
    assert grown["total_usd"] == pytest.approx(29.1547, abs=0.0001)
    assert grown["total_usd"] > 10 * small["total_usd"]


def test_large_scenario_shows_fanout_must_be_fixed_first():
    est = estimate(SCENARIOS["large"])
    assert est["requests_per_day"] == 680
    assert est["reads_per_day"] == 31_776_290
    assert est["total_usd"] == pytest.approx(285.5366, abs=0.0001)
    # Even there, compute and writes stay inside the assumed
    # free allowances: reads are the only meter that moves.
    assert est["billable"]["run_requests"] == 0
    assert est["billable"]["run_vcpu_seconds"] == 0
    assert est["billable"]["firestore_writes"] == 0


def test_zero_traffic_is_zero_everywhere():
    a = Assumptions(
        bookings_per_day=0, waitlist_joins_per_day=0, cancels_per_day=0,
        promotions_per_day=0, waitlist_leaves_per_day=0,
        classes_created_per_day=0, list_requests_per_day=0,
        detail_requests_per_day=0,
    )
    est = estimate(a)
    assert est["run_requests"] == 0
    assert est["firestore_reads"] == 0
    assert est["firestore_writes"] == 0
    assert est["total_usd"] == 0.0


def test_days_scale_volumes_linearly():
    one = estimate(Assumptions(days=1))
    thirty = estimate(Assumptions(days=30))
    assert thirty["firestore_reads"] == one["firestore_reads"] * 30
    assert thirty["run_requests"] == one["run_requests"] * 30


def test_cost_uses_caller_supplied_rates_and_free_tier():
    a = Assumptions(
        bookings_per_day=1, waitlist_joins_per_day=0, cancels_per_day=0,
        promotions_per_day=0, waitlist_leaves_per_day=0,
        classes_created_per_day=0, list_requests_per_day=0,
        detail_requests_per_day=0, avg_class_docs=0, avg_booking_docs=0,
        avg_waitlist_docs=0, days=1, request_seconds=1.0, free=NO_FREE,
        rates=Rates(
            run_request_per_million=1_000_000.0,  # $1 per request
            run_vcpu_second=1.0,
            run_gib_second=4.0,
            firestore_read_per_100k=100_000.0,  # $1 per read
            firestore_write_per_100k=100_000.0,  # $1 per write
        ),
    )
    est = estimate(a)
    # 1 request, 1 vCPU-second, 0.25 GiB-seconds, 2 reads (class
    # get + booking get; the collections are empty), 2 writes
    # (booking + version bump).
    assert est["cost_usd"] == {
        "run_requests": 1.0,
        "run_vcpu_seconds": 1.0,
        "run_gib_seconds": 1.0,
        "firestore_reads": 2.0,
        "firestore_writes": 2.0,
    }
    assert est["total_usd"] == 7.0


def test_invalid_assumptions_are_rejected():
    with pytest.raises(ValueError, match="bookings_per_day"):
        Assumptions(bookings_per_day=-1)
    with pytest.raises(ValueError, match="avg_booking_docs"):
        Assumptions(avg_booking_docs=-1)
    with pytest.raises(ValueError, match="promotions_per_day"):
        Assumptions(cancels_per_day=1, promotions_per_day=2)
    with pytest.raises(ValueError, match="days"):
        Assumptions(days=0)
    with pytest.raises(ValueError, match="cpu"):
        Assumptions(cpu=0)


def test_report_states_its_assumptions():
    a = Assumptions()
    report = format_report(a, estimate(a))
    assert "assumptions to verify" in report
    assert "not measured" in report
    assert "nothing is deployed" in report
    assert "$2.2424/month" in report


def test_cli_runs_scenarios(capsys):
    assert main([]) == 0
    out = capsys.readouterr().out
    assert "ClassBookingApi monthly cost estimate [small]" in out
    assert "8,974,740" in out
    assert main(["--scenario", "grown"]) == 0
    out = capsys.readouterr().out
    assert "[grown]" in out
    assert "$29.1547/month" in out
