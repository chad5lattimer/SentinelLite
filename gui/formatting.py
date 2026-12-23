"""Display-text helpers shared by the SentinelLite windows."""

from __future__ import annotations

import re
from datetime import datetime

from core.scanner import FOLDER_ERROR_PREFIX, ScanSummary

#: Python's text for an ``OSError``, e.g. "[Errno 13] Permission denied: 'a.txt'".
_OS_ERROR_PATTERN = re.compile(r"\[(Errno|WinError) (\d+)\] (.*)", re.DOTALL)
_TRAILING_FILENAME_PATTERN = re.compile(r""": (?:'.*'|".*")$""", re.DOTALL)

_ACCESS_DENIED = "Access was denied. You may not have permission, or another program may be using it."
_IN_USE = "Another program is using it."
_MISSING = "It was moved or deleted during the scan."
_READ_FAILURE = "The drive reported a read error."

#: Plain-language reasons (section 18) for the errors a scan commonly meets.
_OS_ERROR_REASONS = {
    ("Errno", 1): _ACCESS_DENIED,
    ("Errno", 2): _MISSING,
    ("Errno", 5): _READ_FAILURE,
    ("Errno", 13): _ACCESS_DENIED,
    ("WinError", 2): _MISSING,
    ("WinError", 3): _MISSING,
    ("WinError", 5): _ACCESS_DENIED,
    ("WinError", 32): _IN_USE,
    ("WinError", 33): _IN_USE,
}


def format_display_time(iso_timestamp: str) -> str:
    """Render an ISO-8601 timestamp as friendly local time, e.g. "Aug 26, 2026 12:31 AM"."""
    try:
        parsed = datetime.fromisoformat(iso_timestamp)
    except ValueError:
        return iso_timestamp
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone()  # timestamps are stored in UTC
    return parsed.strftime("%b %d, %Y %I:%M %p")


def format_duration(seconds: float) -> str:
    """Render a duration in whole seconds, e.g. "12 s" or "2 min 5 s"."""
    minutes, remaining = divmod(int(seconds), 60)
    return f"{minutes} min {remaining} s" if minutes else f"{remaining} s"


def scan_outcome_text(summary: ScanSummary) -> str:
    """Return the completed-scan status wording from PROJECT_SPEC.md section 24."""
    changed = summary.modified or summary.new or summary.deleted
    if changed and summary.errors:
        # Naming only the errors would hide the changes, e.g. in a folder
        # where one file is always locked.
        return "⚠ Changes Detected, With Errors"
    if summary.errors:
        return "⚠ Scan Completed With Errors"
    if changed:
        return "⚠ Changes Detected"
    return "✓ No Changes Detected"


def describe_task_failure(error: Exception) -> str:
    """Say in plain language why a scan or baseline could not be completed."""
    if isinstance(error, NotADirectoryError):
        return (
            "The folder is not available. It may have been moved or deleted, or its "
            "drive may be disconnected.\n\nMake sure the folder is there, then try again."
        )
    return "Check the application log for details."


def describe_read_error(message: str | None) -> str:
    """Turn a scan result's stored error message into a plain-language reason.

    Unrecognized system errors keep the system's own wording, without the
    error code and the file name.
    """
    if not message:
        return "No reason was recorded."
    if message.startswith(FOLDER_ERROR_PREFIX):
        reason = describe_read_error(message[len(FOLDER_ERROR_PREFIX):])
        return f"The folder containing it could not be read. {reason}"
    match = _OS_ERROR_PATTERN.fullmatch(message)
    if match is None:
        return message
    kind, code, text = match.groups()
    known_reason = _OS_ERROR_REASONS.get((kind, int(code)))
    return known_reason or f"The system reported: {_TRAILING_FILENAME_PATTERN.sub('', text)}"
