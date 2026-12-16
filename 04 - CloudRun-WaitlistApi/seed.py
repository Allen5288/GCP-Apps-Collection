"""Seed data + local smoke check for the offer flow (day 2).

Run the real server in one terminal:
    WAITLIST_USE_LOCAL=1 python main.py
then seed and walk the offer flow against it:
    python seed.py            # uses http://localhost:8080
No GCP credentials: the local store is in-memory, so restarting
the server clears the seed.
"""
from __future__ import annotations

import json
import os
import sys
import urllib.request
from datetime import date, timedelta

BASE = os.environ.get("WAITLIST_BASE", "http://localhost:8080")
PREFERRED = (date.today() + timedelta(days=3)).isoformat()
PEOPLE = [
    {"name": "Ana Example", "email": "ana@example.com"},
    {"name": "Ben Example", "email": "ben@example.com"},
    {"name": "Cid Example", "email": "cid@example.com"},
]


def call(method: str, path: str, body: dict | None = None) -> tuple[int, dict]:
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(
        BASE + path, data=data, method=method,
        headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=5) as res:
            return res.status, json.loads(res.read())
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read())


def main() -> int:
    ids = []
    for person in PEOPLE:
        status, body = call("POST", "/waitlist", {
            **person, "service": "physio", "preferred_date": PREFERRED})
        print("join", person["name"], status, "position", body.get("position"))
        ids.append(body["id"])
    status, body = call("POST", f"/waitlist/{ids[0]}/offer", {"expires_in_minutes": 120})
    print("offer head", status, body.get("status"), "expires", body.get("offer_expires_at"))
    status, body = call("POST", f"/waitlist/{ids[0]}/decline", {})
    print("decline", status, "next is", (body.get("next") or {}).get("name"))
    status, body = call("POST", f"/waitlist/{ids[1]}/offer", {})
    print("offer next", status, body.get("status"))
    status, body = call("POST", f"/waitlist/{ids[1]}/accept", {})
    print("accept", status, body.get("status"))
    ok = body.get("status") == "booked"
    print("smoke", "ok" if ok else "FAILED")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
