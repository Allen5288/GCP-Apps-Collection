"""load_test_sketch.py — a load-test sketch for the register API.

A sketch, not a benchmark: it sends N unique signups at the
function and reports what came back — how many 202s, how many
409s, how many errors, and the p50/p95 latency from its own
timings. It does not prove the function handles production load;
it proves the shape works under a little concurrency and gives
Allen numbers to compare against the cost notes in the README
before pointing real traffic at it.

Stdlib only (``urllib`` + ``concurrent.futures``) — no extra
dependencies, the same rule as the rest of the case. It reads
its target from the environment:

- ``BASE_URL`` — the register endpoint (the HTTP trigger URL
  from ``deploy.sh`` output, e.g.
  ``https://australia-southeast1-<project>.cloudfunctions.net/register-user``).
  Required, unless ``--dry-run`` is given.
- ``API_KEY`` — optional. The function as deployed has no API
  key auth, so this is normally unset and no header is sent. It
  is only here so the same sketch works against an endpoint
  fronted by API Gateway or Cloud Endpoints later: when set, it
  is sent as ``X-Api-Key``.

Usage:

    # Against the local stub — no GCP, no credentials, safe to run anywhere:
    python load_test_sketch.py --dry-run
    python load_test_sketch.py --dry-run --count 100 --workers 10

    # Against a deployed function — only when you mean it:
    BASE_URL=https://...cloudfunctions.net/register-user \
        python load_test_sketch.py --count 50 --workers 5

    # A second run against the same deployment returns 409s, not
    # 202s: the sketch uses the same email addresses each run
    # (``loadtest-00001@example.com`` ...), and the email is the
    # document id, so a re-run is a duplicate signup by design.
    # That is the 409 path being exercised, not a failure — the
    # summary counts 202s and 409s separately for exactly this
    # reason. Use a fresh ``--prefix`` for a clean run.

The stub (``--dry-run``) is a tiny ``http.server`` in this file
that mimics the real function's status codes: 202 for a new
email, 409 for one it has already seen, 400 for a bad body. It
is not the function — it does not touch Firestore or Pub/Sub —
it exists so the sketch itself (the concurrency, the counting,
the percentiles) can be exercised and tested without GCP.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import json
import math
import os
import sys
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


def _percentile(sorted_values: list[float], pct: float) -> float:
    """Nearest-rank percentile: the value at rank ceil(pct * n).
    Returns 0.0 for an empty list — no timings, no percentile."""
    if not sorted_values:
        return 0.0
    rank = max(1, math.ceil(pct * len(sorted_values)))
    return sorted_values[min(rank, len(sorted_values)) - 1]


def _signup(base_url: str, email: str, name: str, api_key: str, timeout: float):
    """One signup. Returns (status, latency_seconds, error).

    ``status`` is the HTTP status (202, 409, 400, ...) or 0 when
    the request never got an answer (network error, timeout) —
    those are counted separately as errors, not as a status.
    """
    body = json.dumps({"name": name, "email": email}).encode("utf-8")
    request = urllib.request.Request(
        base_url,
        data=body,
        method="POST",
        headers={"Content-Type": "application/json"},
    )
    if api_key:
        request.add_header("X-Api-Key", api_key)
    started = time.perf_counter()
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            response.read()
            return response.status, time.perf_counter() - started, None
    except urllib.error.HTTPError as exc:
        return exc.code, time.perf_counter() - started, None
    except Exception as exc:  # noqa: BLE001 — any transport failure is an error
        return 0, time.perf_counter() - started, f"{type(exc).__name__}: {exc}"


def run_load_test(
    base_url: str,
    count: int = 20,
    workers: int = 5,
    api_key: str = "",
    timeout: float = 10.0,
    prefix: str = "loadtest",
) -> dict:
    """Send ``count`` unique signups concurrently, return the summary.

    The summary is plain data, so a caller can print it, log it,
    or assert on it: total sent, a count per HTTP status, the
    error count with the first few error messages, and the p50 /
    p95 latency in milliseconds from the sketch's own timings
    (client-side: network + function time, not server-side
    execution time alone).
    """
    emails = [f"{prefix}-{i + 1:05d}@example.com" for i in range(count)]
    results = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [
            pool.submit(_signup, base_url, email, "Load Test", api_key, timeout)
            for email in emails
        ]
        for future in concurrent.futures.as_completed(futures):
            results.append(future.result())

    by_status: dict[int, int] = {}
    latencies: list[float] = []
    errors: list[str] = []
    for status, latency, error in results:
        by_status[status] = by_status.get(status, 0) + 1
        latencies.append(latency)
        if error:
            errors.append(error)
    latencies.sort()
    return {
        "sent": len(results),
        "by_status": by_status,
        "errors": len(errors),
        "error_samples": errors[:5],
        "p50_ms": round(_percentile(latencies, 0.5) * 1000, 1),
        "p95_ms": round(_percentile(latencies, 0.95) * 1000, 1),
    }


# --- The stub: a local stand-in for the real function. ------------------


def _stub_handler_class():
    """An http.server handler that mimics the register function's
    status codes: 202 for a new email, 409 for a repeat, 400 for
    a body that is not a JSON object with a name and an email.
    The seen set lives on the server, so two runs against the
    same stub show the 409 path."""

    class StubHandler(BaseHTTPRequestHandler):
        def log_message(self, *args):  # keep the sketch output clean
            pass

        def do_POST(self):  # noqa: N802 — http.server names it this way
            length = int(self.headers.get("Content-Length") or 0)
            try:
                body = json.loads(self.rfile.read(length) or b"{}")
            except (ValueError, UnicodeDecodeError):
                body = None
            if not isinstance(body, dict) or not body.get("name") or "@" not in str(body.get("email", "")):
                self._reply(400, {"error": "a valid email is required"})
                return
            email = str(body["email"]).strip().lower()
            if email in self.server.seen:  # type: ignore[attr-defined]
                self._reply(409, {"error": "email already registered"})
                return
            self.server.seen.add(email)  # type: ignore[attr-defined]
            self._reply(202, {"email": email, "status": "pending"})

        def _reply(self, status: int, payload: dict):
            data = json.dumps(payload).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    return StubHandler


def stub_server():
    """Start the stub on an ephemeral localhost port. Returns
    (server, url) — the caller must call ``server.shutdown()``
    when done."""
    server = ThreadingHTTPServer(("127.0.0.1", 0), _stub_handler_class())
    server.seen = set()  # type: ignore[attr-defined]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, f"http://127.0.0.1:{server.server_address[1]}"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Load-test sketch for the GCP register API."
    )
    parser.add_argument("--base-url", default=os.environ.get("BASE_URL", ""),
                        help="register endpoint URL (or BASE_URL env var)")
    parser.add_argument("--api-key", default=os.environ.get("API_KEY", ""),
                        help="sent as X-Api-Key when set (or API_KEY env var)")
    parser.add_argument("--count", type=int, default=20,
                        help="unique signups to send (default 20)")
    parser.add_argument("--workers", type=int, default=5,
                        help="concurrent workers (default 5)")
    parser.add_argument("--prefix", default="loadtest",
                        help="email prefix, e.g. loadtest-00001@example.com")
    parser.add_argument("--dry-run", action="store_true",
                        help="run against the local stub instead of a real URL")
    args = parser.parse_args(argv)

    server = None
    base_url = args.base_url
    if args.dry_run:
        server, base_url = stub_server()
        print(f"dry run against local stub {base_url}")
    if not base_url:
        print("BASE_URL is required (or use --dry-run)", file=sys.stderr)
        return 2
    if args.count < 1 or args.workers < 1:
        print("--count and --workers must be at least 1", file=sys.stderr)
        return 2

    try:
        summary = run_load_test(
            base_url,
            count=args.count,
            workers=args.workers,
            api_key=args.api_key,
            prefix=args.prefix,
        )
    finally:
        if server is not None:
            server.shutdown()

    print(f"sent {summary['sent']} signups to {base_url}")
    for status, n in sorted(summary["by_status"].items()):
        label = {202: "accepted", 409: "duplicate"}.get(status, "other")
        print(f"  {status} ({label}): {n}")
    print(f"errors: {summary['errors']}")
    for sample in summary["error_samples"]:
        print(f"  {sample}")
    print(f"latency p50 {summary['p50_ms']} ms, p95 {summary['p95_ms']} ms")
    return 0 if summary["errors"] == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
