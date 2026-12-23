"""SentinelLite application entry point.

Bootstraps logging and launches the main window, or -- with
``--scheduled-scan`` -- runs a headless scheduled scan (section 20).
"""

from __future__ import annotations

import logging
import sys

from config import APP_NAME, APP_VERSION, PATHS, configure_logging
from gui import dialogs
from gui.main_window import MainWindow
from storage.database import DatabaseCorruptedError, DatabaseUnavailableError

logger = logging.getLogger(__name__)


def run_headless_scheduled_scan() -> int:
    """Run the Task Scheduler job (``--scheduled-scan``) without a GUI.

    Returns 0 when every baselined folder scanned cleanly, 1 if any failed
    or the database could not be opened.
    """
    from core.scheduler import run_scheduled_scan

    try:
        outcomes = run_scheduled_scan(PATHS.database_path, PATHS.exports_dir)
    except Exception:
        # Unattended: a windowed build would otherwise block on a traceback box.
        logger.exception("Scheduled scan could not run.")
        return 1
    for outcome in outcomes:
        if outcome.error:
            logger.error("Scheduled scan failed for %s: %s", outcome.root_directory, outcome.error)
        else:
            logger.info("Scheduled scan #%s of %s -> %s", outcome.scan_id, outcome.root_directory, outcome.report_path)
    return 1 if any(outcome.error for outcome in outcomes) else 0


def _report_startup_failure(error: Exception) -> None:
    """Tell the user, without a traceback, why the app could not start (sections 18, 24)."""
    if isinstance(error, DatabaseCorruptedError):
        message = (
            "The SentinelLite database is damaged and cannot be read:\n\n"
            f"{PATHS.database_path}\n\n"
            "Restore it from a backup, or move it elsewhere to start fresh. "
            "Starting fresh means creating your baselines again."
        )
    elif isinstance(error, DatabaseUnavailableError):
        message = (
            "The SentinelLite database could not be opened:\n\n"
            f"{PATHS.database_path}\n\n"
            "Another program may be using it, the disk may be full, or you may not "
            "have permission to open it. Your baselines have not been deleted.\n\n"
            "Wait a moment and try again. If this keeps happening, check the "
            f"application log for details:\n\n{PATHS.log_file}"
        )
    else:
        message = (
            "The application encountered an unexpected error.\n\n"
            f"Check the application log for details:\n\n{PATHS.log_file}"
        )
    try:
        dialogs.show_startup_error(f"{APP_NAME} Could Not Start", message)
    except Exception:
        logger.exception("Failed to show the startup error dialog.")


def _report_unusable_data_folder(error: OSError) -> None:
    """Tell the user that the log cannot be written, so there is no log to refer to."""
    message = (
        "SentinelLite could not write to its data folder:\n\n"
        f"{PATHS.data_dir}\n\n"
        "The disk may be full, or you may not have permission to change this folder.\n\n"
        f"The system reported: {error.strerror or 'unknown error'}"
    )
    try:
        dialogs.show_startup_error(f"{APP_NAME} Could Not Start", message)
    except Exception:
        logger.exception("Failed to show the startup error dialog.")


def main(argv: list[str] | None = None) -> int:
    """Configure logging, build the main window, and run the GUI event loop.

    With ``--scheduled-scan`` (used by Windows Task Scheduler, PROJECT_SPEC.md
    section 20) a headless scan runs instead and no window is opened.

    Returns a process exit code (0 on a normal, clean shutdown; 1 if the
    application could not start).
    """
    args = sys.argv[1:] if argv is None else argv
    scheduled = "--scheduled-scan" in args
    try:
        log_file = configure_logging()
    except OSError as error:
        # Nothing can be logged. An unattended scan must not wait on a dialog.
        if not scheduled:
            _report_unusable_data_folder(error)
        return 1
    logger.info("%s v%s starting up.", APP_NAME, APP_VERSION)
    logger.debug("Log file: %s", log_file)

    if scheduled:
        return run_headless_scheduled_scan()

    try:
        window = MainWindow()
    except Exception as error:
        logger.exception("Failed to create the main window.")
        _report_startup_failure(error)
        return 1

    try:
        window.mainloop()
    finally:
        logger.info("%s shutting down.", APP_NAME)

    return 0


if __name__ == "__main__":
    sys.exit(main())
