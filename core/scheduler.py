"""Optional scheduled scanning (PROJECT_SPEC.md section 20).

Per the spec, scheduling uses Windows Task Scheduler (``schtasks.exe``)
rather than a custom daemon. This module provides:

    - ``ScheduleConfig``: a validated frequency/time pair.
    - ``build_create_command`` / ``build_delete_command`` /
      ``build_query_command``: pure functions producing ``schtasks``
      argument lists (fully unit-testable on any platform).
    - ``install_schedule`` / ``remove_schedule`` / ``is_schedule_installed``:
      thin wrappers that execute those commands through an injectable
      ``runner`` (defaults to ``subprocess.run``; refuses to run off
      Windows unless a runner is supplied).
    - ``run_scheduled_scan``: the headless job the scheduled task invokes
      (``SentinelLite.exe --scheduled-scan``). It scans every previously
      baselined folder against its most recent baseline, saves scan
      history, and writes a JSON report per folder to the exports dir.

Nothing here is imported by the GUI's core scan path, so a scheduling
failure cannot compromise the core application (section 20).
"""

from __future__ import annotations

import json
import logging
import re
import subprocess
import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Sequence

from config import APP_NAME
from core.baseline import find_baseline_for_directory
from core.scanner import ScanSummary, run_scan, save_scan
from reports.exporter import default_export_filename, export_json
from storage import repository
from storage.database import STORAGE_ERRORS, connect

logger = logging.getLogger(__name__)

TASK_NAME: str = f"{APP_NAME} Scheduled Scan"
SCHEDULED_SCAN_FLAG: str = "--scheduled-scan"

#: Supported frequencies mapped to ``schtasks /SC`` values.
FREQUENCIES: dict[str, str] = {"Daily": "DAILY", "Weekly": "WEEKLY"}

_TIME_PATTERN = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")

Runner = Callable[..., "subprocess.CompletedProcess[str]"]


class SchedulerError(Exception):
    """Raised when a schedule cannot be installed, removed, or queried."""


@dataclass(frozen=True)
class ScheduleConfig:
    """A validated schedule: frequency (``Daily``/``Weekly``) and 24h ``HH:MM`` time."""

    frequency: str = "Daily"
    time: str = "02:00"

    def __post_init__(self) -> None:
        if self.frequency not in FREQUENCIES:
            raise ValueError(f"Unsupported frequency {self.frequency!r}; expected one of {sorted(FREQUENCIES)}.")
        if not _TIME_PATTERN.match(self.time):
            raise ValueError(f"Invalid time {self.time!r}; expected 24-hour HH:MM.")


def default_launch_command() -> list[str]:
    """Return the command Task Scheduler should run.

    For a PyInstaller-frozen build this is the executable itself; in a
    development checkout it is the current interpreter running ``app.py``.
    """
    if getattr(sys, "frozen", False):
        return [sys.executable, SCHEDULED_SCAN_FLAG]
    app_py = Path(__file__).resolve().parent.parent / "app.py"
    return [sys.executable, str(app_py), SCHEDULED_SCAN_FLAG]


def _quote(arg: str) -> str:
    return f'"{arg}"' if (" " in arg and not arg.startswith('"')) else arg


def build_create_command(config: ScheduleConfig, launch_command: Sequence[str] | None = None) -> list[str]:
    """Return the ``schtasks /Create`` argument list for ``config``."""
    launch = list(launch_command) if launch_command is not None else default_launch_command()
    task_run = " ".join(_quote(part) for part in launch)
    return [
        "schtasks", "/Create", "/F",
        "/TN", TASK_NAME,
        "/SC", FREQUENCIES[config.frequency],
        "/ST", config.time,
        "/TR", task_run,
    ]


def build_delete_command() -> list[str]:
    return ["schtasks", "/Delete", "/F", "/TN", TASK_NAME]


def build_query_command() -> list[str]:
    return ["schtasks", "/Query", "/TN", TASK_NAME]


def _execute(command: list[str], runner: Runner | None) -> "subprocess.CompletedProcess[str]":
    if runner is None:
        if not sys.platform.startswith("win"):
            raise SchedulerError("Scheduled scanning requires Windows Task Scheduler.")
        runner = subprocess.run
    try:
        # schtasks writes in the console's (OEM) code page, not the one Python
        # assumes; without this, some localized messages cannot be decoded.
        encoding = "oem" if sys.platform.startswith("win") else None
        return runner(
            command,
            # A windowed build has no console: the standard input it would pass
            # on may be an invalid handle, and schtasks would open a console
            # window of its own.
            stdin=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            capture_output=True,
            text=True,
            encoding=encoding,
            errors="replace",
            check=False,
        )
    except OSError as error:
        raise SchedulerError(f"Could not run schtasks: {error}") from error


def install_schedule(
    config: ScheduleConfig,
    runner: Runner | None = None,
    launch_command: Sequence[str] | None = None,
) -> None:
    """Create (or replace) the scheduled scan task."""
    completed = _execute(build_create_command(config, launch_command), runner)
    if completed.returncode != 0:
        raise SchedulerError((completed.stderr or completed.stdout or "schtasks failed").strip())
    logger.info("Scheduled scan installed: %s at %s.", config.frequency, config.time)


def remove_schedule(runner: Runner | None = None) -> None:
    """Delete the scheduled scan task if present."""
    completed = _execute(build_delete_command(), runner)
    if completed.returncode != 0:
        raise SchedulerError((completed.stderr or completed.stdout or "schtasks failed").strip())
    logger.info("Scheduled scan removed.")


def is_schedule_installed(runner: Runner | None = None) -> bool:
    """Return True if the scheduled scan task exists."""
    return _execute(build_query_command(), runner).returncode == 0


