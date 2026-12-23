"""Tests for deploy.sh + Dockerfile — Cloud Run wiring (day 4).

These run deploy.sh in --dry-run mode (prints every gcloud
command, executes none) and assert on what it would do. The
assertions that matter: scale to zero in Sydney, a runtime
service account with roles/datastore.user and nothing broader,
the service private by default (the API has no app-level auth
yet), CLASSBOOKING_USE_LOCAL never set on the deployed service,
the classbooking_ collection prefix set so the generic names
cannot collide with other cases in the same project, and
bad config failing before anything is printed or run.
"""

import os
import subprocess
from pathlib import Path

CASE_DIR = Path(__file__).resolve().parent.parent
DEPLOY_SH = CASE_DIR / "deploy.sh"
DOCKERFILE = CASE_DIR / "Dockerfile"
BASH = "/bin/bash"  # absolute: the trap-gcloud test replaces PATH

# Variables deploy.sh reads; scrub them so a developer's shell
# cannot leak into a test, then set only what the test wants.
DEPLOY_VARS = (
    "PROJECT_ID", "REGION", "SERVICE_NAME", "SERVICE_ACCOUNT_NAME",
    "CLASSBOOKING_COLLECTION_PREFIX", "MEMORY", "CPU", "MAX_INSTANCES",
    "CONCURRENCY", "TIMEOUT", "ALLOW_UNAUTHENTICATED",
)


def run_deploy(*args, env_extra=None, path=None):
    env = {k: v for k, v in os.environ.items() if k not in DEPLOY_VARS}
    env.update(env_extra or {})
    if path is not None:
        env["PATH"] = path
    return subprocess.run(
        [BASH, str(DEPLOY_SH), *args],
        capture_output=True, text=True, env=env, timeout=30,
    )


def dry_run_output(env_extra=None):
    env = {"PROJECT_ID": "demo-project"}
    env.update(env_extra or {})
    result = run_deploy("--dry-run", env_extra=env)
    assert result.returncode == 0, result.stderr
    return result.stdout


def deploy_line(out):
    lines = [line for line in out.splitlines()
             if line.startswith("+ gcloud run deploy")]
    assert len(lines) == 1
    return lines[0]


def test_deploy_script_is_bash_runnable_and_strict():
    # Web uploads cannot preserve the executable bit, so assert
    # bash-runnability (shebang + strict mode + syntax), not X_OK.
    text = DEPLOY_SH.read_text()
    assert text.startswith("#!/usr/bin/env bash")
    assert "set -euo pipefail" in text
    result = subprocess.run(
        [BASH, "-n", str(DEPLOY_SH)], capture_output=True, text=True
    )
    assert result.returncode == 0, result.stderr


def test_project_id_is_required_and_validated():
    result = run_deploy("--dry-run")
    assert result.returncode == 1
    assert "PROJECT_ID is required" in result.stderr
    result = run_deploy("--dry-run", env_extra={"PROJECT_ID": "Bad_Project"})
    assert result.returncode == 1
    assert "PROJECT_ID" in result.stderr


def test_deploy_scales_to_zero_in_sydney():
    line = deploy_line(dry_run_output())
    assert "gcloud run deploy class-booking-api" in line
    assert "--source ." in line
    assert "--region australia-southeast1" in line
    assert "--min-instances 0" in line
    assert "--max-instances 5" in line
    assert "--port 8080" in line
    assert "--service-account class-booking-api-runner@demo-project.iam.gserviceaccount.com" in line
    assert "GCP_PROJECT=demo-project" in line
    assert "CLASSBOOKING_COLLECTION_PREFIX=classbooking_" in line
    # A deployed service must use Firestore, never the local store.
    assert "CLASSBOOKING_USE_LOCAL" not in line


def test_service_is_private_by_default():
    line = deploy_line(dry_run_output())
    assert "--no-allow-unauthenticated" in line
    assert "--allow-unauthenticated" not in line.replace(
        "--no-allow-unauthenticated", "")


def test_public_is_explicit_opt_in_with_warning():
    result = run_deploy("--dry-run", env_extra={
        "PROJECT_ID": "demo-project", "ALLOW_UNAUTHENTICATED": "1"})
    assert result.returncode == 0, result.stderr
    line = deploy_line(result.stdout)
    assert "--allow-unauthenticated" in line
    assert "--no-allow-unauthenticated" not in line
    assert "WARNING" in result.stderr


def test_iam_is_datastore_user_only():
    out = dry_run_output()
    assert "--role=roles/datastore.user" in out
    assert ("--member=serviceAccount:"
            "class-booking-api-runner@demo-project.iam.gserviceaccount.com") in out
    for broad in ("roles/owner", "roles/editor", "roles/datastore.owner",
                  "roles/run.admin", "roles/pubsub.", "roles/storage.",
                  "allUsers"):
        assert broad not in out


def test_bad_config_fails_before_any_command():
    for env, name in (
        ({"MAX_INSTANCES": "0"}, "MAX_INSTANCES"),
        ({"MAX_INSTANCES": "many"}, "MAX_INSTANCES"),
        ({"CONCURRENCY": "-1"}, "CONCURRENCY"),
        ({"ALLOW_UNAUTHENTICATED": "yes"}, "ALLOW_UNAUTHENTICATED"),
        ({"CLASSBOOKING_COLLECTION_PREFIX": "__reserved"},
         "CLASSBOOKING_COLLECTION_PREFIX"),
        ({"REGION": "Sydney!"}, "REGION"),
    ):
        result = run_deploy("--dry-run", env_extra={
            "PROJECT_ID": "demo-project", **env})
        assert result.returncode == 1, env
        assert name in result.stderr
        assert "gcloud run deploy" not in result.stdout


def test_region_and_service_overrides():
    line = deploy_line(dry_run_output(
        {"REGION": "europe-west1", "SERVICE_NAME": "class-booking-eu"}))
    assert "--region europe-west1" in line
    assert "gcloud run deploy class-booking-eu" in line


def test_dry_run_never_calls_gcloud(tmp_path):
    trap = tmp_path / "gcloud"
    trap.write_text('#!/bin/sh\necho "gcloud was called" >&2\nexit 99\n')
    trap.chmod(0o755)
    result = run_deploy("--dry-run",
                        env_extra={"PROJECT_ID": "demo-project"},
                        path=str(tmp_path))
    assert result.returncode == 0, result.stderr
    assert "gcloud was called" not in result.stderr
    assert "no gcloud command was executed" in result.stdout


def test_no_real_project_baked_in():
    assert "demo-project" not in DEPLOY_SH.read_text()


def test_dockerfile_is_slim_non_root_and_port_aware():
    text = DOCKERFILE.read_text()
    assert "FROM python:3.12-slim" in text
    assert "USER appuser" in text
    assert 'CMD ["python", "main.py"]' in text
    assert "COPY config.py main.py booking.py ." in text
    assert "requirements.txt" in text
    # Tests do not belong in the deployed image.
    assert "tests" not in text.split("COPY config.py")[1].splitlines()[0]
    ignore = (CASE_DIR / ".dockerignore").read_text()
    assert "tests/" in ignore and "deploy.sh" in ignore
