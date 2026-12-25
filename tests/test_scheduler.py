"""Tests for core.scheduler -- optional scheduled scanning (PROJECT_SPEC.md section 20).

``schtasks`` is never actually executed: every install/remove/query call
goes through a fake runner, so these tests run on any platform.
"""

from __future__ import annotations

import json
import subprocess
import sys

import pytest

from core import scheduler
from core.baseline import create_baseline, save_baseline
from core.scheduler import (
    SCHEDULED_SCAN_FLAG,
    TASK_NAME,
    ScheduleConfig,
    SchedulerError,
    build_create_command,
    build_delete_command,
    install_schedule,
    is_schedule_installed,
    remove_schedule,
    run_scheduled_scan,
)
from storage import repository
from storage.database import connect


class FakeRunner:
    def __init__(self, returncode=0, stdout="", stderr=""):
        self.calls = []
        self.returncode, self.stdout, self.stderr = returncode, stdout, stderr

    def __call__(self, command, **kwargs):
        self.calls.append((command, kwargs))
        return subprocess.CompletedProcess(command, self.returncode, self.stdout, self.stderr)


# --- ScheduleConfig -------------------------------------------------------

def test_default_config_is_daily_at_2am():
    config = ScheduleConfig()
    assert (config.frequency, config.time) == ("Daily", "02:00")


@pytest.mark.parametrize("time", ["2:00", "24:00", "12:60", "noon", ""])
def test_invalid_time_rejected(time):
    with pytest.raises(ValueError):
        ScheduleConfig(time=time)


def test_invalid_frequency_rejected():
    with pytest.raises(ValueError):
        ScheduleConfig(frequency="Hourly")


# --- command builders -----------------------------------------------------

def test_create_command_uses_schtasks_with_frequency_time_and_flag():
    command = build_create_command(
        ScheduleConfig("Weekly", "23:30"), [r"C:\Program Files\SentinelLite\SentinelLite.exe", SCHEDULED_SCAN_FLAG]
    )
    assert command[:3] == ["schtasks", "/Create", "/F"]
    assert command[command.index("/TN") + 1] == TASK_NAME
    assert command[command.index("/SC") + 1] == "WEEKLY"
    assert command[command.index("/ST") + 1] == "23:30"
    assert command[command.index("/TR") + 1] == (
        r'"C:\Program Files\SentinelLite\SentinelLite.exe" --scheduled-scan'
    )


def test_default_launch_command_dev_checkout_runs_app_py(monkeypatch):
    monkeypatch.delattr(sys, "frozen", raising=False)
    launch = scheduler.default_launch_command()
    assert launch[0] == sys.executable
    assert launch[1].endswith("app.py")
    assert launch[-1] == SCHEDULED_SCAN_FLAG


def test_default_launch_command_frozen_runs_executable(monkeypatch):
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    assert scheduler.default_launch_command() == [sys.executable, SCHEDULED_SCAN_FLAG]


def test_delete_command():
    assert build_delete_command() == ["schtasks", "/Delete", "/F", "/TN", TASK_NAME]


# --- install / remove / query --------------------------------------------

def test_install_schedule_runs_create_command():
    runner = FakeRunner()
    install_schedule(ScheduleConfig(), runner=runner, launch_command=["x.exe", SCHEDULED_SCAN_FLAG])
    (command, kwargs), = runner.calls
    assert command[1] == "/Create"
    assert kwargs["capture_output"] is True
    # A windowed build has no usable standard input to pass on.
    assert kwargs["stdin"] is subprocess.DEVNULL
    assert kwargs["creationflags"] == getattr(subprocess, "CREATE_NO_WINDOW", 0)


def test_install_schedule_failure_raises_with_message():
    with pytest.raises(SchedulerError, match="Access is denied"):
        install_schedule(ScheduleConfig(), runner=FakeRunner(1, stderr="ERROR: Access is denied."), launch_command=["x"])


def test_remove_schedule_failure_raises():
    with pytest.raises(SchedulerError):
        remove_schedule(runner=FakeRunner(1, stderr="not found"))


def test_remove_schedule_success():
    runner = FakeRunner()
    remove_schedule(runner=runner)
    assert runner.calls[0][0] == build_delete_command()