# ---------------------------------------------------------------------------
# GUI-facing helpers (toolkit-free so they are testable without a display)
# ---------------------------------------------------------------------------

#: Filename (inside the app data dir) remembering the user's last saved choice.
SETTINGS_FILENAME: str = "schedule.json"

_DISPLAY_TIME_PATTERN = re.compile(r"^\s*(\d{1,2}):([0-5]\d)\s*([AaPp][Mm])?\s*$")


def parse_display_time(text: str) -> str:
    """Convert user input such as ``"2:00 AM"``, ``"02:00 pm"`` or ``"14:30"``
    into 24-hour ``HH:MM``. Raises ``ValueError`` for anything else."""
    match = _DISPLAY_TIME_PATTERN.match(text or "")
    if not match:
        raise ValueError(f"Invalid time {text!r}; use e.g. 02:00 AM or 14:00.")
    hour, minute, meridiem = int(match.group(1)), match.group(2), match.group(3)
    if meridiem:
        if not 1 <= hour <= 12:
            raise ValueError(f"Invalid time {text!r}; hour must be 1-12 with AM/PM.")
        hour = hour % 12 + (12 if meridiem.upper() == "PM" else 0)
    elif hour > 23:
        raise ValueError(f"Invalid time {text!r}; hour must be 0-23.")
    return f"{hour:02d}:{minute}"


def format_display_time(time_24h: str) -> str:
    """Render 24-hour ``HH:MM`` as ``"02:00 AM"`` for the GUI."""
    hour, minute = (int(part) for part in time_24h.split(":"))
    meridiem = "AM" if hour < 12 else "PM"
    return f"{(hour % 12) or 12:02d}:{minute:02d} {meridiem}"


@dataclass(frozen=True)
class ScheduleSettings:
    """What the "Scheduled Scans" panel shows: enabled flag plus config."""

    enabled: bool = False
    config: ScheduleConfig = ScheduleConfig()


def load_schedule_settings(path: Path) -> ScheduleSettings:
    """Load saved settings, falling back to defaults if missing or corrupt."""
    try:
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
        return ScheduleSettings(
            enabled=bool(raw.get("enabled", False)),
            config=ScheduleConfig(raw.get("frequency", "Daily"), raw.get("time", "02:00")),
        )
    except (OSError, ValueError, TypeError, AttributeError):
        return ScheduleSettings()


def save_schedule_settings(path: Path, settings: ScheduleSettings) -> None:
    payload = {
        "enabled": settings.enabled,
        "frequency": settings.config.frequency,
        "time": settings.config.time,
    }
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    Path(path).write_text(json.dumps(payload, indent=2), encoding="utf-8")


def apply_schedule(
    settings: ScheduleSettings,
    settings_path: Path,
    runner: Runner | None = None,
    launch_command: Sequence[str] | None = None,
) -> None:
    """Install or remove the scheduled task to match ``settings``, then
    persist them. Raises ``SchedulerError`` (settings unchanged) on failure.

    Disabling when no task exists is a no-op rather than an error.
    """
    if settings.enabled:
        install_schedule(settings.config, runner=runner, launch_command=launch_command)
    elif is_schedule_installed(runner=runner):
        remove_schedule(runner=runner)
    try:
        save_schedule_settings(settings_path, settings)
    except OSError as error:
        raise SchedulerError(f"Schedule applied, but settings could not be saved: {error}") from error


@dataclass(frozen=True)
class ScheduledScanOutcome:
    """Result of scanning one monitored folder during a scheduled run."""

    root_directory: str
    scan_id: int | None
    summary: ScanSummary | None
    report_path: Path | None
    error: str | None = None


def run_scheduled_scan(db_path: Path, exports_dir: Path) -> list[ScheduledScanOutcome]:
    """Scan every baselined folder against its latest baseline (headless).

    A failure on one folder (e.g. it was deleted) is logged and recorded
    in its outcome; remaining folders are still scanned. If only saving a
    scan fails, its report is still written and the outcome has both.
    """
    outcomes: list[ScheduledScanOutcome] = []
    with connect(db_path) as connection:
        directories = repository.list_baseline_directories(connection)
        if not directories:
            logger.info("Scheduled scan: no baselines exist; nothing to scan.")
        for root in directories:
            try:
                baseline = find_baseline_for_directory(connection, root)
                if baseline is None or baseline.baseline_id is None:
                    raise LookupError("no baseline found")
                started_at = datetime.now(timezone.utc).isoformat()
                results = run_scan(baseline)
                completed_at = datetime.now(timezone.utc).isoformat()
                scan_id: int | None = None
                problem: str | None = None
                try:
                    scan_id = save_scan(
                        connection, baseline.baseline_id, started_at, results, completed_at=completed_at
                    )
                    connection.commit()
                except STORAGE_ERRORS as error:
                    # The report below is then the only record of what was found.
                    logger.exception("Results of the scheduled scan of %s could not be saved.", root)
                    problem = f"results could not be saved to the scan history: {error}"
                report = export_json(
                    results,
                    Path(exports_dir) / default_export_filename(scan_id, completed_at, "json"),
                    scan_id=scan_id,
                    timestamp=completed_at,
                    root_directory=root,
                )
                outcomes.append(ScheduledScanOutcome(root, scan_id, ScanSummary.from_results(results), report, problem))
            except Exception as error:  # noqa: BLE001 - one bad folder must not stop the rest
                logger.exception("Scheduled scan of %s failed.", root)
                outcomes.append(ScheduledScanOutcome(root, None, None, None, str(error)))
    return outcomes
