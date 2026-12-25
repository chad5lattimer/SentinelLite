"""Main application window for SentinelLite.

Run 5 scope: wires the CustomTkinter shell built in Run 1 to the core
engine (``core.baseline`` / ``core.scanner``, Runs 2-4) through the
storage layer (``storage.database`` / ``storage.repository``, Run 3).

This module handles presentation and coordination only -- per
PROJECT_SPEC.md section 5 ("The GUI must not contain hashing or
filesystem comparison logic"), it never hashes files or compares
filesystem state itself; it always delegates to ``core``.

Long-running work (creating a baseline, running a scan) happens on a
background thread so the Tk event loop is never blocked (section 13:
"Do not perform a large filesystem scan directly on the GUI event loop").
Worker threads never call into Tk at all, not even ``after``: Tk rejects
calls from other threads whenever its event loop is not running. They leave
their progress and outcome in a ``_BackgroundTask`` that the GUI thread polls.
"""

from __future__ import annotations

import gc
import logging
import queue
import sqlite3
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

import customtkinter as ctk

from config import APP_DESCRIPTION, APP_NAME, PATHS
from core.baseline import (
    Baseline,
    create_baseline,
    find_baseline_for_directory,
    save_baseline,
)
from core.scanner import (
    ScanMetadata,
    ScanResult,
    ScanSummary,
    get_scan_results,
    list_scans,
    list_scans_for_directory,
    run_scan,
    save_scan,
)
from core.scheduler import SETTINGS_FILENAME
from gui import dialogs
from gui.formatting import (
    describe_task_failure,
    format_display_time,
    format_duration,
    scan_outcome_text,
)
from gui.history_dialog import HistoryDialog
from gui.path_label import PathLabel
from gui.results_view import ResultsView
from gui.schedule_dialog import ScheduleDialog
from reports import exporter
from storage.database import STORAGE_ERRORS, get_connection
from storage.database import connect as connect_db

logger = logging.getLogger(__name__)

#: How often the GUI thread checks on a background worker.
_WORKER_POLL_INTERVAL_MS = 50

#: A file that takes at least this long also shows its elapsed time, so that
#: hashing a very large one does not look like a freeze (section 13).
_SLOW_FILE_SECONDS = 2


@dataclass
class _BackgroundTask:
    """What a worker thread tells the GUI thread.

    ``progress`` holds only the latest state, replaced as a whole by the
    worker: (files processed, current file, when that file was started).
    Unlike a queue of updates it cannot pile up, and the file being read is
    never skipped. ``outcome`` receives one item, what to run at the end.
    """

    expected_files: int
    progress: tuple[int, str, float] | None = None
    outcome: queue.SimpleQueue[Callable[[], None]] = field(default_factory=queue.SimpleQueue)