def test_is_schedule_installed_reflects_return_code():
    assert is_schedule_installed(runner=FakeRunner(0)) is True
    assert is_schedule_installed(runner=FakeRunner(1)) is False


def test_runner_oserror_becomes_scheduler_error():
    def broken(*args, **kwargs):
        raise FileNotFoundError("schtasks")

    with pytest.raises(SchedulerError):
        is_schedule_installed(runner=broken)


def test_default_runner_refuses_off_windows(monkeypatch):
    monkeypatch.setattr(sys, "platform", "linux")
    with pytest.raises(SchedulerError, match="Windows"):
        is_schedule_installed()


# --- headless scheduled scan ---------------------------------------------

def _baseline(db_path, root):
    baseline, _ = create_baseline(root)
    with connect(db_path) as connection:
        save_baseline(connection, baseline)


def test_run_scheduled_scan_with_no_baselines(tmp_path):
    assert run_scheduled_scan(tmp_path / "db.sqlite", tmp_path / "exports") == []


def test_run_scheduled_scan_detects_changes_and_writes_report(tmp_path):
    root = tmp_path / "watched"
    root.mkdir()
    (root / "A.txt").write_text("a")
    (root / "B.txt").write_text("b")
    db_path = tmp_path / "db.sqlite"
    _baseline(db_path, root)

    (root / "A.txt").write_text("changed")
    (root / "B.txt").unlink()
    (root / "D.txt").write_text("d")

    outcomes = run_scheduled_scan(db_path, tmp_path / "exports")

    (outcome,) = outcomes
    assert outcome.error is None
    assert (outcome.summary.modified, outcome.summary.deleted, outcome.summary.new) == (1, 1, 1)
    payload = json.loads(outcome.report_path.read_text(encoding="utf-8"))
    assert payload["scan_id"] == outcome.scan_id
    assert payload["summary"]["modified"] == 1
    with connect(db_path) as connection:
        (scan,) = repository.list_scans(connection)
    assert scan.scan_id == outcome.scan_id
    # Like a report exported from the app, it carries the completion time.
    assert payload["timestamp"] == scan.completed_at


def test_run_scheduled_scan_continues_after_missing_folder(tmp_path):
    db_path = tmp_path / "db.sqlite"
    gone, kept = tmp_path / "gone", tmp_path / "kept"
    for folder in (gone, kept):
        folder.mkdir()
        (folder / "f.txt").write_text("x")
        _baseline(db_path, folder)
    for child in gone.iterdir():
        child.unlink()
    gone.rmdir()

    outcomes = run_scheduled_scan(db_path, tmp_path / "exports")

    assert [o.error is not None for o in outcomes] == [True, False]
    assert outcomes[1].summary.unchanged == 1


def test_run_scheduled_scan_writes_report_when_the_scan_cannot_be_saved(tmp_path):
    root = tmp_path / "watched"
    root.mkdir()
    (root / "A.txt").write_text("a")
    db_path = tmp_path / "db.sqlite"
    _baseline(db_path, root)
    (root / "A.txt").write_text("changed")
    with connect(db_path) as connection, connection:
        connection.execute(
            "CREATE TRIGGER refuse BEFORE INSERT ON scans BEGIN SELECT RAISE(ABORT, 'disk is full'); END"
        )

    (outcome,) = run_scheduled_scan(db_path, tmp_path / "exports")

    assert "disk is full" in outcome.error
    assert outcome.scan_id is None
    assert outcome.summary.modified == 1
    payload = json.loads(outcome.report_path.read_text(encoding="utf-8"))
    assert payload["scan_id"] is None
    assert payload["summary"]["modified"] == 1


def test_list_baseline_directories_is_distinct(tmp_path):
    db_path = tmp_path / "db.sqlite"
    root = tmp_path / "r"
    root.mkdir()
    _baseline(db_path, root)
    _baseline(db_path, root)
    with connect(db_path) as connection:
        assert repository.list_baseline_directories(connection) == [str(root.resolve())]


