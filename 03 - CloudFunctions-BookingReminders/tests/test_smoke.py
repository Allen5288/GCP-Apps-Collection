"""End-to-end smoke tests for the BookingReminders case (day 2).

The seed is built relative to the wall clock here (not a fixed
``now``), because the HTTP entry point reads the real clock — a
fixed-time seed would be in the past by the time the handler runs.
The exact-boundary bookings stay on the right side of their window:
the handler runs milliseconds after the seed, so "exactly 24h away"
is 24h minus a few milliseconds, still inside the 24h window.

The last test starts the real Functions Framework server as a
subprocess and calls it over HTTP twice — the second call must send
nothing, which only holds because the local-mode store is one per
process (see ``main._default_store``). It skips cleanly when
functions-framework is not installed; ``pip install -r
requirements.txt`` provides it. Run:
python -m pytest tests/test_smoke.py -v
"""

import json
import os
import shutil
import socket
import subprocess
import time
import urllib.request
from pathlib import Path

import pytest

import main
import seed

CASE_DIR = Path(__file__).resolve().parent.parent


class _FakeRequest:
    """Minimal stand-in for a functions-framework HTTP request."""

    headers = {}
    remote_addr = "127.0.0.1"


def _seeded_store_and_publisher():
    store = main.InMemoryStore()
    seed.seed_store(store)  # relative to the wall clock
    return store, main.LocalPublisher()


def test_smoke_scan_sends_each_due_window_once():
    store, publisher = _seeded_store_and_publisher()
    body, status, headers = main.send_booking_reminders(
        _FakeRequest(), store=store, publisher=publisher
    )
    assert status == 200
    assert headers == {"Content-Type": "application/json"}
    summary = json.loads(body)
    assert summary == {
        "sent": 4,
        "skipped": 3,
        "errors": 0,
        "skip_reasons": {
            "cancelled": 1,
            "completed": 1,
            "not-confirmed": 1,
        },
    }
    windows = {item["booking_id"]: item["window"] for item in publisher.published}
    assert windows == {
        "bk-seed-24h": "24h",
        "bk-seed-2h": "2h",
        "bk-seed-24h-edge": "24h",
        "bk-seed-2h-edge": "2h",
    }
    assert set(store.recorded) == {
        "bk-seed-24h__24h",
        "bk-seed-2h__2h",
        "bk-seed-24h-edge__24h",
        "bk-seed-2h-edge__2h",
    }


def test_smoke_second_run_sends_nothing():
    store, publisher = _seeded_store_and_publisher()
    main.send_booking_reminders(_FakeRequest(), store=store, publisher=publisher)
    body, status, _headers = main.send_booking_reminders(
        _FakeRequest(), store=store, publisher=publisher
    )
    assert status == 200
    summary = json.loads(body)
    assert summary["sent"] == 0
    assert summary["skipped"] == 7
    assert summary["errors"] == 0
    assert summary["skip_reasons"] == {
        "already-sent": 4,
        "cancelled": 1,
        "completed": 1,
        "not-confirmed": 1,
    }
    # Exactly once per window: the second run published nothing new.
    assert len(publisher.published) == 4


def test_smoke_published_payload_matches_record():
    store, publisher = _seeded_store_and_publisher()
    main.send_booking_reminders(_FakeRequest(), store=store, publisher=publisher)
    for item in publisher.published:
        # One dict serves both sides — the Pub/Sub payload and the
        # Firestore reminder document can never disagree.
        assert store.recorded[item["reminder_key"]] == item
        assert item["status"] == "pending"


def test_local_default_store_seeds_from_file_and_dedupes_across_calls(
    tmp_path, monkeypatch
):
    seed_file = tmp_path / "seed_bookings.json"
    seed.write_seed_file(str(seed_file))
    monkeypatch.setenv("BOOKING_REMINDERS_USE_LOCAL", "1")
    monkeypatch.setenv("BOOKING_REMINDERS_SEED_FILE", str(seed_file))
    main._reset_local_store()
    try:
        first = json.loads(
            main.send_booking_reminders(_FakeRequest())[0]
        )
        assert first["sent"] == 4
        assert first["skipped"] == 3
        second = json.loads(
            main.send_booking_reminders(_FakeRequest())[0]
        )
        assert second["sent"] == 0
        assert second["skipped"] == 7
        assert second["skip_reasons"]["already-sent"] == 4
    finally:
        main._reset_local_store()