class MainWindow(ctk.CTk):
    """Top-level application window.

    Owns the monitored directory and active baseline state (GUI state
    transitions follow PROJECT_SPEC.md section 24), plus the SQLite
    database path.

    ``self._connection`` is opened once and used only from the GUI/main
    thread (e.g. looking up a baseline when a folder is selected).
    Background workers never touch it -- sqlite3 connections cannot be
    shared across threads (``check_same_thread`` defaults to ``True`` for
    good reason), so each background task opens its own short-lived
    connection to the same database file via ``_open_worker_connection``.
    """

    def __init__(self, db_path: Path | None = None) -> None:
        # Opened before the Tk window exists, so a damaged database does not
        # leave a half-built window behind the startup error dialog.
        PATHS.ensure_directories()
        resolved_db_path = db_path or PATHS.database_path
        connection = get_connection(resolved_db_path)

        super().__init__()

        ctk.set_appearance_mode("system")
        ctk.set_default_color_theme("blue")

        self.title(f"{APP_NAME} - {APP_DESCRIPTION}")
        # Fits a 768-pixel-high screen; the minimum keeps results rows visible.
        self.geometry("900x700")
        self.minsize(760, 640)

        self._directory: Path | None = None
        self._baseline: Baseline | None = None
        self._scan_in_progress = False

        self._history_dialog: HistoryDialog | None = None

        # The scan on display (just completed, or reopened from history), kept so "Export CSV"/"Export
        # JSON" (section 15) can re-serialize it without a second scan.
        self._last_scan_id: int | None = None
        self._last_scan_results: list[ScanResult] = []
        self._last_scan_timestamp: str = ""

        self._db_path: Path = resolved_db_path
        self._connection: sqlite3.Connection = connection

        self._build_layout()
        self.protocol("WM_DELETE_WINDOW", self._on_close)

    def report_callback_exception(self, exc, val, tb) -> None:
        """Handle an exception raised inside a Tk callback (e.g. a button
        command) that reaches Tk's dispatcher uncaught.

        Tk's default implementation prints the traceback to stderr and
        keeps running -- invisible once packaged with ``--windowed``
        (section 21), which has no console, so the window would just look
        unresponsive. This surfaces section 24's "Fatal application error"
        state instead: log the full traceback and tell the user plainly.
        Background-thread work (baseline creation, scanning) already has
        its own error handling via ``_start_background_task`` and does not
        go through this path.
        """
        logger.error("Unhandled exception in a GUI callback.", exc_info=(exc, val, tb))
        try:
            dialogs.show_error(
                self,
                "Unexpected Error",
                (
                    "The application encountered an unexpected error.\n\n"
                    "Check the application log for details."
                ),
            )
        except Exception:
            logger.exception("Failed to show the fatal-error dialog.")

    # ------------------------------------------------------------------
    # Layout
    # ------------------------------------------------------------------

    def _build_layout(self) -> None:
        self.grid_columnconfigure(0, weight=1)
        self.grid_rowconfigure(5, weight=1)

        self._build_header()
        self._build_directory_section()
        self._build_baseline_section()
        self._build_scan_section()
        self._build_progress_section()
        self._build_results_section()
        self._build_status_section()

    def _build_header(self) -> None:
        header = ctk.CTkFrame(self, corner_radius=0)
        header.grid(row=0, column=0, sticky="ew")
        header.grid_columnconfigure(0, weight=1)

        ctk.CTkLabel(
            header, text=APP_NAME, font=ctk.CTkFont(size=24, weight="bold")
        ).grid(row=0, column=0, padx=20, pady=(16, 0), sticky="w")

        ctk.CTkLabel(
            header,
            text=APP_DESCRIPTION,
            font=ctk.CTkFont(size=13),
            text_color=("gray40", "gray70"),
        ).grid(row=1, column=0, padx=20, pady=(0, 16), sticky="w")

        # Optional scheduled scanning (section 20) lives in its own window so
        # it cannot interfere with the core baseline/scan workflow.
        self.schedule_button = ctk.CTkButton(
            header, text="Scheduled Scans", width=140, command=self._on_scheduled_scans
        )
        self.schedule_button.grid(row=0, column=1, rowspan=2, padx=20, pady=16, sticky="e")

    def _build_directory_section(self) -> None:
        section = ctk.CTkFrame(self)
        section.grid(row=1, column=0, padx=20, pady=(10, 10), sticky="ew")
        section.grid_columnconfigure(0, weight=1)

        ctk.CTkLabel(
            section, text="Monitored Directory", font=ctk.CTkFont(size=15, weight="bold")
        ).grid(row=0, column=0, padx=16, pady=(8, 2), sticky="w")

        self.directory_value_label = PathLabel(section, text="No folder selected.", anchor="w")
        self.directory_value_label.grid(row=1, column=0, padx=16, pady=(0, 8), sticky="ew")

        self.change_folder_button = ctk.CTkButton(
            section, text="Change Folder", command=self._on_change_folder
        )
        self.change_folder_button.grid(row=1, column=1, padx=16, pady=(0, 8), sticky="e")

    def _build_baseline_section(self) -> None:
        section = ctk.CTkFrame(self)
        section.grid(row=2, column=0, padx=20, pady=(0, 10), sticky="ew")
        section.grid_columnconfigure(0, weight=1)

        ctk.CTkLabel(
            section, text="Baseline", font=ctk.CTkFont(size=15, weight="bold")
        ).grid(row=0, column=0, padx=16, pady=(8, 2), sticky="w")

        self.baseline_status_label = ctk.CTkLabel(
            section,
            text="No baseline exists. Create a baseline before scanning.",
            anchor="w",
            justify="left",
        )
        self.baseline_status_label.grid(row=1, column=0, padx=16, pady=(0, 8), sticky="w")

        # Short explanation for users new to the concept (section 23).
        ctk.CTkLabel(
            section,
            text="A saved record of your files. Scans compare your files against it.",
            text_color=("gray40", "gray70"),
        ).grid(row=0, column=0, padx=(90, 16), pady=(8, 2), sticky="w")

        self.create_baseline_button = ctk.CTkButton(
            section, text="Create Baseline", state="disabled", command=self._on_create_baseline
        )
        self.create_baseline_button.grid(row=1, column=1, padx=16, pady=(0, 8), sticky="e")

    def _build_scan_section(self) -> None:
        section = ctk.CTkFrame(self)
        section.grid(row=3, column=0, padx=20, pady=(0, 10), sticky="ew")
        section.grid_columnconfigure(0, weight=1)

        ctk.CTkLabel(
            section, text="Scan", font=ctk.CTkFont(size=15, weight="bold")
        ).grid(row=0, column=0, padx=16, pady=(8, 2), sticky="w")

        self.last_scan_label = ctk.CTkLabel(section, text="Last scan: never", anchor="w")
        self.last_scan_label.grid(row=1, column=0, padx=16, pady=(0, 8), sticky="w")

        self.scan_now_button = ctk.CTkButton(
            section, text="Scan Now", state="disabled", command=self._on_scan_now
        )
        self.scan_now_button.grid(row=1, column=2, padx=(0, 16), pady=(0, 8), sticky="e")

        # Narrower than the default, to leave room for the last scan's result
        # when the window is at its minimum width.
        self.history_button = ctk.CTkButton(
            section, text="Scan History", width=100, state="disabled", command=self._on_scan_history
        )
        self.history_button.grid(row=1, column=1, padx=(16, 8), pady=(0, 8), sticky="e")

    def _build_progress_section(self) -> None:
        section = ctk.CTkFrame(self)
        section.grid(row=4, column=0, padx=20, pady=(0, 10), sticky="ew")
        section.grid_columnconfigure(0, weight=1)
        self._progress_section = section

        self.progress_label = ctk.CTkLabel(section, text="Scanning...", anchor="w")
        self.progress_label.grid(row=0, column=0, padx=16, pady=(12, 4), sticky="w")

        # A scan measures progress against the baseline's file count, an
        # approximation section 13 allows. Creating a baseline has no such
        # total without a second, wasted directory walk, so the bar is then
        # an indeterminate animation beside a running count.
        self.progress_bar = ctk.CTkProgressBar(section, mode="indeterminate")
        self.progress_bar.grid(row=1, column=0, padx=16, pady=(0, 4), sticky="ew")

        self.progress_detail_label = PathLabel(
            section, text="", anchor="w", justify="left", text_color=("gray40", "gray70")
        )
        self.progress_detail_label.grid(row=2, column=0, padx=16, pady=(0, 12), sticky="ew")

        section.grid_remove()  # hidden until a scan/baseline creation starts

    def _build_results_section(self) -> None:
        self.results_view = ResultsView(
            self, on_export_csv=self._on_export_csv, on_export_json=self._on_export_json
        )
        self.results_view.grid(row=5, column=0, padx=20, pady=(0, 10), sticky="nsew")

    def _build_status_section(self) -> None:
        section = ctk.CTkFrame(self)
        section.grid(row=6, column=0, padx=20, pady=(0, 20), sticky="ew")
        section.grid_columnconfigure(0, weight=1)

        self.status_label = ctk.CTkLabel(
            section,
            text="Select a folder to begin.",
            font=ctk.CTkFont(size=14, weight="bold"),
        )
        self.status_label.grid(row=0, column=0, padx=16, pady=16)

    # ------------------------------------------------------------------
    # Scheduled scans (optional, section 20)
    # ------------------------------------------------------------------

    def _on_scheduled_scans(self) -> ScheduleDialog:
        dialog = ScheduleDialog(self, settings_path=self._db_path.parent / SETTINGS_FILENAME)
        dialog.focus()
        return dialog

    # ------------------------------------------------------------------
    # Folder selection
    # ------------------------------------------------------------------

    def _on_change_folder(self) -> None:
        if self._scan_in_progress:
            return
        chosen = dialogs.choose_directory(
            self, initial_dir=str(self._directory) if self._directory else None
        )
        if not chosen:
            return
        self._set_directory(Path(chosen))

    def _set_directory(self, directory: Path) -> None:
        """Select a monitored directory and refresh dependent state.

        Exposed as its own method (rather than folded into the dialog
        callback) so tests can drive the workflow without a real folder
        picker.
        """
        self._close_history_dialog()
        resolved = Path(directory).resolve()
        # Looked up before anything changes: if the database cannot be read,
        # the window must not pair the new folder with the old one's baseline.
        baseline = find_baseline_for_directory(self._connection, resolved)
        self._directory = resolved
        self._baseline = baseline
        self.directory_value_label.configure(text=str(self._directory))
        self.create_baseline_button.configure(state="normal")
        self.history_button.configure(state="normal")

        self.results_view.clear()
        self._clear_last_scan()
        self.last_scan_label.configure(text="Last scan: never")

        if self._baseline is not None:
            self._show_baseline_ready(self._baseline)
            self._show_last_saved_scan(self._baseline)
            self.scan_now_button.configure(state="normal")
            self.status_label.configure(text="Baseline Ready")
        else:
            self.baseline_status_label.configure(
                text="No baseline exists. Create a baseline before scanning."
            )
            self.scan_now_button.configure(state="disabled")
            self.status_label.configure(text="No baseline exists. Create a baseline before scanning.")

    def _show_last_saved_scan(self, baseline: Baseline) -> None:
        """Show when ``baseline`` was last scanned and what that scan found.

        It may have run in an earlier session or as an unattended scheduled
        scan, so this can be the first the user hears of its result.
        """
        history = list_scans(self._connection, baseline_id=baseline.baseline_id)
        if history:
            latest = history[0]
            self._show_last_scan(
                latest.completed_at or latest.started_at, ScanSummary.from_metadata(latest)
            )

    def _show_last_scan(self, timestamp: str, summary: ScanSummary) -> None:
        self.last_scan_label.configure(
            text=f"Last scan: {format_display_time(timestamp)}    {scan_outcome_text(summary)}"
        )

    def _show_baseline_ready(self, baseline: Baseline) -> None:
        self.baseline_status_label.configure(
            text=(
                "Status: Ready    "
                f"Created: {format_display_time(baseline.created_at)}    "
                f"Files: {baseline.file_count:,}"
            )
        )

    # ------------------------------------------------------------------
    # Baseline creation
    # ------------------------------------------------------------------

    def _on_create_baseline(self) -> None:
        if self._directory is None or self._scan_in_progress:
            return
        if self._baseline is not None and not dialogs.confirm_replace_baseline(self):
            return

        self._start_background_task(
            label="Creating Baseline...",
            worker=self._create_baseline_worker,
            on_success=self._on_baseline_created,
            on_error=self._on_baseline_error,
        )

    def _create_baseline_worker(self, progress_callback) -> tuple[Baseline, int]:
        baseline, errors = create_baseline(self._directory, progress_callback=progress_callback)
        if errors:
            logger.warning(
                "Baseline for %s excludes %d unreadable file(s) or folder(s).", self._directory, len(errors)
            )
        # Runs on a background thread -- open a connection scoped to this
        # call rather than sharing self._connection (see class docstring).
        with connect_db(self._db_path) as worker_connection:
            return save_baseline(worker_connection, baseline), len(errors)

    def _on_baseline_created(self, outcome: tuple[Baseline, int]) -> None:
        baseline, unreadable_count = outcome
        self._baseline = baseline
        self._show_baseline_ready(baseline)
        self.scan_now_button.configure(state="normal")
        self.results_view.clear()
        self._clear_last_scan()
        self.last_scan_label.configure(text="Last scan: never")
        self.status_label.configure(text="Baseline Ready")
        unreadable_note = (
            f"\n\n⚠ {unreadable_count:,} file(s) or folder(s) could not be read and are "
            "not covered by this baseline. Check the application log for details."
            if unreadable_count
            else ""
        )
        dialogs.show_info(
            self,
            "Baseline Created",
            (
                f"Directory:\n{baseline.root_directory}\n\n"
                f"Files:\n{baseline.file_count:,}\n\n"
                f"Created:\n{format_display_time(baseline.created_at)}\n\n"
                f"Status:\n✓ Baseline Ready{unreadable_note}\n\n"
                # Section 17.2: be clear about what the baseline cannot do.
                "Note: scans trust this baseline. Someone who can change both your files "
                "and SentinelLite's saved data could hide their changes."
            ),
        )

    def _on_baseline_error(self, error: Exception) -> None:
        # This runs on the GUI thread via `after`, well outside the
        # worker's `except` block, so `sys.exc_info()` is empty here --
        # `logger.exception()` would silently log "NoneType: None". Pass
        # the caught error explicitly via `exc_info` instead.
        logger.error("Baseline creation failed for %s.", self._directory, exc_info=error)
        self.status_label.configure(text="The application encountered an unexpected error.")
        dialogs.show_error(
            self,
            "Unable to Create Baseline",
            (
                f"The application could not create a baseline for:\n\n{self._directory}\n\n"
                f"{describe_task_failure(error)}"
            ),
        )

    # ------------------------------------------------------------------
    # Scanning
    # ------------------------------------------------------------------

    def _on_scan_now(self) -> None:
        if self._baseline is None or self._scan_in_progress:
            return

        self._start_background_task(
            label="Scanning...",
            worker=self._run_scan_worker,
            on_success=self._on_scan_complete,
            on_error=self._on_scan_error,
            expected_files=self._baseline.file_count,
        )

    def _run_scan_worker(
        self, progress_callback
    ) -> tuple[list[ScanResult], str, int | None, Exception | None]:
        started_at = datetime.now(timezone.utc).isoformat()
        results = run_scan(self._baseline, progress_callback=progress_callback)
        completed_at = datetime.now(timezone.utc).isoformat()
        # Runs on a background thread -- open a connection scoped to this
        # call rather than sharing self._connection (see class docstring).
        try:
            with connect_db(self._db_path) as worker_connection:
                scan_id = save_scan(
                    worker_connection,
                    baseline_id=self._baseline.baseline_id,
                    started_at=started_at,
                    results=results,
                    completed_at=completed_at,
                )
        except STORAGE_ERRORS as error:
            # The scan itself worked: what it found must still reach the user.
            return results, completed_at, None, error
        return results, completed_at, scan_id, None

    def _on_scan_complete(
        self, outcome: tuple[list[ScanResult], str, int | None, Exception | None]
    ) -> None:
        results, completed_at, scan_id, save_error = outcome
        summary = ScanSummary.from_results(results)
        self.results_view.set_results(results, timestamp=format_display_time(completed_at))
        self._show_last_scan(completed_at, summary)

        # Kept so "Export CSV"/"Export JSON" can re-serialize this exact
        # scan (section 15) without re-running it.
        self._last_scan_id = scan_id
        self._last_scan_results = results
        self._last_scan_timestamp = completed_at

        self.status_label.configure(text=scan_outcome_text(summary))

        if save_error is not None:
            logger.error(
                "Scan results for %s could not be saved.", self._directory, exc_info=save_error
            )
            dialogs.show_error(
                self,
                "Scan Results Not Saved",
                (
                    "The scan finished, but its results could not be saved to the scan history. "
                    "The disk may be full, or another program may be using the database.\n\n"
                    "The results are shown in the main window. To keep them, export them before "
                    "you scan again, change folders or close SentinelLite.\n\n"
                    "Check the application log for details."
                ),
            )

    def _on_scan_error(self, error: Exception) -> None:
        directory = self._baseline.root_directory if self._baseline else "the monitored directory"
        # See the comment in `_on_baseline_error` -- this also runs outside
        # the original `except` block, so pass `error` via `exc_info`.
        logger.error("Scan failed for %s.", directory, exc_info=error)
        self.status_label.configure(text="✕ Scan Error")
        dialogs.show_error(
            self,
            "Scan Error",
            (
                f"The application could not complete a scan of:\n\n{directory}\n\n"
                f"{describe_task_failure(error)}"
            ),
        )

    # ------------------------------------------------------------------
    # Scan history (PROJECT_SPEC.md section 31)
    # ------------------------------------------------------------------

    def _on_scan_history(self) -> HistoryDialog | None:
        if self._directory is None or self._scan_in_progress:
            return None
        self._close_history_dialog()
        try:
            scans = list_scans_for_directory(self._connection, self._directory)
        except sqlite3.Error as error:
            self._show_history_error(error)
            return None
        self._history_dialog = HistoryDialog(
            self, directory=str(self._directory), scans=scans, on_view=self._show_past_scan
        )
        self._history_dialog.focus()
        return self._history_dialog

    def _show_past_scan(self, scan: ScanMetadata) -> None:
        """Load a saved scan into the results view, where it can also be exported."""
        try:
            results = get_scan_results(self._connection, scan.scan_id)
        except (sqlite3.Error, ValueError) as error:  # ValueError: unknown stored status
            self._show_history_error(error)
            return
        timestamp = scan.completed_at or scan.started_at
        display_time = format_display_time(timestamp)
        self.results_view.set_results(results, timestamp=display_time)
        self._last_scan_id = scan.scan_id
        self._last_scan_results = results
        self._last_scan_timestamp = timestamp
        # Named as a past scan so it is not mistaken for the current state.
        outcome = scan_outcome_text(ScanSummary.from_results(results))
        self.status_label.configure(text=f"Past scan from {display_time}: {outcome}")

    def _show_history_error(self, error: Exception) -> None:
        logger.error("Reading scan history for %s failed.", self._directory, exc_info=error)
        dialogs.show_error(
            self,
            "Unable to Open Scan History",
            (
                "The application could not read the saved scan history.\n\n"
                "Check the application log for details."
            ),
        )

    def _close_history_dialog(self) -> None:
        if self._history_dialog is not None and self._history_dialog.winfo_exists():
            self._history_dialog.destroy()
        self._history_dialog = None

    def _clear_last_scan(self) -> None:
        self._last_scan_id = None
        self._last_scan_results = []
        self._last_scan_timestamp = ""

    # ------------------------------------------------------------------
    # Export (PROJECT_SPEC.md section 15)
    # ------------------------------------------------------------------

    def _on_export_csv(self) -> None:
        self._export_results("csv")

    def _on_export_json(self) -> None:
        self._export_results("json")

    def _export_results(self, file_type: str) -> None:
        # Buttons are disabled with no results (gui/results_view.py), but
        # guard here too since callbacks can be invoked directly in tests.
        # The scan id may be None: a scan that could not be saved can be exported.
        if not self._last_scan_results:
            return

        # Taken before the save dialog opens: a running scan or baseline can
        # finish while it is open and replace what is on display.
        scan_id = self._last_scan_id
        results = self._last_scan_results
        timestamp = self._last_scan_timestamp
        directory = self._baseline.root_directory if self._baseline else str(self._directory)

        default_name = exporter.default_export_filename(scan_id, timestamp, file_type)
        destination = dialogs.choose_export_destination(
            self,
            file_type=file_type,
            initial_dir=str(PATHS.exports_dir),
            initial_file=default_name,
        )
        if not destination:
            return

        try:
            if file_type == "csv":
                exporter.export_csv(results, Path(destination), timestamp=timestamp)
            else:
                exporter.export_json(
                    results,
                    Path(destination),
                    scan_id=scan_id,
                    timestamp=timestamp,
                    root_directory=directory,
                )
        except OSError as error:
            logger.error("Export to %s failed.", destination, exc_info=error)
            dialogs.show_error(
                self,
                "Export Failed",
                (
                    f"The application could not write the export file:\n\n{destination}\n\n"
                    "Check the application log for details."
                ),
            )
            return

        # exporter.export_csv/export_json already logged the write itself.
        dialogs.show_info(self, "Export Complete", f"Results exported to:\n\n{destination}")

    # ------------------------------------------------------------------
    # Background task plumbing
    # ------------------------------------------------------------------

    def _start_background_task(
        self,
        *,
        label: str,
        worker: Callable[[Callable[[int, str], None]], object],
        on_success: Callable[[object], None],
        on_error: Callable[[Exception], None],
        expected_files: int = 0,
    ) -> None:
        """Run ``worker`` on a background thread, keeping the GUI responsive.

        ``worker`` receives a progress callback and returns a result that is
        handed to ``on_success`` back on the GUI thread; any exception is
        handed to ``on_error`` instead. ``expected_files`` is the approximate
        number of files to process, or 0 if unknown. The thread communicates
        only through a ``_BackgroundTask``, which ``_poll_worker`` reads.
        """
        self._close_history_dialog()
        self._scan_in_progress = True
        self._set_controls_enabled(False)
        self.progress_label.configure(text=label)
        # Otherwise the previous scan's verdict would stand while this one runs.
        self.status_label.configure(text=label)
        self.progress_detail_label.configure(text="")
        self._set_progress_mode("determinate" if expected_files else "indeterminate")
        self._progress_section.grid()

        task = _BackgroundTask(expected_files)

        def progress_callback(processed: int, current_path: str) -> None:
            task.progress = (processed, current_path, time.monotonic())

        def run() -> None:
            try:
                result = worker(progress_callback)
            except Exception as caught:  # noqa: BLE001 - surfaced to the user, never swallowed
                # Python deletes the `except ... as name` binding when the
                # block exits, so copy it for the lambda to use later.
                failure = caught
                task.outcome.put(lambda: self._finish_background_task(on_error, failure))
            else:
                task.outcome.put(lambda: self._finish_background_task(on_success, result))

        # Closed windows leave reference cycles holding Tk fonts and variables,
        # whose finalizers call Tk. Free them here, on the GUI thread: if the
        # garbage collector got to them on the worker, it could hang there.
        gc.collect()

        threading.Thread(target=run, name="sentinellite-worker", daemon=True).start()
        self.after(_WORKER_POLL_INTERVAL_MS, lambda: self._poll_worker(task))

    def _poll_worker(self, task: _BackgroundTask) -> None:
        """Show the worker's progress on the GUI thread, or its outcome once it ends."""
        try:
            finish = task.outcome.get_nowait()
        except queue.Empty:
            if task.progress is not None:
                processed, current_path, started = task.progress
                self._update_progress(
                    processed, current_path, task.expected_files, time.monotonic() - started
                )
            self.after(_WORKER_POLL_INTERVAL_MS, lambda: self._poll_worker(task))
        else:
            finish()

    def _set_progress_mode(self, mode: str) -> None:
        self.progress_bar.stop()
        self.progress_bar.configure(mode=mode)
        if mode == "indeterminate":
            self.progress_bar.start()
        else:
            self.progress_bar.set(0)

    def _update_progress(
        self, processed: int, current_path: str, expected_files: int = 0, file_seconds: float = 0
    ) -> None:
        count = f"{processed:,}"
        # A further file is being read, so equalling the total already exceeds it.
        if processed < expected_files:
            count += f" / {expected_files:,}"
            self.progress_bar.set(processed / expected_files)
        elif self.progress_bar.cget("mode") == "determinate":
            # New files pushed the count past the baseline's total, so how
            # much is left is unknown; a full bar would look finished.
            self._set_progress_mode("indeterminate")
        elapsed = f" ({format_duration(file_seconds)})" if file_seconds >= _SLOW_FILE_SECONDS else ""
        text = f"Files processed: {count}\nCurrent file: {current_path}{elapsed}"
        if text != self.progress_detail_label.cget("text"):
            self.progress_detail_label.configure(text=text)

    def _finish_background_task(self, callback: Callable[[object], None], payload: object) -> None:
        self._scan_in_progress = False
        self.progress_bar.stop()
        self._progress_section.grid_remove()
        self._set_controls_enabled(True)
        callback(payload)

    def _set_controls_enabled(self, enabled: bool) -> None:
        state = "normal" if enabled else "disabled"
        self.change_folder_button.configure(state=state)
        self.create_baseline_button.configure(
            state=state if self._directory is not None else "disabled"
        )
        self.scan_now_button.configure(state=state if self._baseline is not None else "disabled")
        self.history_button.configure(state=state if self._directory is not None else "disabled")

    # ------------------------------------------------------------------
    # Shutdown
    # ------------------------------------------------------------------

    def _on_close(self) -> None:
        try:
            self._connection.close()
        finally:
            self.destroy()