# ---------------------------------------------------------------------------
# GUI-facing helpers: time parsing, settings persistence, apply_schedule
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "text, expected",
    [
        ("02:00 AM", "02:00"),
        ("2:00 am", "02:00"),
        ("12:00 AM", "00:00"),
        ("12:30 PM", "12:30"),
        ("11:45 pm", "23:45"),
        ("14:05", "14:05"),
        ("0:00", "00:00"),
    ],
)
def test_parse_display_time_accepts_12h_and_24h(text, expected):
    assert scheduler.parse_display_time(text) == expected


@pytest.mark.parametrize("text", ["", "noon", "24:00", "13:00 PM", "0:00 AM", "2:60 AM", "2 AM"])
def test_parse_display_time_rejects_invalid(text):
    with pytest.raises(ValueError):
        scheduler.parse_display_time(text)


@pytest.mark.parametrize(
    "time_24h, expected", [("00:00", "12:00 AM"), ("02:00", "02:00 AM"), ("12:15", "12:15 PM"), ("23:59", "11:59 PM")]
)
def test_format_display_time_round_trips(time_24h, expected):
    assert scheduler.format_display_time(time_24h) == expected
    assert scheduler.parse_display_time(expected) == time_24h


def test_load_schedule_settings_defaults_when_missing_or_corrupt(tmp_path):
    assert scheduler.load_schedule_settings(tmp_path / "missing.json") == scheduler.ScheduleSettings()
    bad = tmp_path / "bad.json"
    bad.write_text("{not json", encoding="utf-8")
    assert scheduler.load_schedule_settings(bad) == scheduler.ScheduleSettings()
    invalid = tmp_path / "invalid.json"
    invalid.write_text(json.dumps({"enabled": True, "frequency": "Hourly"}), encoding="utf-8")
    assert scheduler.load_schedule_settings(invalid) == scheduler.ScheduleSettings()


def test_save_and_load_schedule_settings_round_trip(tmp_path):
    path = tmp_path / "nested" / "schedule.json"
    settings = scheduler.ScheduleSettings(True, ScheduleConfig("Weekly", "21:30"))
    scheduler.save_schedule_settings(path, settings)
    assert scheduler.load_schedule_settings(path) == settings


def test_apply_schedule_enabled_installs_and_persists(tmp_path):
    runner = FakeRunner()
    path = tmp_path / "schedule.json"
    settings = scheduler.ScheduleSettings(True, ScheduleConfig("Daily", "03:15"))
    scheduler.apply_schedule(settings, path, runner=runner, launch_command=["app.exe"])
    assert runner.calls[0][0][:2] == ["schtasks", "/Create"]
    assert scheduler.load_schedule_settings(path) == settings


def test_apply_schedule_disabled_removes_existing_task(tmp_path):
    runner = FakeRunner(returncode=0)
    path = tmp_path / "schedule.json"
    scheduler.apply_schedule(scheduler.ScheduleSettings(False), path, runner=runner)
    commands = [call[0][1] for call in runner.calls]
    assert commands == ["/Query", "/Delete"]
    assert scheduler.load_schedule_settings(path).enabled is False


def test_apply_schedule_disabled_without_task_is_noop(tmp_path):
    runner = FakeRunner(returncode=1)
    path = tmp_path / "schedule.json"
    scheduler.apply_schedule(scheduler.ScheduleSettings(False), path, runner=runner)
    assert [call[0][1] for call in runner.calls] == ["/Query"]
    assert path.exists()


def test_apply_schedule_failure_does_not_persist(tmp_path):
    runner = FakeRunner(returncode=1, stderr="Access is denied.")
    path = tmp_path / "schedule.json"
    with pytest.raises(SchedulerError, match="Access is denied"):
        scheduler.apply_schedule(scheduler.ScheduleSettings(True), path, runner=runner)
    assert not path.exists()


def test_schtasks_output_that_cannot_be_decoded_does_not_fail():
    """Windows reports in its own language and code page, which may not match Python's."""
    script = "import sys; sys.stderr.buffer.write(b'ung\\x81ltig \\xff'); sys.exit(1)"

    def runner(_command, **kwargs):
        return subprocess.run([sys.executable, "-c", script], **kwargs)

    with pytest.raises(SchedulerError, match="ung"):
        install_schedule(ScheduleConfig(), runner=runner)
