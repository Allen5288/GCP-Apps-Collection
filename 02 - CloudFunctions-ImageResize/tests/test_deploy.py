"""Tests for deploy.sh — the ImageResize deploy + --retry wiring.

Stdlib only, plus pytest: these tests never import main.py or
resize.py and never touch GCP. They run deploy.sh in --dry-run
mode (which prints every gcloud command and executes none of
them) and assert on what it would do: the deploy command carries
--retry, the IAM grants are least-privilege, and missing config
fails loudly. That is the whole point of commit 4 — the retry
only exists if the deploy actually passes --retry, so the test
proves the flag is in the command the script would run, not just
mentioned in a comment.
"""

import os
import subprocess
from pathlib import Path

import pytest

CASE_DIR = Path(__file__).resolve().parent.parent
DEPLOY_SH = CASE_DIR / "deploy.sh"
BASH = "/bin/bash"

BASE_ENV = {
    "PROJECT_ID": "test-project",
    "IMAGE_RESIZE_BUCKET": "test-photo-bucket",
}


def run_deploy(*args, env_extra=None, env_override=None, path=None):
    """Run deploy.sh with a controlled environment.

    env_override replaces BASE_ENV entirely (use {} for neither
    variable set); env_extra adds to BASE_ENV. path, when given,
    replaces PATH — pass an empty dir to prove dry-run needs no
    external command at all, or a dir holding a trap gcloud to
    prove dry-run never calls it.
    """
    env = dict(os.environ)
    env.pop("PROJECT_ID", None)
    env.pop("IMAGE_RESIZE_BUCKET", None)
    env.pop("REGION", None)
    env.pop("FUNCTION_NAME", None)
    env.pop("SERVICE_ACCOUNT_NAME", None)
    base = BASE_ENV if env_override is None else env_override
    env.update(base)
    if env_extra:
        env.update(env_extra)
    if path is not None:
        env["PATH"] = path
    return subprocess.run(
        [BASH, str(DEPLOY_SH), *args],
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
    )


def deploy_command_lines(output):
    """The printed gcloud functions deploy line(s) from dry-run."""
    return [
        line
        for line in output.splitlines()
        if line.startswith("+ gcloud functions deploy")
    ]


def test_deploy_script_exists_and_is_strict():
    # Commit 5 — this test used to assert os.access(DEPLOY_SH,
    # os.X_OK), i.e. that deploy.sh carries the executable bit.
    # That failed in CI on PR #15 (84/85): files created through
    # the GitHub web UI are uploaded WITHOUT the executable bit,
    # so git records deploy.sh as mode 100644 and the bit is
    # absent in the CI checkout. The bit is a property of how the
    # file was uploaded, not of whether the script is correct —
    # so this test must not depend on it. What matters is that
    # the script is runnable: a bash shebang, strict mode, and
    # clean syntax. The deploy itself runs as `bash deploy.sh`
    # (and CI invokes it through bash too), never by relying on
    # the bit; anyone who wants ./deploy.sh to work locally runs
    # `chmod +x deploy.sh` once.
    assert DEPLOY_SH.is_file()
    text = DEPLOY_SH.read_text()
    assert text.splitlines()[0] in ("#!/usr/bin/env bash", "#!/bin/bash")
    assert "set -euo pipefail" in text
    result = subprocess.run(
        [BASH, "-n", str(DEPLOY_SH)],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr


def test_deploy_script_syntax_clean():
    result = subprocess.run(
        [BASH, "-n", str(DEPLOY_SH)],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr


def test_dry_run_deploy_command_has_retry():
    result = run_deploy("--dry-run")
    assert result.returncode == 0, result.stderr
    lines = deploy_command_lines(result.stdout)
    assert len(lines) == 1
    deploy = lines[0]
    # The flag must be in the command itself, not only in a comment.
    assert " --retry " in deploy or deploy.endswith(" --retry")
    assert "--gen2" in deploy
    assert "--runtime python312" in deploy
    assert "--trigger-bucket test-photo-bucket" in deploy
    assert "--entry-point resize_image" in deploy
    assert "--region australia-southeast1" in deploy
    assert "--project test-project" in deploy
    assert "--service-account resize-image-runner@test-project.iam.gserviceaccount.com" in deploy
    assert "--source ." in deploy


def test_dry_run_honours_configured_project_region_bucket():
    result = run_deploy(
        "--dry-run",
        env_extra={
            "PROJECT_ID": "my-gcp-project",
            "IMAGE_RESIZE_BUCKET": "my-photo-bucket",
            "REGION": "europe-west1",
            "FUNCTION_NAME": "resize-image-eu",
        },
    )
    assert result.returncode == 0, result.stderr
    lines = deploy_command_lines(result.stdout)
    assert len(lines) == 1
    deploy = lines[0]
    assert "--project my-gcp-project" in deploy
    assert "--trigger-bucket my-photo-bucket" in deploy
    assert "--region europe-west1" in deploy
    assert "resize-image-eu" in deploy
    assert " --retry " in deploy or deploy.endswith(" --retry")


def test_dry_run_grants_least_privilege_iam():
    result = run_deploy("--dry-run")
    assert result.returncode == 0, result.stderr
    out = result.stdout
    sa = "resize-image-runner@test-project.iam.gserviceaccount.com"
    # Read the source: a compromised function must not delete or
    # administer anything.
    assert f"--member=serviceAccount:{sa}" in out
    assert "--role=roles/storage.objectViewer" in out
    # Write, but only under the two prefixes the handler uses.
    assert "--role=roles/storage.objectCreator" in out
    assert "objects/thumbs/" in out
    assert "objects/quarantine/" in out
    # No broad roles anywhere in the script, dry-run or real path.
    text = DEPLOY_SH.read_text()
    assert "roles/owner" not in text
    assert "roles/editor" not in text
    assert "roles/storage.admin" not in text
    assert "roles/storage.objectAdmin" not in text


def test_dry_run_needs_project_id():
    result = run_deploy("--dry-run", env_override={})
    assert result.returncode != 0
    assert "PROJECT_ID" in result.stderr


def test_dry_run_needs_bucket():
    result = run_deploy(
        "--dry-run", env_override={"PROJECT_ID": "test-project"}
    )
    assert result.returncode != 0
    assert "IMAGE_RESIZE_BUCKET" in result.stderr


def test_dry_run_needs_no_external_commands(tmp_path):
    # Empty PATH: dry-run must still exit 0, because it only uses
    # bash builtins until it prints commands. (The script resolves
    # its own directory with ${0%/*}, not dirname.)
    result = run_deploy("--dry-run", path=str(tmp_path))
    assert result.returncode == 0, result.stderr
    assert deploy_command_lines(result.stdout)


def test_dry_run_never_calls_gcloud(tmp_path):
    # A trap gcloud that fails loudly if invoked: dry-run must
    # never reach it.
    trap = tmp_path / "gcloud"
    trap.write_text('#!/bin/sh\necho "gcloud was called" >&2\nexit 99\n')
    trap.chmod(0o755)
    result = run_deploy("--dry-run", path=str(tmp_path))
    assert result.returncode == 0, result.stderr
    assert "gcloud was called" not in result.stderr
    assert deploy_command_lines(result.stdout)


def test_dry_run_says_nothing_was_executed():
    result = run_deploy("--dry-run")
    assert result.returncode == 0, result.stderr
    assert "no gcloud command was executed" in result.stdout


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-v"]))
