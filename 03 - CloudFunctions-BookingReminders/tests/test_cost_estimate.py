"""Tests for the cost estimator (cost_estimate.py).

Stdlib only — no GCP imports, no network, no credentials.
The tests pin the volume arithmetic to the architecture (96 scans
a day, two windows, two dedupe gets per listed booking per scan);
the default rates are assumptions, so cost assertions use the
module's own defaults rather than claiming a real price.
Run:  python -m pytest tests/test_cost_estimate.py -v
"""

import pytest

import cost_estimate
from cost_estimate import Assumptions, FreeTier, Rates, estimate


def test_scan_floor_is_set_by_the_clock_not_the_clinic():
    est = estimate(Assumptions(bookings_per_day=0))
    assert est["scans"] == 96 * 30
    assert est["reminders"] == 0
    assert est["function_requests"] == 96 * 30
    assert est["firestore_reads"] == 0


def test_clinic_volume_arithmetic():
    # 40 bookings/day, 30 days, 2 reminders each.
    est = estimate(Assumptions(bookings_per_day=40))
    assert est["bookings"] == 1200
    assert est["reminders"] == 2400
    assert est["function_requests"] == 2880 + 2400
    # 0.25 GiB * (2880 scans * 1s + 2400 sender * 0.5s)
    assert est["gib_seconds"] == pytest.approx(0.25 * (2880 + 1200))


def test_firestore_reads_dominate_and_come_from_rescanning():
    est = estimate(Assumptions(bookings_per_day=40))
    # Per booking: 96 scans in the 24h window * (1 list read +
    # 2 reminder_exists gets) = 288, plus 1 sender get per reminder.
    assert est["firestore_reads"] == 1200 * 288 + 2400
    assert est["firestore_writes"] == 2400 * 2


def test_late_bookings_are_scanned_fewer_times():
    full = estimate(Assumptions(bookings_per_day=40))
    late = estimate(Assumptions(bookings_per_day=40, scans_per_booking=8))
    assert late["firestore_reads"] == 1200 * 8 * 3 + 2400
    assert late["firestore_reads"] < full["firestore_reads"] / 10


def test_clinic_volume_fits_inside_assumed_free_tier():
    est = estimate(Assumptions(bookings_per_day=40))
    assert all(v == 0 for v in est["billable"].values())
    assert est["total_usd"] == 0


def test_reads_are_the_first_meter_to_spill():
    # 200 bookings/day: reads pass the assumed 50k/day free quota
    # while requests and memory-time stay inside theirs.
    est = estimate(Assumptions(bookings_per_day=200))
    assert est["firestore_reads"] == 6000 * 288 + 12000
    assert est["billable"]["firestore_reads"] == 1_740_000 - 1_500_000
    assert est["billable"]["function_requests"] == 0
    assert est["billable"]["gib_seconds"] == 0
    assert est["total_usd"] == pytest.approx(240_000 / 1e5 * 0.03)


def test_sender_retries_multiply_sender_invocations_only():
    est = estimate(Assumptions(bookings_per_day=40, sender_attempts=1.5))
    assert est["sender_invocations"] == 3600
    assert est["scans"] == 2880
    assert est["reminders"] == 2400  # retries do not republish


def test_rates_and_free_tier_are_caller_supplied():
    a = Assumptions(
        bookings_per_day=40,
        rates=Rates(firestore_read_per_100k=1.0),
        free=FreeTier(firestore_reads_per_day=0),
    )
    est = estimate(a)
    assert est["cost_usd"]["firestore_reads"] == pytest.approx(
        est["firestore_reads"] / 1e5
    )


def test_scheduler_jobs_beyond_free_allowance_are_billed():
    est = estimate(Assumptions(bookings_per_day=0, scheduler_jobs=5))
    assert est["billable"]["scheduler_jobs"] == 2
    assert est["total_usd"] == pytest.approx(2 * 0.10)


@pytest.mark.parametrize(
    "kwargs",
    [
        {"bookings_per_day": -1},
        {"days": 0},
        {"scans_per_booking": 97},
        {"scans_per_booking": -1},
        {"sender_attempts": 0.5},
        {"memory_gib": 0},
    ],
)
def test_invalid_assumptions_are_rejected(kwargs):
    with pytest.raises(ValueError):
        Assumptions(**kwargs)


def test_cli_report_names_the_assumptions(capsys):
    assert cost_estimate.main(["--bookings-per-day", "40"]) == 0
    out = capsys.readouterr().out
    assert "assumptions to verify" in out
    assert "348,000" in out  # Firestore reads at 40 bookings/day
    assert "$0.0000/month" in out
