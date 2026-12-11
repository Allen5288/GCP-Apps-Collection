"""Local smoke test for the BookingReminders case (day 2).

Starts the real Functions Framework server as a subprocess, seeded
with the fictional bookings from ``seed.py``, calls the HTTP entry
point twice over ``http://127.0.0.1:<port>/``, and checks the
summaries: the first call sends 4 reminders (one per due window)
and skips 3, the second call sends nothing — exactly-once per window
through the real server, not just in-process. Everything runs
against the in-memory fakes; no GCP project, credentials or network.

Usage (from the case folder)::

    python seed.py --out seed_bookings.json
    BOOKING_REMINDERS_USE_LOCAL=1 BOOKING_REMINDERS_SEED_FILE=seed_bookings.json \\
        python scripts/smoke_test.py
    # or, with the seed file path as an argument:
    python scripts/smoke_test.py --seed-file seed_bookings.json

The expected summaries are computed in-process first (seed + scan
against the fakes), then compared with what the server returns —
so the script checks the server against the rules, not against
numbers typed into the script. A ``--seed-file`` must have been
written just before the run (``python seed.py --out ...``): seed
bookings age in real time, so a file written an hour ago would put
the 1h-away booking in the past and the comparison would disagree.
With no ``--seed-file`` the script writes a fresh temp file itself.
Exit code 0 means the smoke test passed; 2 means
functions-framework is not installed (``pip install -r
requirements.txt``).
"""

import argparse
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import main as case_main  # noqa: E402  (aliased: this file defines its own main())
import seed  # noqa: E402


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
        if resp.status != 200:
            raise RuntimeError(f"server returned HTTP {resp.status}")
        return json.loads(resp.read().decode("utf-8"))


def _expected_summaries():
    """What two scans of the seed should return, computed in-process.

    Seeded and scanned against the wall clock, seconds before the
    server starts, so the boundary bookings sit on the same side of
    their windows for both runs.
    """
    now = datetime.now(timezone.utc)
    store = case_main.InMemoryStore()
    seed.seed_store(store, now)
    publisher = case_main.LocalPublisher()
    first = case_main.run_reminders(now, store, publisher)
    second = case_main.run_reminders(now, store, publisher)
    return first, second


def run_smoke_test(seed_file, port=None):
    """Start the server, call it twice, compare with the in-process run."""
    if shutil.which("functions-framework") is None:
        print(
            "functions-framework is not installed.\n"
            "Run: pip install -r requirements.txt\n"
            "then re-run this script.",
            file=sys.stderr,
        )
        return 2
    port = port or _free_port()
    expected_first, expected_second = _expected_summaries()
    env = dict(os.environ)
    env["BOOKING_REMINDERS_USE_LOCAL"] = "1"
    env["BOOKING_REMINDERS_SEED_FILE"] = str(seed_file)
    case_dir = Path(__file__).resolve().parent.parent
    proc = subprocess.Popen(
        [
            "functions-framework",
            "--target",
            "send_booking_reminders",
            "--port",
            str(port),
        ],
        cwd=str(case_dir),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    try:
        if not _wait_for_port(port):
            print(f"server did not start on port {port}", file=sys.stderr)
            return 1
        print(f"server up on http://127.0.0.1:{port}/ (seed: {seed_file})")
        first = _get_summary(port)
        print(f"scan 1: {first}")
        second = _get_summary(port)
        print(f"scan 2: {second}")
    finally:
        proc.terminate()
        try:
            server_log, _ = proc.communicate(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            server_log, _ = proc.communicate(timeout=10)
    ok = True
    for label, got, expected in (
        ("scan 1", first, expected_first),
        ("scan 2", second, expected_second),
    ):
        if got != expected:
            print(
                f"FAIL {label}: server returned {got}, expected {expected}",
                file=sys.stderr,
            )
            ok = False
    if proc.returncode not in (0, -15, None):
        print(
            f"FAIL server exited with {proc.returncode}:\n{server_log[-2000:]}",
            file=sys.stderr,
        )
        ok = False
    if ok:
        print(
            "PASS — first scan sent "
            f"{expected_first['sent']} reminders, second scan sent 0: "
            "exactly once per window, through the real Functions Framework."
        )
        return 0
    return 1


def _parse_args(argv=None):
    parser = argparse.ArgumentParser(
        description="Smoke-test send_booking_reminders under Functions Framework."
    )
    parser.add_argument(
        "--seed-file",
        default=None,
        help="seed JSON file (default: a fresh temp file from seed.py)",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=None,
        help="port for the test server (default: a free port)",
    )
    return parser.parse_args(argv)


def main(argv=None):
    args = _parse_args(argv)
    seed_file = args.seed_file
    temp_file = None
    if seed_file is None:
        handle, temp_file = tempfile.mkstemp(
            prefix="seed_bookings_", suffix=".json"
        )
        os.close(handle)
        seed_file = temp_file
        seed.write_seed_file(seed_file)
    try:
        return run_smoke_test(seed_file, args.port)
    finally:
        if temp_file is not None:
            os.unlink(temp_file)


if __name__ == "__main__":
    raise SystemExit(main())
