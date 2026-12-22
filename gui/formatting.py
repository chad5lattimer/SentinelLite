"""Display-text helpers shared by the SentinelLite windows."""

from __future__ import annotations

from datetime import datetime

from core.scanner import ScanSummary


def format_display_time(iso_timestamp: str) -> str:
    """Render an ISO-8601 timestamp as friendly local time, e.g. "Aug 26, 2026 12:31 AM"."""
    try:
        parsed = datetime.fromisoformat(iso_timestamp)
    except ValueError:
        return iso_timestamp
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone()  # timestamps are stored in UTC
    return parsed.strftime("%b %d, %Y %I:%M %p")


def scan_outcome_text(summary: ScanSummary) -> str:
    """Return the completed-scan status wording from PROJECT_SPEC.md section 24."""
    if summary.errors:
        return "⚠ Scan Completed With Errors"
    if summary.modified or summary.new or summary.deleted:
        return "⚠ Changes Detected"
    return "✓ No Changes Detected"
