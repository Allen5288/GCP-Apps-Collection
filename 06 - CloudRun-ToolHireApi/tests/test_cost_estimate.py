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

ZERO_TRAFFIC = dict(
    checkouts_per_day=0,
    checkouts_fulfilling_reservation_per_day=0,
    returns_per_day=0,
    reservations_per_day=0,
    reservation_cancels_per_day=0,
    tools_created_per_day=0,
    catalogue_requests_per_day=0,
    tool_detail_requests_per_day=0,
    hire_list_requests_per_day=0,
    reservation_list_requests_per_day=0,
    reservation_detail_requests_per_day=0,
)


def test_library_defaults_reads_bind_first():
    # 137.5 requests/day is nothing for Cloud Run and 98.5
    # writes/day is nothing for Firestore, but whole-collection
    # streams already push reads just past the assumed 50k/day
    # free quota. Reads are the only meter that moves.
    est = estimate()
    assert est["requests_per_day"] == 137.5
    assert est["reads_per_day"] == 55_669.5
    assert est["writes_per_day"] == 98.5
    assert est["run_requests"] == 4_125
    assert est["firestore_reads"] == 1_670_085
    assert est["firestore_writes"] == 2_955
    assert est["billable"]["run_requests"] == 0
    assert est["billable"]["run_vcpu_seconds"] == 0
    assert est["billable"]["run_gib_seconds"] == 0
    assert est["billable"]["firestore_writes"] == 0
    assert est["billable"]["firestore_reads"] == (55_669.5 - 50_000) * 30
    assert est["total_usd"] == pytest.approx(0.0510, abs=0.0001)


def test_volume_arithmetic_for_one_of_each_request():
    # T=10, H=20, R=5: checkout 2+H+R=27, return 2, reserve 27,
    # cancel 2, create tool 1, catalogue T+H+R=35, tool detail
    # 1+H+R=26, hire list T+H=30, reservation list R=5,
    # reservation detail 1.
    a = Assumptions(
        checkouts_per_day=1,
        checkouts_fulfilling_reservation_per_day=1,
        returns_per_day=1,
        reservations_per_day=1,
        reservation_cancels_per_day=1,
        tools_created_per_day=1,
        catalogue_requests_per_day=1,
        tool_detail_requests_per_day=1,
        hire_list_requests_per_day=1,
        reservation_list_requests_per_day=1,
        reservation_detail_requests_per_day=1,
        avg_tool_docs=10,
        avg_hire_docs=20,
        avg_reservation_docs=5,
        days=1,
        request_seconds=1.0,
    )
    est = estimate(a)
    assert est["reads_per_day"] == 27 + 2 + 27 + 2 + 1 + 35 + 26 + 30 + 5 + 1
    # Checkout writes hire + version bump + fulfilled reservation
    # (3); return, reserve and cancel each write doc + bump (2);
    # creating a tool writes 1.
    assert est["writes_per_day"] == 3 + 2 + 2 + 2 + 1
    assert est["run_requests"] == 10
    assert est["vcpu_seconds"] == 10.0  # 1 CPU in deploy.sh
    assert est["gib_seconds"] == 2.5  # 256Mi in deploy.sh


def test_catalogue_is_the_most_expensive_request():
    only = {**ZERO_TRAFFIC, "days": 1}
    catalogue = estimate(Assumptions(
        **{**only, "catalogue_requests_per_day": 1}))
    checkout = estimate(Assumptions(
        **{**only, "checkouts_per_day": 1}))
    hire_list = estimate(Assumptions(
        **{**only, "hire_list_requests_per_day": 1}))
    returned = estimate(Assumptions(
        **{**only, "returns_per_day": 1}))
    assert catalogue["reads_per_day"] == 250 + 300 + 120
    assert checkout["reads_per_day"] == 2 + 300 + 120
    assert hire_list["reads_per_day"] == 250 + 300
    # A return streams nothing: two gets, however big history gets.
    assert returned["reads_per_day"] == 2
    assert catalogue["reads_per_day"] > checkout["reads_per_day"]


def test_retained_history_not_traffic_drives_the_bill():
    # Same library, same traffic, ~five months of undeleted
    # returned hires and reservations later: the assumed cost
    # grows ~73x on history alone.
    library = estimate(SCENARIOS["library"])
    grown = estimate(SCENARIOS["grown"])
    assert grown["run_requests"] == library["run_requests"]
    assert grown["firestore_writes"] == library["firestore_writes"]
    assert grown["reads_per_day"] == 464_269.5
    assert grown["total_usd"] == pytest.approx(3.7284, abs=0.0001)
    assert grown["total_usd"] > 50 * library["total_usd"]


def test_large_scenario_shows_queries_must_be_scoped_first():
    est = estimate(SCENARIOS["large"])
    assert est["requests_per_day"] == 687.5
    assert est["reads_per_day"] == 1_389_547.5
    assert est["total_usd"] == pytest.approx(12.0559, abs=0.0001)
    # Even there, compute and writes stay inside the assumed
    # free allowances: reads are the only meter that moves.
    assert est["billable"]["run_requests"] == 0
    assert est["billable"]["run_vcpu_seconds"] == 0
    assert est["billable"]["firestore_writes"] == 0


def test_zero_traffic_is_zero_everywhere():
    est = estimate(Assumptions(**ZERO_TRAFFIC))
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
        **{**ZERO_TRAFFIC, "checkouts_per_day": 1},
        avg_tool_docs=0, avg_hire_docs=0, avg_reservation_docs=0,
        days=1, request_seconds=1.0, free=NO_FREE,
        rates=Rates(
            run_request_per_million=1_000_000.0,  # $1 per request
            run_vcpu_second=1.0,
            run_gib_second=4.0,
            firestore_read_per_100k=100_000.0,  # $1 per read
            firestore_write_per_100k=100_000.0,  # $1 per write
        ),
    )
    est = estimate(a)
    # 1 request, 1 vCPU-second, 0.25 GiB-seconds, 2 reads (tool
    # get + hire get; the collections are empty), 2 writes
    # (hire + version bump).
    assert est["cost_usd"] == {
        "run_requests": 1.0,
        "run_vcpu_seconds": 1.0,
        "run_gib_seconds": 1.0,
        "firestore_reads": 2.0,
        "firestore_writes": 2.0,
    }
    assert est["total_usd"] == 7.0


def test_invalid_assumptions_are_rejected():
    with pytest.raises(ValueError, match="checkouts_per_day"):
        Assumptions(checkouts_per_day=-1)
    with pytest.raises(ValueError, match="avg_hire_docs"):
        Assumptions(avg_hire_docs=-1)
    with pytest.raises(
            ValueError, match="checkouts_fulfilling_reservation_per_day"):
        Assumptions(
            checkouts_per_day=1,
            checkouts_fulfilling_reservation_per_day=2)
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
    assert "$0.0510/month" in report


def test_cli_runs_scenarios(capsys):
    assert main([]) == 0
    out = capsys.readouterr().out
    assert "ToolHireApi monthly cost estimate [library]" in out
    assert "1,670,085" in out
    assert main(["--scenario", "grown"]) == 0
    out = capsys.readouterr().out
    assert "[grown]" in out
    assert "$3.7284/month" in out