def test_seed_file_must_be_a_list_of_bookings(tmp_path):
    bad_object = tmp_path / "object.json"
    bad_object.write_text('{"not": "a list"}', encoding="utf-8")
    with pytest.raises(ValueError, match="must contain a JSON list"):
        main._load_seed_bookings(str(bad_object))
    bad_items = tmp_path / "items.json"
    bad_items.write_text('["bk-seed-24h"]', encoding="utf-8")
    with pytest.raises(ValueError, match="must contain a JSON list"):
        main._load_seed_bookings(str(bad_items))


def test_missing_seed_file_raises(tmp_path):
    with pytest.raises(FileNotFoundError):
        main._load_seed_bookings(str(tmp_path / "no-such-file.json"))


def _free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _wait_for_port(port, timeout=30):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=1):
                return True
        except OSError:
            time.sleep(0.25)
    return False


def _get_summary(port):
    with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=10) as resp:
        assert resp.status == 200
        return json.loads(resp.read().decode("utf-8"))


def test_framework_server_end_to_end(tmp_path):
    """The real Functions Framework server, seeded, called twice.

    Skips when functions-framework is not installed. The seed file is
    written just before the server starts, so its start times are
    fresh; the server loads it once (first request) and the second
    request must send nothing — the per-process local store is what
    makes that true.
    """
    if shutil.which("functions-framework") is None:
        pytest.skip(
            "functions-framework not installed; pip install -r requirements.txt"
        )
    seed_file = tmp_path / "seed_bookings.json"
    seed.write_seed_file(str(seed_file))
    env = dict(os.environ)
    env["BOOKING_REMINDERS_USE_LOCAL"] = "1"
    env["BOOKING_REMINDERS_SEED_FILE"] = str(seed_file)
    port = _free_port()
    proc = subprocess.Popen(
        [
            "functions-framework",
            "--target",
            "send_booking_reminders",
            "--port",
            str(port),
        ],
        cwd=str(CASE_DIR),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    server_log = ""
    try:
        assert _wait_for_port(port), "functions-framework did not start"
        first = _get_summary(port)
        assert first["sent"] == 4, f"first scan: {first}"
        assert first["skipped"] == 3
        assert first["errors"] == 0
        second = _get_summary(port)
        assert second["sent"] == 0, f"second scan re-sent: {second}"
        assert second["skipped"] == 7
        assert second["skip_reasons"]["already-sent"] == 4
    finally:
        proc.terminate()
        try:
            server_log, _ = proc.communicate(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            server_log, _ = proc.communicate(timeout=10)
    if proc.returncode not in (0, -15, None):
        pytest.fail(
            f"functions-framework exited with {proc.returncode}:\n"
            f"{server_log[-2000:]}"
        )


def test_scripts_smoke_test_expected_summaries():
    """The standalone scripts/smoke_test.py must compute its expectations.

    Regression test: the script defines its own ``main()`` entry point,
    so importing the case module as plain ``main`` is shadowed and
    ``_expected_summaries()`` raised AttributeError. It now imports the
    case module under an alias; this test loads the script as a module
    and runs the function it uses to check the server against.
    """
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "booking_reminders_smoke_script",
        CASE_DIR / "scripts" / "smoke_test.py",
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    first, second = module._expected_summaries()
    assert first["sent"] == 4
    assert first["skipped"] == 3
    assert first["errors"] == 0
    assert first["skip_reasons"] == {
        "cancelled": 1,
        "completed": 1,
        "not-confirmed": 1,
    }
    assert second["sent"] == 0
    assert second["skipped"] == 7
    assert second["skip_reasons"]["already-sent"] == 4
