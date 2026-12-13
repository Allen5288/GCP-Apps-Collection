"""Tests for deploy.sh — Scheduler + IAM wiring (day 4).

These run deploy.sh in --dry-run mode (prints every gcloud
command, executes none) and assert on what it would do. The
assertions that matter: the HTTP scan is not public, Scheduler
presents the runtime account via OIDC, the sender deploys with
--retry (sender.py raises on transient failures precisely so
Pub/Sub redelivers), and IAM grants stay least-privilege.
"""

import os
import subprocess
from pathlib import Path

CASE_DIR = Path(__file__).resolve().parent.parent
DEPLOY_SH = CASE_DIR / "deploy.sh"


def run_deploy(*args, env_extra=None):
    env = {k: v for k, v in os.environ.items() if k not in ("PROJECT_ID",)}
    env.update(env_extra or {})
    return subprocess.run(
        ["bash", str(DEPLOY_SH), *args],
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
    )


def dry_run_output():
    result = run_deploy("--dry-run", env_extra={"PROJECT_ID": "demo-project"})
    assert result.returncode == 0, result.stderr
    return result.stdout


def test_deploy_script_is_bash_runnable_and_strict():
    # Web uploads cannot preserve the executable bit, so assert
    # bash-runnability (shebang + strict mode + syntax), not X_OK.
    text = DEPLOY_SH.read_text()
    assert text.startswith("#!/usr/bin/env bash")
    assert "set -euo pipefail" in text
    result = subprocess.run(
        ["bash", "-n", str(DEPLOY_SH)], capture_output=True, text=True
    )
    assert result.returncode == 0, result.stderr


def test_project_id_is_required():
    result = run_deploy("--dry-run")
    assert result.returncode == 1
    assert "PROJECT_ID is required" in result.stderr


def test_scan_is_authenticated_and_sender_retries():
    out = dry_run_output()
    deploy_lines = [
        line for line in out.splitlines() if "gcloud functions deploy" in line
    ]
    # Each deploy is one printed command; check by function name.
    scan = next(line for line in out.split("gcloud functions deploy") if "send-booking-reminders" in line[:80])
    sender = next(line for line in out.split("gcloud functions deploy") if "deliver-booking-reminder" in line[:80])
    assert "--trigger-http" in scan
    assert "--no-allow-unauthenticated" in scan
    assert "--entry-point send_booking_reminders" in scan
    assert "--trigger-topic booking-reminders" in sender
    assert "--entry-point deliver_booking_reminder" in sender
    assert "--retry" in sender
    assert deploy_lines  # sanity: commands were printed, not run


def test_scheduler_job_oidc_every_15_minutes_sydney():
    out = dry_run_output()
    assert "gcloud scheduler jobs create http booking-reminders-scan" in out
    assert "--schedule */15 * * * *" in out
    assert "--time-zone Australia/Sydney" in out
    assert (
        "--oidc-service-account-email "
        "booking-reminders-runner@demo-project.iam.gserviceaccount.com"
    ) in out


def test_iam_is_least_privilege():
    out = dry_run_output()
    assert "--role=roles/datastore.user" in out
    assert "--role=roles/pubsub.publisher" in out
    assert "--role=roles/run.invoker" in out
    for broad in ("roles/owner", "roles/editor", "roles/pubsub.admin",
                  "roles/datastore.owner", "allUsers"):
        assert broad not in out


def test_region_defaults_to_sydney_and_no_real_project_baked_in():
    out = dry_run_output()
    assert "australia-southeast1" in out
    text = DEPLOY_SH.read_text()
    assert "demo-project" not in text
