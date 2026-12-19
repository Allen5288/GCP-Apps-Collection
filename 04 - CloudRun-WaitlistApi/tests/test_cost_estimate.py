import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from cost_estimate import (  # noqa: E402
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


def test_clinic_defaults_cost_nothing_under_stated_assumptions():
    est = estimate()
    assert est["requests_per_day"] == 52
    assert est["reads_per_day"] == 20_942
    assert est["writes_per_day"] == 37
    assert est["run_requests"] == 1_560
    assert est["firestore_reads"] == 628_260
    assert est["total_usd"] == 0.0


def test_volume_arithmetic_for_one_of_each_request():
    # N=10 docs: join 2N+1, list 2N, cancel N+1, offer 3N+2,
    # accept/decline averaged at 1.5N+2.
    a = Assumptions(
        joins_per_day=1, list_requests_per_day=1, cancels_per_day=1,
        offers_per_day=1, accept_decline_per_day=1,
        expiry_writes_per_day=0, avg_collection_docs=10, days=1,
        request_seconds=1.0,
    )
    est = estimate(a)
    assert est["reads_per_day"] == 21 + 20 + 11 + 32 + 17
    assert est["writes_per_day"] == 4  # list writes nothing of its own
    assert est["run_requests"] == 5
    assert est["vcpu_seconds"] == 5.0  # 1 CPU in deploy.sh
    assert est["gib_seconds"] == 1.25  # 256Mi in deploy.sh


def test_offer_is_the_most_expensive_request():
    only = dict(
        joins_per_day=0, list_requests_per_day=0, cancels_per_day=0,
        offers_per_day=0, accept_decline_per_day=0,
        expiry_writes_per_day=0, avg_collection_docs=100, days=1,
    )
    offer = estimate(Assumptions(**{**only, "offers_per_day": 1}))
    join = estimate(Assumptions(**{**only, "joins_per_day": 1}))
    listing = estimate(Assumptions(**{**only, "list_requests_per_day": 1}))
    assert offer["reads_per_day"] == 302
    assert join["reads_per_day"] == 201
    assert listing["reads_per_day"] == 200


def test_collection_size_not_request_count_drives_reads():
    # Same traffic, twice the retained history: reads follow the
    # collection, because every request streams all of it.
    small = estimate(Assumptions(avg_collection_docs=200))
    large = estimate(Assumptions(avg_collection_docs=400))
    assert small["reads_per_day"] == 20_942
    assert large["reads_per_day"] == 41_842
    assert large["run_requests"] == small["run_requests"]


def test_retained_history_eventually_crosses_the_free_tier():
    # Nothing deletes booked/cancelled/expired entries, so a
    # collection left to grow to 5,000 docs bills for reads even
    # though clinic traffic never changed.
    est = estimate(Assumptions(avg_collection_docs=5_000))
    assert est["reads_per_day"] == 522_542
    assert est["billable"]["firestore_reads"] == (522_542 - 50_000) * 30
    assert est["cost_usd"]["firestore_reads"] > 0
    assert est["total_usd"] > 0


def test_zero_traffic_is_zero_everywhere():
    a = Assumptions(
        joins_per_day=0, list_requests_per_day=0, cancels_per_day=0,
        offers_per_day=0, accept_decline_per_day=0,
        expiry_writes_per_day=0,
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
        joins_per_day=1, list_requests_per_day=0, cancels_per_day=0,
        offers_per_day=0, accept_decline_per_day=0,
        expiry_writes_per_day=0, avg_collection_docs=0, days=1,
        request_seconds=1.0, free=NO_FREE,
        rates=Rates(
            run_request_per_million=1_000_000.0,  # $1 per request
            run_vcpu_second=1.0,
            run_gib_second=4.0,
            firestore_read_per_100k=100_000.0,  # $1 per read
            firestore_write_per_100k=100_000.0,  # $1 per write
        ),
    )
    est = estimate(a)
    # 1 request, 1 vCPU-second, 0.25 GiB-seconds, 1 read (the get;
    # the collection is empty), 1 write.
    assert est["cost_usd"] == {
        "run_requests": 1.0,
        "run_vcpu_seconds": 1.0,
        "run_gib_seconds": 1.0,
        "firestore_reads": 1.0,
        "firestore_writes": 1.0,
    }
    assert est["total_usd"] == 5.0


def test_invalid_assumptions_are_rejected():
    with pytest.raises(ValueError, match="joins_per_day"):
        Assumptions(joins_per_day=-1)
    with pytest.raises(ValueError, match="avg_collection_docs"):
        Assumptions(avg_collection_docs=-1)
    with pytest.raises(ValueError, match="days"):
        Assumptions(days=0)
    with pytest.raises(ValueError, match="cpu"):
        Assumptions(cpu=0)


def test_report_states_its_assumptions():
    a = Assumptions()
    report = format_report(a, estimate(a))
    assert "assumptions to verify" in report
    assert "not measured" in report
    assert "$0.0000/month" in report


def test_cli_runs_with_defaults(capsys):
    assert main([]) == 0
    out = capsys.readouterr().out
    assert "WaitlistApi monthly cost estimate" in out
    assert "628,260" in out
