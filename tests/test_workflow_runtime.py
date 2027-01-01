"""Offline checks for the GitHub Actions rotation and one-poller configuration."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent


def test_workflow_fetches_drive_then_runs_single_local_bot() -> None:
    workflow = yaml.safe_load((ROOT / ".github/workflows/bot.yml").read_text(encoding="utf-8"))
    # PyYAML uses YAML 1.1, where the Actions key `on` is parsed as True.
    events = workflow[True]
    assert events["schedule"][0]["cron"] == "*/15 * * * *"
    assert "workflow_dispatch" in events
    assert workflow["concurrency"] == {
        "group": "telegram-bot-main",
        "cancel-in-progress": False,
    }
    assert workflow["permissions"]["contents"] == "read"
    assert workflow["permissions"]["actions"] == "write"
    job = workflow["jobs"]["run-bot"]
    assert int(job["timeout-minutes"]) < 360
    env = job["env"]
    assert env["MODEL_NAME"] == "gemma3:4b"
    assert env["KNOWLEDGE_SOURCE"] == "drive"
    assert env["ENABLE_CLOUD_API"] == "0"
    assert env["DROP_PENDING_UPDATES"] == "0"
    assert env["QUOTA_PERSIST"] == "0"
    assert int(env["BOT_JOB_MINUTES"]) < int(job["timeout-minutes"])
    steps = job["steps"]
    names = [step["name"] for step in steps]
    fetch = next(
        step for step in steps if step["name"] == "Fetch private knowledge from Google Drive"
    )
    assert "secrets.GOOGLE_SERVICE_ACCOUNT_JSON" in fetch["env"]["GOOGLE_SERVICE_ACCOUNT_JSON"]
    assert "secrets.GOOGLE_DRIVE_FILE_ID" in fetch["env"]["GOOGLE_DRIVE_FILE_ID"]
    assert names.index("Fetch private knowledge from Google Drive") < names.index(
        "Run Telegram bot"
    )
    assert names.index("Fetch private knowledge from Google Drive") < names.index(
        "Validate knowledge index"
    )
    assert names.index("Validate knowledge index") < names.index("Prepare and warm local model")
    assert names.index("Prepare and warm local model") < names.index("Run Telegram bot")
    assert names.index("Run Telegram bot") < names.index("Queue next run")
    assert not any("upload-artifact" in step.get("uses", "") for step in steps)
    assert 'gh workflow run bot.yml --ref "$GITHUB_REF_NAME"' in steps[-1]["run"]


def test_workflow_run_steps_are_valid_shell() -> None:
    if not Path("/bin/bash").is_file():
        pytest.skip("bash is required to validate Actions shell steps")
    workflow = yaml.safe_load((ROOT / ".github/workflows/bot.yml").read_text(encoding="utf-8"))
    for step in workflow["jobs"]["run-bot"]["steps"]:
        if "run" not in step:
            continue
        result = subprocess.run(
            ["/bin/bash", "-n"],
            input=step["run"],
            text=True,
            capture_output=True,
            timeout=10,
            check=False,
        )
        assert result.returncode == 0, f"{step['name']}: {result.stderr}"


def _executable(path: Path, text: str) -> None:
    path.write_text(text, encoding="utf-8")
    path.chmod(0o755)


def _run_supervisor(tmp_path: Path, elapsed_minutes: int = 0, fail_once: bool = False, **env):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log = tmp_path / "attempts.txt"
    failure_marker = tmp_path / "fail-once"
    if fail_once:
        failure_marker.touch()
    _executable(
        bin_dir / "date",
        '#!/bin/sh\nif [ "$1" = "+%s" ]; then echo "$FAKE_NOW"; else echo "00:00:00"; fi\n',
    )
    _executable(bin_dir / "sleep", "#!/bin/sh\nexit 0\n")
    _executable(
        bin_dir / "timeout",
        "#!/bin/sh\n"
        'echo "$*" >> "$TEST_TIMEOUTS"\n'
        'if [ "${TEST_FORCE_TIMEOUT:-0}" = "1" ]; then exit 124; fi\n'
        "shift 3\n"
        'exec "$@"\n',
    )
    _executable(
        bin_dir / "python",
        "#!/bin/sh\n"
        'if [ "$1" = "EntekhabVahedBot.py" ]; then\n'
        '  echo "$RUN_DURATION_MINUTES" >> "$TEST_ATTEMPTS"\n'
        '  if [ -f "$TEST_FAIL_ONCE" ]; then rm "$TEST_FAIL_ONCE"; exit 1; fi\n'
        "fi\nexit 0\n",
    )
    process_env = {
        **os.environ,
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "FAKE_NOW": str(100000 + elapsed_minutes * 60),
        "JOB_STARTED_AT": "100000",
        "BOT_RUN_MINUTES": "325",
        "BOT_JOB_MINUTES": "345",
        "SHUTDOWN_GRACE_SECONDS": "600",
        "CHECK_UPDATES": "0",
        "KNOWLEDGE_SOURCE": "legacy",
        "TEST_ATTEMPTS": str(log),
        "TEST_TIMEOUTS": str(tmp_path / "timeouts.txt"),
        "TEST_FAIL_ONCE": str(failure_marker),
        **env,
    }
    if not Path("/bin/bash").is_file():
        pytest.skip("bash is required to test the Actions supervisor")
    result = subprocess.run(
        ["/bin/bash", "scripts/run_bot.sh"],
        cwd=ROOT,
        env=process_env,
        text=True,
        capture_output=True,
        timeout=10,
        check=False,
    )
    attempts = log.read_text(encoding="utf-8").splitlines() if log.exists() else []
    return result, attempts


def test_supervisor_starts_once_and_hands_over_on_clean_exit(tmp_path: Path) -> None:
    result, attempts = _run_supervisor(tmp_path)
    assert result.returncode == 0
    assert attempts == ["325"]
    timeout = (tmp_path / "timeouts.txt").read_text(encoding="utf-8")
    assert timeout.strip() == "--signal=TERM --kill-after=30 20100s python EntekhabVahedBot.py"


def test_supervisor_rotates_when_initialization_never_succeeds(tmp_path: Path) -> None:
    result, attempts = _run_supervisor(tmp_path, TEST_FORCE_TIMEOUT="1")
    assert result.returncode == 0
    assert attempts == []
    assert "مهلت فرایند تمام شد" in result.stdout


def test_supervisor_reserves_shutdown_grace_and_setup_time(tmp_path: Path) -> None:
    result, attempts = _run_supervisor(tmp_path, elapsed_minutes=330)
    assert result.returncode == 0
    assert attempts == ["5"]


def test_supervisor_stops_if_grace_would_exceed_deadline(tmp_path: Path) -> None:
    result, attempts = _run_supervisor(tmp_path, elapsed_minutes=340)
    assert result.returncode == 0
    assert attempts == []


def test_supervisor_retries_crashes(tmp_path: Path) -> None:
    result, attempts = _run_supervisor(tmp_path, fail_once=True)
    assert result.returncode == 0
    assert attempts == ["325", "325"]


def test_supervisor_rejects_zero_run_time(tmp_path: Path) -> None:
    result, attempts = _run_supervisor(tmp_path, BOT_RUN_MINUTES="0")
    assert result.returncode == 1
    assert attempts == []


def test_supervisor_refuses_to_start_without_private_document(tmp_path: Path) -> None:
    result, attempts = _run_supervisor(
        tmp_path,
        KNOWLEDGE_SOURCE="drive",
        DRIVE_KNOWLEDGE_PATH=str(tmp_path / "missing.txt"),
    )
    assert result.returncode == 1
    assert attempts == []
