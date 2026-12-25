"""Run 5 GUI integration tests (PROJECT_SPEC.md section 30).

Covers the full acceptance-criteria workflow:

    Launch -> Select folder -> Create baseline -> Change a file -> Scan
    -> View MODIFIED result

plus the accidental-replacement confirmation (section 9) and that a
failed scan surfaces a user-friendly error rather than crashing
(section 18). All modal dialogs (folder picker, confirmations,
info/error boxes) are monkeypatched so tests never block on real user
input, and the Tk event loop is pumped manually to let the background
worker's queued messages run -- consistent with
``tests/test_foundation.py``'s pattern of skipping when no display is
available.
"""

from __future__ import annotations

import time

import pytest

from core.models import ScanStatus


def _require_display():
    tk = pytest.importorskip("tkinter")
    pytest.importorskip("customtkinter")
    try:
        probe = tk.Tk()
        probe.destroy()
    except tk.TclError:
        pytest.skip("No display available for GUI test.")
    return tk


def _pump_until(window, predicate, timeout: float = 20.0) -> None:
    """Run the real Tk event loop until ``predicate()`` is true.

    This drives ``mainloop()`` as the real app does (``app.py``). The poll
    callback runs on the GUI thread, so it is safe. The timeout is generous
    because coverage tracing slows the background worker considerably.
    """
    deadline = time.monotonic() + timeout

    def poll() -> None:
        if predicate() or time.monotonic() > deadline:
            window.quit()
        else:
            window.after(15, poll)

    window.after(15, poll)
    window.mainloop()

    if not predicate():
        raise AssertionError("Timed out waiting for background task to complete.")


@pytest.fixture
def gui_window(tmp_path, monkeypatch):
    _require_display()

    from gui import dialogs
    from gui.main_window import MainWindow

    # Never let a real modal dialog block the test.
    monkeypatch.setattr(dialogs, "show_info", lambda *a, **k: None)
    monkeypatch.setattr(dialogs, "show_error", lambda *a, **k: None)

    window = MainWindow(db_path=tmp_path / "test.db")
    try:
        yield window
    finally:
        window.destroy()


def test_full_workflow_select_baseline_modify_scan(tmp_path, gui_window):
    """The exact Run 5 acceptance scenario, section 30."""
    monitored = tmp_path / "Monitored"
    monitored.mkdir()
    (monitored / "unchanged.txt").write_text("same")
    (monitored / "modified.txt").write_text("before")

    window = gui_window

    # Select folder.
    window._set_directory(monitored)
    assert window._baseline is None
    assert str(window.create_baseline_button.cget("state")) == "normal"
    assert str(window.scan_now_button.cget("state")) == "disabled"

    # Create baseline.
    window._on_create_baseline()
    _pump_until(window, lambda: not window._scan_in_progress)

    assert window._baseline is not None
    assert window._baseline.file_count == 2
    assert str(window.scan_now_button.cget("state")) == "normal"
    assert window.status_label.cget("text") == "Baseline Ready"

    # Change a file, then scan.
    (monitored / "modified.txt").write_text("after")
    (monitored / "new.txt").write_text("new")

    window._on_scan_now()
    _pump_until(window, lambda: not window._scan_in_progress)

    results_by_path = {result.path: result.status for result in window.results_view._results}
    assert results_by_path["unchanged.txt"] == ScanStatus.UNCHANGED
    assert results_by_path["modified.txt"] == ScanStatus.MODIFIED
    assert results_by_path["new.txt"] == ScanStatus.NEW
    assert window.status_label.cget("text") == "⚠ Changes Detected"
    assert window.last_scan_label.cget("text") != "Last scan: never"


def test_scan_with_no_changes_shows_no_changes_detected(tmp_path, gui_window):
    monitored = tmp_path / "Monitored"
    monitored.mkdir()
    (monitored / "a.txt").write_text("same")

    window = gui_window
    window._set_directory(monitored)
    window._on_create_baseline()
    _pump_until(window, lambda: not window._scan_in_progress)

    window._on_scan_now()
    _pump_until(window, lambda: not window._scan_in_progress)

    assert window.status_label.cget("text") == "✓ No Changes Detected"


def test_create_baseline_requires_confirmation_to_replace(tmp_path, gui_window, monkeypatch):
    from gui import dialogs

    monitored = tmp_path / "Monitored"
    monitored.mkdir()
    (monitored / "a.txt").write_text("one")

    window = gui_window
    window._set_directory(monitored)
    window._on_create_baseline()
    _pump_until(window, lambda: not window._scan_in_progress)
    first_baseline_id = window._baseline.baseline_id

    # Decline the replacement warning -- baseline must be unchanged.
    monkeypatch.setattr(dialogs, "confirm_replace_baseline", lambda parent: False)
    window._on_create_baseline()
    assert window._baseline.baseline_id == first_baseline_id

    # Accept -- a new baseline is created.
    monkeypatch.setattr(dialogs, "confirm_replace_baseline", lambda parent: True)
    window._on_create_baseline()
    _pump_until(window, lambda: not window._scan_in_progress)
    assert window._baseline.baseline_id != first_baseline_id


def test_scan_of_removed_directory_reports_error_not_crash(tmp_path, gui_window):
    """PROJECT_SPEC.md section 18: errors must be user-friendly, never crash."""
    monitored = tmp_path / "Monitored"
    monitored.mkdir()
    (monitored / "a.txt").write_text("one")

    window = gui_window
    window._set_directory(monitored)
    window._on_create_baseline()
    _pump_until(window, lambda: not window._scan_in_progress)

    # Remove the monitored directory entirely before scanning.
    import shutil

    shutil.rmtree(monitored)

    window._on_scan_now()
    _pump_until(window, lambda: not window._scan_in_progress)

    assert window.status_label.cget("text") == "✕ Scan Error"


def test_uncaught_callback_exception_shows_fatal_error_not_crash(gui_window, monkeypatch):
    """PROJECT_SPEC.md section 24 ("Fatal application error") + section 18.

    An exception raised synchronously inside a Tk callback (bypassing the
    background-task error handling entirely) must not crash the app or
    vanish silently -- it must be logged and surfaced to the user via
    ``report_callback_exception`` (gui/main_window.py).
    """
    import sys

    from gui import dialogs

    window = gui_window
    shown: list[tuple[str, str]] = []
    monkeypatch.setattr(
        dialogs, "show_error", lambda parent, title, message: shown.append((title, message))
    )

    try:
        raise RuntimeError("boom")
    except RuntimeError:
        window.report_callback_exception(*sys.exc_info())

    assert shown, "Expected a user-facing error dialog for the uncaught exception."
    assert "unexpected error" in shown[0][1].lower()
    # The window must remain fully usable afterwards.
    assert window.winfo_exists()


def test_switching_folders_finds_each_folders_own_baseline(tmp_path, gui_window):
    folder_a = tmp_path / "A"
    folder_a.mkdir()
    (folder_a / "a.txt").write_text("one")
    folder_b = tmp_path / "B"
    folder_b.mkdir()
    (folder_b / "b.txt").write_text("two")

    window = gui_window

    window._set_directory(folder_a)
    window._on_create_baseline()
    _pump_until(window, lambda: not window._scan_in_progress)
    baseline_a_id = window._baseline.baseline_id

    window._set_directory(folder_b)
    assert window._baseline is None  # B has no baseline yet
    window._on_create_baseline()
    _pump_until(window, lambda: not window._scan_in_progress)
    baseline_b_id = window._baseline.baseline_id
    assert baseline_b_id != baseline_a_id

    # Switching back to A should find A's baseline again, not B's.
    window._set_directory(folder_a)
    assert window._baseline is not None
    assert window._baseline.baseline_id == baseline_a_id


def test_results_view_filter_shows_only_matching_status():
    _require_display()

    from core.scanner import ScanResult
    from gui.results_view import ResultsView

    import tkinter as tk

    root = tk.Tk()
    try:
        view = ResultsView(root)
        view.set_results(
            [
                ScanResult(path="a.txt", status=ScanStatus.MODIFIED, baseline_hash="a", current_hash="b", size=1),
                ScanResult(path="b.txt", status=ScanStatus.NEW, current_hash="c", size=2),
                ScanResult(path="c.txt", status=ScanStatus.UNCHANGED, baseline_hash="d", current_hash="d", size=3),
            ]
        )
        assert len(view.tree.get_children()) == 3

        view._on_filter_changed("Modified")
        assert len(view.tree.get_children()) == 1

        view._on_filter_changed("All")
        assert len(view.tree.get_children()) == 3
    finally:
        root.destroy()


def test_results_view_summary_groups_thousands():
    _require_display()
    import customtkinter as ctk

    from core.scanner import ScanResult
    from gui.results_view import ResultsView

    root = ctk.CTk()
    try:
        view = ResultsView(root)
        view.set_results([ScanResult(f"{i}.txt", ScanStatus.UNCHANGED) for i in range(1273)])
        assert view._summary_labels["Unchanged"].cget("text") == "Unchanged: 1,273"
    finally:
        root.destroy()


def test_results_view_export_buttons_enable_with_results_and_invoke_callbacks():
    _require_display()

    from core.scanner import ScanResult
    from gui.results_view import ResultsView

    import tkinter as tk

    root = tk.Tk()
    try:
        csv_calls = []
        json_calls = []
        view = ResultsView(
            root, on_export_csv=lambda: csv_calls.append(True), on_export_json=lambda: json_calls.append(True)
        )

        # No results yet -- export is not meaningful.
        assert str(view.export_csv_button.cget("state")) == "disabled"
        assert str(view.export_json_button.cget("state")) == "disabled"

        view.set_results([ScanResult(path="a.txt", status=ScanStatus.NEW, current_hash="a", size=1)])
        assert str(view.export_csv_button.cget("state")) == "normal"
        assert str(view.export_json_button.cget("state")) == "normal"

        view._handle_export_csv()
        view._handle_export_json()
        assert csv_calls == [True]
        assert json_calls == [True]

        # Clearing the results (e.g. a new folder is selected) disables
        # export again -- there is nothing left to export.
        view.clear()
        assert str(view.export_csv_button.cget("state")) == "disabled"
        assert str(view.export_json_button.cget("state")) == "disabled"
    finally:
        root.destroy()


def test_export_csv_and_json_write_files_for_last_scan(tmp_path, gui_window, monkeypatch):
    """PROJECT_SPEC.md section 31 (Run 6): Scan -> View results -> Export
    CSV -> Export JSON, and the exported files contain accurate results.
    """
    import csv
    import json

    from gui import dialogs

    monitored = tmp_path / "Monitored"
    monitored.mkdir()
    (monitored / "a.txt").write_text("one")

    window = gui_window
    window._set_directory(monitored)

    # Nothing to export before a scan has run.
    assert window._last_scan_id is None
    window._on_export_csv()  # must be a no-op, not raise

    window._on_create_baseline()
    _pump_until(window, lambda: not window._scan_in_progress)

    (monitored / "b.txt").write_text("two")
    window._on_scan_now()
    _pump_until(window, lambda: not window._scan_in_progress)

    assert window._last_scan_id is not None
    assert len(window._last_scan_results) == 2

    csv_destination = tmp_path / "results.csv"
    json_destination = tmp_path / "results.json"
    destinations = iter([str(csv_destination), str(json_destination)])
    monkeypatch.setattr(dialogs, "choose_export_destination", lambda *a, **k: next(destinations))

    window._on_export_csv()
    window._on_export_json()

    with csv_destination.open(newline="", encoding="utf-8-sig") as file:
        rows = list(csv.DictReader(file))
    assert {row["path"] for row in rows} == {"a.txt", "b.txt"}

    payload = json.loads(json_destination.read_text(encoding="utf-8"))
    assert payload["scan_id"] == window._last_scan_id
    assert payload["root_directory"] == str(window._baseline.root_directory)
    assert {row["path"] for row in payload["results"]} == {"a.txt", "b.txt"}


def test_export_cancelled_dialog_does_not_write_a_file(tmp_path, gui_window, monkeypatch):
    from gui import dialogs

    monitored = tmp_path / "Monitored"
    monitored.mkdir()
    (monitored / "a.txt").write_text("one")

    window = gui_window
    window._set_directory(monitored)
    window._on_create_baseline()
    _pump_until(window, lambda: not window._scan_in_progress)
    window._on_scan_now()
    _pump_until(window, lambda: not window._scan_in_progress)

    monkeypatch.setattr(dialogs, "choose_export_destination", lambda *a, **k: None)
    # Must not raise even though the user cancelled the save dialog.
    window._on_export_csv()
    window._on_export_json()


# ----------------------------------------------------------------------
# Run 12 additions: gap closure for branches that existed but were never
# actually exercised by any test (guard clauses, error paths, sorting).
# Found via `pytest --cov`; no production behavior changed.
# ----------------------------------------------------------------------


def test_format_display_time_falls_back_to_raw_string_for_malformed_input():
    """An unparsable timestamp is shown as-is rather than raising."""
    _require_display()

    from gui.formatting import format_display_time

    assert format_display_time("not-a-timestamp") == "not-a-timestamp"


def test_change_folder_selects_directory_via_dialog(tmp_path, gui_window, monkeypatch):
    """PROJECT_SPEC.md section 11.2 "[ Change Folder ]" -- the real dialog
    path, as opposed to ``_set_directory`` which the other tests call
    directly to bypass the folder picker.
    """
    from gui import dialogs

    chosen = tmp_path / "Chosen"
    chosen.mkdir()

    window = gui_window
    monkeypatch.setattr(dialogs, "choose_directory", lambda *a, **k: str(chosen))
    window._on_change_folder()

    assert window._directory == chosen.resolve()


def test_change_folder_cancelled_dialog_is_a_noop(tmp_path, gui_window, monkeypatch):
    from gui import dialogs

    monitored = tmp_path / "Monitored"
    monitored.mkdir()

    window = gui_window
    window._set_directory(monitored)
    monkeypatch.setattr(dialogs, "choose_directory", lambda *a, **k: "")
    window._on_change_folder()

    assert window._directory == monitored.resolve()


def test_change_folder_no_op_while_scan_in_progress(gui_window, monkeypatch):
    from gui import dialogs

    window = gui_window
    calls = []
    monkeypatch.setattr(dialogs, "choose_directory", lambda *a, **k: calls.append(True))
    window._scan_in_progress = True
    window._on_change_folder()

    assert calls == []


def test_create_baseline_no_op_without_directory(gui_window):
    window = gui_window
    assert window._directory is None
    window._on_create_baseline()  # must not raise
    assert window._baseline is None


def test_create_baseline_no_op_while_scan_in_progress(tmp_path, gui_window):
    monitored = tmp_path / "Monitored"
    monitored.mkdir()

    window = gui_window
    window._set_directory(monitored)
    window._scan_in_progress = True
    window._on_create_baseline()  # must not raise or start a second task

    assert window._baseline is None


def test_scan_now_no_op_without_baseline(gui_window):
    window = gui_window
    window._on_scan_now()  # must not raise
    assert window._last_scan_id is None


def test_scan_now_no_op_while_scan_in_progress(tmp_path, gui_window):
    monitored = tmp_path / "Monitored"
    monitored.mkdir()
    (monitored / "a.txt").write_text("one")

    window = gui_window
    window._set_directory(monitored)
    window._on_create_baseline()
    _pump_until(window, lambda: not window._scan_in_progress)

    window._scan_in_progress = True
    window._on_scan_now()  # must not raise or start a second task

    assert window._last_scan_id is None


def test_baseline_creation_failure_shows_error_dialog(tmp_path, gui_window, monkeypatch):
    """PROJECT_SPEC.md section 18: an unexpected failure while creating a
    baseline must be reported to the user, not crash the app.
    """
    import gui.main_window as main_window
    from gui import dialogs

    monitored = tmp_path / "Monitored"
    monitored.mkdir()

    def _boom(*a, **k):
        raise RuntimeError("disk exploded")

    window = gui_window
    window._set_directory(monitored)
    monkeypatch.setattr(main_window, "create_baseline", _boom)

    shown = []
    monkeypatch.setattr(dialogs, "show_error", lambda parent, title, message: shown.append(title))

    window._on_create_baseline()
    _pump_until(window, lambda: not window._scan_in_progress)

    assert window._baseline is None
    assert shown == ["Unable to Create Baseline"]
    assert window.status_label.cget("text") == "The application encountered an unexpected error."


def test_baseline_created_with_unreadable_files_logs_a_warning(tmp_path, gui_window, monkeypatch, caplog):
    """PROJECT_SPEC.md section 7.3: unreadable files are excluded from the
    baseline but reported, not silently dropped.
    """
    import logging

    import gui.main_window as main_window
    from core.baseline import Baseline
    from core.models import FileError

    monitored = tmp_path / "Monitored"
    monitored.mkdir()

    fake_baseline = Baseline(root_directory=str(monitored), created_at="2026-01-01T00:00:00+00:00", application_version="test")
    fake_errors = [FileError(path="secret.txt", message="Permission denied")]
    monkeypatch.setattr(
        main_window, "create_baseline", lambda *a, **k: (fake_baseline, fake_errors)
    )

    shown = []
    monkeypatch.setattr(main_window.dialogs, "show_info", lambda _parent, _title, message: shown.append(message))

    window = gui_window
    window._set_directory(monitored)
    with caplog.at_level(logging.WARNING):
        window._on_create_baseline()
        _pump_until(window, lambda: not window._scan_in_progress)

    assert window._baseline is not None
    assert any("unreadable file" in record.message for record in caplog.records)
    assert "1 file(s) or folder(s) could not be read" in shown[0]


def test_scan_completed_with_errors_shows_errors_status(tmp_path, gui_window, monkeypatch):
    """PROJECT_SPEC.md section 24: "Scan completed with errors" state."""
    import gui.main_window as main_window
    from core.models import ScanStatus
    from core.scanner import ScanResult

    monitored = tmp_path / "Monitored"
    monitored.mkdir()
    (monitored / "a.txt").write_text("one")

    window = gui_window
    window._set_directory(monitored)
    window._on_create_baseline()
    _pump_until(window, lambda: not window._scan_in_progress)

    error_result = ScanResult(path="unreadable.txt", status=ScanStatus.ERROR, error_message="Permission denied")
    monkeypatch.setattr(main_window, "run_scan", lambda *a, **k: [error_result])

    window._on_scan_now()
    _pump_until(window, lambda: not window._scan_in_progress)

    assert window.status_label.cget("text") == "⚠ Scan Completed With Errors"


def test_export_write_failure_shows_error_dialog(tmp_path, gui_window, monkeypatch):
    """PROJECT_SPEC.md section 18: a failed export must not crash the app."""
    from gui import dialogs
    from reports import exporter

    monitored = tmp_path / "Monitored"
    monitored.mkdir()
    (monitored / "a.txt").write_text("one")

    window = gui_window
    window._set_directory(monitored)
    window._on_create_baseline()
    _pump_until(window, lambda: not window._scan_in_progress)
    window._on_scan_now()
    _pump_until(window, lambda: not window._scan_in_progress)

    monkeypatch.setattr(
        dialogs, "choose_export_destination", lambda *a, **k: str(tmp_path / "results.csv")
    )

    def _boom(*a, **k):
        raise OSError("disk full")

    monkeypatch.setattr(exporter, "export_csv", _boom)
    shown = []
    monkeypatch.setattr(dialogs, "show_error", lambda parent, title, message: shown.append(title))
    info_shown = []
    monkeypatch.setattr(dialogs, "show_info", lambda parent, title, message: info_shown.append(title))

    window._on_export_csv()

    assert shown == ["Export Failed"]
    assert info_shown == []  # the failure dialog replaces the success one, not both


def test_report_callback_exception_logs_if_error_dialog_itself_fails(gui_window, monkeypatch, caplog):
    """The fatal-error handler must not itself raise even if showing the
    error dialog fails (e.g. Tk is already in a bad state)."""
    import logging
    import sys

    from gui import dialogs

    def _broken_dialog(*a, **k):
        raise RuntimeError("dialog broken")

    window = gui_window
    monkeypatch.setattr(dialogs, "show_error", _broken_dialog)

    try:
        raise RuntimeError("original failure")
    except RuntimeError:
        with caplog.at_level(logging.ERROR):
            window.report_callback_exception(*sys.exc_info())  # must not raise

    assert any("Failed to show the fatal-error dialog" in record.message for record in caplog.records)


def test_on_close_closes_the_database_connection(tmp_path):
    """PROJECT_SPEC.md section 22: the database connection must be released
    on shutdown, not leaked."""
    import sqlite3

    _require_display()
    from gui.main_window import MainWindow

    window = MainWindow(db_path=tmp_path / "test.db")
    connection = window._connection
    window._on_close()

    with pytest.raises(sqlite3.ProgrammingError):
        connection.execute("SELECT 1")


def test_results_view_sort_by_column_toggles_order(gui_window):
    """PROJECT_SPEC.md section 12: the results table must be sortable by
    clicking a column header (wired to ``Treeview.heading(..., command=)``).
    """
    from core.models import ScanStatus
    from core.scanner import ScanResult

    view = gui_window.results_view
    view.set_results(
        [
            ScanResult(path="b.txt", status=ScanStatus.NEW, current_hash="b", size=2),
            ScanResult(path="a.txt", status=ScanStatus.NEW, current_hash="a", size=1),
            ScanResult(path="c.txt", status=ScanStatus.NEW, current_hash="c", size=3),
        ]
    )

    view._sort_by("file")
    ascending = [view.tree.item(row)["values"][1] for row in view.tree.get_children()]
    assert ascending == ["a.txt", "b.txt", "c.txt"]

    # Clicking the same header again reverses the order.
    view._sort_by("file")
    descending = [view.tree.item(row)["values"][1] for row in view.tree.get_children()]
    assert descending == ["c.txt", "b.txt", "a.txt"]


def test_scheduled_scans_dialog_saves_via_apply(tmp_path, gui_window, monkeypatch):
    from core.scheduler import ScheduleConfig, ScheduleSettings
    from gui.schedule_dialog import ScheduleDialog

    applied = []
    dialog = ScheduleDialog(gui_window, tmp_path / "schedule.json", apply=lambda s, p: applied.append((s, p)))
    dialog.enabled_var.set(True)
    dialog.frequency_var.set("Weekly")
    dialog.time_var.set("9:30 PM")
    assert dialog._on_save() is True
    assert applied == [(ScheduleSettings(True, ScheduleConfig("Weekly", "21:30")), tmp_path / "schedule.json")]


def test_scheduled_scans_dialog_rejects_invalid_time(tmp_path, gui_window):
    from gui.schedule_dialog import ScheduleDialog

    applied = []
    dialog = ScheduleDialog(gui_window, tmp_path / "schedule.json", apply=lambda s, p: applied.append(s))
    dialog.time_var.set("25:00")
    try:
        assert dialog._on_save() is False
        assert applied == []
    finally:
        dialog.destroy()


def test_scheduled_scans_button_opens_dialog(gui_window):
    dialog = gui_window._on_scheduled_scans()
    try:
        assert dialog.winfo_exists()
        assert dialog.time_var.get() == "02:00 AM"
    finally:
        dialog.destroy()


@pytest.mark.skipif(not hasattr(time, "tzset"), reason="time.tzset is POSIX-only.")
def test_format_display_time_converts_utc_to_local_time(monkeypatch):
    pytest.importorskip("tkinter")
    from gui.formatting import format_display_time

    with monkeypatch.context() as patch:
        patch.setenv("TZ", "EST5EDT,M3.2.0,M11.1.0")
        time.tzset()
        formatted = format_display_time("2026-08-26T04:31:00+00:00")
    time.tzset()
    assert formatted == "Aug 26, 2026 12:31 AM"


def test_reselecting_a_folder_shows_its_last_saved_scan(tmp_path, gui_window):
    monitored = tmp_path / "Monitored"
    monitored.mkdir()
    (monitored / "a.txt").write_text("a")
    window = gui_window
    window._set_directory(monitored)
    window._on_create_baseline()
    _pump_until(window, lambda: not window._scan_in_progress)
    window._on_scan_now()
    _pump_until(window, lambda: not window._scan_in_progress)
    after_scan = window.last_scan_label.cget("text")

    window._set_directory(monitored)

    assert after_scan != "Last scan: never"
    assert window.last_scan_label.cget("text") == after_scan


def test_selecting_a_folder_shows_what_a_scheduled_scan_found(tmp_path, gui_window):
    """Changes found by an unattended scan must not show only as "Baseline Ready"."""
    from core.scheduler import run_scheduled_scan

    monitored = tmp_path / "Monitored"
    monitored.mkdir()
    (monitored / "a.txt").write_text("before")
    window = gui_window
    window._set_directory(monitored)
    window._on_create_baseline()
    _pump_until(window, lambda: not window._scan_in_progress)

    run_scheduled_scan(window._db_path, tmp_path / "exports")
    window._set_directory(monitored)
    assert window.last_scan_label.cget("text").endswith("✓ No Changes Detected")

    (monitored / "a.txt").write_text("after")
    run_scheduled_scan(window._db_path, tmp_path / "exports")
    window._set_directory(monitored)
    assert window.last_scan_label.cget("text").endswith("⚠ Changes Detected")


def test_scan_history_reopens_and_exports_a_past_scan(tmp_path, gui_window, monkeypatch):
    """Section 31: past scans can be browsed, reopened and exported."""
    import json

    from gui import dialogs

    monitored = tmp_path / "Monitored"
    monitored.mkdir()
    (monitored / "a.txt").write_text("before")
    window = gui_window
    assert str(window.history_button.cget("state")) == "disabled"
    window._set_directory(monitored)
    window._on_create_baseline()
    _pump_until(window, lambda: not window._scan_in_progress)

    window._on_scan_now()
    _pump_until(window, lambda: not window._scan_in_progress)
    clean_scan_id = window._last_scan_id
    (monitored / "a.txt").write_text("after")
    window._on_scan_now()
    _pump_until(window, lambda: not window._scan_in_progress)
    changed_scan_id = window._last_scan_id

    # Replacing the baseline must not hide the earlier scans.
    monkeypatch.setattr(dialogs, "confirm_replace_baseline", lambda parent: True)
    window._on_create_baseline()
    _pump_until(window, lambda: not window._scan_in_progress)

    dialog = window._on_scan_history()
    assert dialog.tree.get_children() == (str(changed_scan_id), str(clean_scan_id))
    assert dialog.tree.set(str(changed_scan_id), "outcome") == "⚠ Changes Detected"
    assert str(dialog.view_button.cget("state")) == "disabled"
    dialog.tree.selection_set(str(changed_scan_id))
    window.update()
    assert str(dialog.view_button.cget("state")) == "normal"
    dialog._view_selected()

    assert not dialog.winfo_exists()
    assert [r.status for r in window.results_view._results] == [ScanStatus.MODIFIED]
    status = window.status_label.cget("text")
    assert status.startswith("Past scan from ") and status.endswith("⚠ Changes Detected")

    destination = tmp_path / "past.json"
    monkeypatch.setattr(dialogs, "choose_export_destination", lambda *a, **k: str(destination))
    window._on_export_json()
    exported = json.loads(destination.read_text(encoding="utf-8"))
    assert exported["scan_id"] == changed_scan_id
    assert exported["summary"]["modified"] == 1


def test_scan_history_is_empty_for_unscanned_folder_and_closes_on_folder_change(tmp_path, gui_window):
    first, second = tmp_path / "First", tmp_path / "Second"
    first.mkdir()
    second.mkdir()
    gui_window._set_directory(first)

    dialog = gui_window._on_scan_history()
    assert dialog.tree.get_children() == ()
    assert dialog.message_label.cget("text").startswith("No scans have been saved yet")

    gui_window._set_directory(second)
    assert not dialog.winfo_exists()


def test_scan_history_read_failure_shows_error(tmp_path, gui_window, monkeypatch):
    import sqlite3

    from gui import dialogs, main_window

    def fail(*_args):
        raise sqlite3.DatabaseError("damaged")

    errors = []
    monkeypatch.setattr(main_window, "list_scans_for_directory", fail)
    monkeypatch.setattr(dialogs, "show_error", lambda _parent, title, _message: errors.append(title))
    gui_window._set_directory(tmp_path)

    assert gui_window._on_scan_history() is None
    assert errors == ["Unable to Open Scan History"]


def test_scan_survives_the_event_loop_being_busy(tmp_path, gui_window):
    """A worker must never call into Tk: Tk rejects such calls whenever the
    event loop is not running, which lost the scan and left the window stuck
    on "Scanning..." with every button disabled.
    """
    from core.scanner import list_scans

    monitored = tmp_path / "Monitored"
    monitored.mkdir()
    (monitored / "a.txt").write_text("one")

    window = gui_window
    window._set_directory(monitored)
    window._on_create_baseline()
    _pump_until(window, lambda: not window._scan_in_progress)

    window._on_scan_now()
    time.sleep(1.5)  # event loop not running; Tk gives up on foreign calls after 1s
    _pump_until(window, lambda: not window._scan_in_progress, timeout=5)

    assert len(list_scans(window._connection)) == 1
    assert window.status_label.cget("text") == "✓ No Changes Detected"


def test_scan_progress_shows_count_out_of_baseline_total(tmp_path, gui_window):
    """PROJECT_SPEC.md section 13: "Files processed: 742 / 1,284"."""
    monitored = tmp_path / "Monitored"
    monitored.mkdir()
    for index in range(4):
        (monitored / f"{index}.txt").write_text("x")

    window = gui_window
    window._set_directory(monitored)
    window._on_create_baseline()
    assert window.progress_bar.cget("mode") == "indeterminate"  # total not known yet
    _pump_until(window, lambda: not window._scan_in_progress)

    window._on_scan_now()
    assert window.progress_bar.cget("mode") == "determinate"
    window._update_progress(3, "2.txt", 4)
    assert "3 / 4" in window.progress_detail_label.cget("text")
    assert window.progress_bar.get() == pytest.approx(0.75)

    # More files than the baseline had: the total is no longer meaningful.
    window._update_progress(4, "new.txt", 4)
    assert "Files processed: 4\n" in window.progress_detail_label.cget("text")
    assert window.progress_bar.cget("mode") == "indeterminate"
    _pump_until(window, lambda: not window._scan_in_progress)


def test_slow_file_is_named_with_its_elapsed_time(tmp_path, gui_window, monkeypatch):
    """Section 13: hashing one very large file must not look like a freeze."""
    import threading

    from core import filesystem
    from gui import main_window

    monitored = tmp_path / "Monitored"
    monitored.mkdir()
    (monitored / "big.iso").write_text("x")
    release = threading.Event()
    monkeypatch.setattr(main_window, "_SLOW_FILE_SECONDS", 0.2)
    monkeypatch.setattr(filesystem, "calculate_sha256", lambda path: release.wait(20) and "0" * 64)

    window = gui_window
    window._set_directory(monitored)
    window._on_create_baseline()
    try:
        _pump_until(
            window,
            lambda: window.progress_detail_label.cget("text")
            == "Files processed: 0\nCurrent file: big.iso (0 s)",
            timeout=5,
        )
    finally:
        release.set()
        _pump_until(window, lambda: not window._scan_in_progress)


def test_format_duration():
    from gui.formatting import format_duration

    assert format_duration(12.9) == "12 s"
    assert format_duration(125) == "2 min 5 s"


def test_closing_the_window_during_a_scan_is_clean(tmp_path, monkeypatch):
    """The still-running worker must not raise once the window is gone."""
    import threading

    _require_display()
    from gui import main_window

    monitored = tmp_path / "Monitored"
    monitored.mkdir()
    release = threading.Event()
    finished = threading.Event()
    thread_errors = []
    monkeypatch.setattr(threading, "excepthook", lambda args: thread_errors.append(args.exc_value))

    def slow_create_baseline(root, progress_callback=None):
        release.wait(10)
        try:
            progress_callback(1, "a.txt")
        finally:
            finished.set()
        raise OSError("stop here")

    monkeypatch.setattr(main_window, "create_baseline", slow_create_baseline)
    window = main_window.MainWindow(db_path=tmp_path / "test.db")
    window._set_directory(monitored)
    window._on_create_baseline()
    worker = next(t for t in threading.enumerate() if t.name == "sentinellite-worker")
    window._on_close()
    release.set()
    worker.join(10)

    assert finished.is_set()
    assert not worker.is_alive()
    assert thread_errors == []


def test_dead_tk_objects_are_not_finalized_on_the_worker_thread(tmp_path, gui_window, monkeypatch):
    """Finalizing a closed window's fonts on the worker made it hang forever."""
    import gc
    import threading

    from gui import main_window

    finalized_on = []

    class FakeFont:
        def __init__(self):
            self.cycle = self

        def __del__(self):
            finalized_on.append(threading.current_thread())

    def collecting_create_baseline(*args, **kwargs):
        gc.collect()
        return create_baseline(*args, **kwargs)

    create_baseline = main_window.create_baseline
    monkeypatch.setattr(main_window, "create_baseline", collecting_create_baseline)
    monitored = tmp_path / "Monitored"
    monitored.mkdir()

    window = gui_window
    window._set_directory(monitored)
    FakeFont()
    window._on_create_baseline()
    _pump_until(window, lambda: not window._scan_in_progress)

    assert finalized_on == [threading.main_thread()]


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        ("[Errno 13] Permission denied: 'C:\\\\Docs\\\\a.txt'", "Access was denied."),
        ("[WinError 5] Access is denied: 'C:\\\\Docs'", "Access was denied."),
        ("[WinError 32] The process cannot access the file: 'a.txt'", "Another program is using it."),
        ("[Errno 2] No such file or directory: 'a.txt'", "It was moved or deleted during the scan."),
        (
            "Folder could not be read: [Errno 13] Permission denied: 'Docs'",
            "The folder containing it could not be read. Access was denied.",
        ),
        ("[Errno 22] Invalid argument: \"it's.txt\"", "The system reported: Invalid argument"),
        ("simulated failure", "simulated failure"),
        (None, "No reason was recorded."),
    ],
)
def test_describe_read_error_uses_plain_language(message, expected):
    pytest.importorskip("customtkinter")
    from gui.formatting import describe_read_error

    reason = describe_read_error(message)
    assert reason.startswith(expected)
    assert "Errno" not in reason and "WinError" not in reason and ".txt" not in reason


def test_results_view_explains_why_the_selected_file_is_an_error(tmp_path, gui_window, monkeypatch):
    """Section 18: the reason is visible without opening the log, also for past scans."""
    import core.filesystem as filesystem

    monitored = tmp_path / "Monitored"
    monitored.mkdir()
    (monitored / "good.txt").write_text("ok")
    (monitored / "locked.txt").write_text("secret")
    window = gui_window
    view = window.results_view
    window._set_directory(monitored)
    window._on_create_baseline()
    _pump_until(window, lambda: not window._scan_in_progress)
    assert not view.error_detail_label.grid_info()

    real_sha256 = filesystem.calculate_sha256

    def deny_locked(path, *args, **kwargs):
        if path.name == "locked.txt":
            raise PermissionError(13, "Permission denied", str(path))
        return real_sha256(path, *args, **kwargs)

    monkeypatch.setattr(filesystem, "calculate_sha256", deny_locked)
    window._on_scan_now()
    _pump_until(window, lambda: not window._scan_in_progress)

    def select(name: str) -> str:
        row = next(row for row, result in view._result_by_row.items() if result.path == name)
        view.tree.selection_set(row)
        window.update()
        return view.error_detail_label.cget("text")

    hint = "Select a file marked ERROR to see why it could not be read."
    assert view.error_detail_label.grid_info()
    assert view.error_detail_label.cget("text") == hint
    assert select("locked.txt").startswith("Unable to read locked.txt\nAccess was denied.")
    assert select("good.txt") == hint

    # Re-rendering drops the selection, so the reason must not linger.
    select("locked.txt")
    view._on_filter_changed("Errors")
    assert view.error_detail_label.cget("text") == hint

    # The reason is saved with the scan, so it survives reopening from history.
    past_scan = next(iter(window._on_scan_history()._scans.values()))
    window._show_past_scan(past_scan)
    assert select("locked.txt").startswith("Unable to read locked.txt\nAccess was denied.")

    window._set_directory(tmp_path)
    assert not view.error_detail_label.grid_info()


def test_results_rows_stay_visible_at_the_minimum_window_size(tmp_path, gui_window):
    """With a baseline loaded and an error explained, the table must not be squeezed out."""
    from core.scanner import ScanResult

    monitored = tmp_path / "Monitored"
    monitored.mkdir()
    (monitored / "a.txt").write_text("a")
    window = gui_window
    window._set_directory(monitored)
    window._on_create_baseline()
    _pump_until(window, lambda: not window._scan_in_progress)

    view = window.results_view
    view.set_results([ScanResult(f"{i}.txt", ScanStatus.ERROR, error_message="failed") for i in range(5)])
    first, second = view.tree.get_children()[:2]
    view.tree.selection_set(first)
    min_width, min_height = window.wm_minsize()
    window.wm_geometry(f"{min_width}x{min_height}")
    _pump_until(window, lambda: window.winfo_height() == min_height)
    window.update()

    _x, y, _width, height = view.tree.bbox(second)
    assert y + height <= view.tree.winfo_height()


def test_drive_lost_during_a_scan_is_explained_and_not_saved(tmp_path, gui_window, monkeypatch):
    from core import filesystem
    from core.scanner import list_scans
    from gui import dialogs

    monitored = tmp_path / "Monitored"
    for name in ("a", "b"):
        (monitored / name).mkdir(parents=True)
        (monitored / name / "file.txt").write_text("content")

    window = gui_window
    window._set_directory(monitored)
    window._on_create_baseline()
    _pump_until(window, lambda: not window._scan_in_progress)

    real_hash = filesystem.calculate_sha256

    def hash_then_disconnect(path, **kwargs):
        digest = real_hash(path, **kwargs)
        monitored.rename(tmp_path / "away")
        return digest

    errors = []
    monkeypatch.setattr(filesystem, "calculate_sha256", hash_then_disconnect)
    monkeypatch.setattr(dialogs, "show_error", lambda _parent, title, message: errors.append((title, message)))
    window._on_scan_now()
    _pump_until(window, lambda: not window._scan_in_progress)

    assert window.status_label.cget("text") == "✕ Scan Error"
    assert [title for title, _ in errors] == ["Scan Error"]
    assert "drive may be disconnected" in errors[0][1]
    assert window.results_view._results == []
    assert list_scans(window._connection) == []


def test_failed_baseline_lookup_keeps_the_previous_folder(tmp_path, gui_window, monkeypatch):
    """The new folder must never be shown with the old folder's baseline."""
    import sqlite3

    from gui import main_window

    first, second = tmp_path / "First", tmp_path / "Second"
    first.mkdir()
    second.mkdir()

    window = gui_window
    window._set_directory(first)

    def fail(*_args):
        raise sqlite3.DatabaseError("database disk image is malformed")

    monkeypatch.setattr(main_window, "find_baseline_for_directory", fail)
    with pytest.raises(sqlite3.DatabaseError):
        window._set_directory(second)

    assert window._directory == first.resolve()
    assert window.directory_value_label.cget("text") == str(first.resolve())


def test_export_keeps_the_chosen_scan_when_another_finishes_meanwhile(tmp_path, gui_window, monkeypatch):
    """A running scan can finish while the save dialog is open."""
    import json

    from core.models import ScanStatus
    from core.scanner import ScanResult
    from gui import dialogs

    window = gui_window
    window._set_directory(tmp_path)
    window._last_scan_id = 1
    window._last_scan_results = [ScanResult(path="first.txt", status=ScanStatus.NEW)]
    window._last_scan_timestamp = "2026-12-01T00:00:00+00:00"
    destination = tmp_path / "results.json"

    def finish_other_scan(*_args, **_kwargs):
        window._last_scan_id = 2
        window._last_scan_results = [ScanResult(path="second.txt", status=ScanStatus.NEW)]
        window._last_scan_timestamp = "2026-12-02T00:00:00+00:00"
        return str(destination)

    monkeypatch.setattr(dialogs, "choose_export_destination", finish_other_scan)
    window._on_export_json()

    exported = json.loads(destination.read_text(encoding="utf-8"))
    assert exported["scan_id"] == 1
    assert exported["timestamp"].startswith("2026-12-01")
    assert [row["path"] for row in exported["results"]] == ["first.txt"]


def test_outcome_text_reports_changes_even_when_there_are_errors():
    pytest.importorskip("tkinter")
    from core.scanner import ScanSummary
    from gui.formatting import scan_outcome_text

    assert scan_outcome_text(ScanSummary(modified=1, errors=1)) == "⚠ Changes Detected, With Errors"
    assert scan_outcome_text(ScanSummary(unchanged=1, errors=1)) == "⚠ Scan Completed With Errors"


def test_tables_follow_the_display_scale(tmp_path, gui_window):
    """ttk ignores the display scale that enlarges the rest of the window."""
    import customtkinter as ctk
    from tkinter import font, ttk

    def sizes(tree):
        style = ttk.Style(tree)
        name = tree.cget("style")
        text = style.lookup(name, "font")
        return (
            int(style.lookup(name, "rowheight")),
            -int(tree.tk.splitlist(text)[1]),  # negative means pixels
            tree.column(tree["columns"][0], "width"),
            font.Font(root=tree, font=text).metrics("linespace"),
        )

    window = gui_window
    window._set_directory(tmp_path)
    tree = window.results_view.tree
    row, text, _, _ = sizes(tree)
    tree.column("status", width=100)  # as if the user had resized it
    try:
        ctk.set_widget_scaling(2)
        assert sizes(tree)[:3] == (2 * row, 2 * text, 200)
        assert sizes(tree)[3] <= 2 * row
        # A window opened while the scale is already 200%.
        history_tree = window._on_scan_history().tree
        assert sizes(history_tree)[:3] == (2 * row, 2 * text, 2 * 170)
    finally:
        ctk.set_widget_scaling(1)
    assert sizes(tree)[:3] == (row, text, 100)


def test_status_does_not_show_the_previous_result_while_scanning(tmp_path, gui_window):
    """Section 24: a running scan shows "Scanning...", not the last scan's verdict."""
    (tmp_path / "Monitored").mkdir()
    window = gui_window
    window._set_directory(tmp_path / "Monitored")

    window._on_create_baseline()
    assert window.status_label.cget("text") == "Creating Baseline..."
    _pump_until(window, lambda: not window._scan_in_progress)
    assert window.status_label.cget("text") == "Baseline Ready"

    for _ in range(2):
        window._on_scan_now()
        assert window.status_label.cget("text") == "Scanning..."
        _pump_until(window, lambda: not window._scan_in_progress)
        assert window.status_label.cget("text") == "✓ No Changes Detected"


def test_shorten_middle_keeps_as_much_of_both_ends_as_fits():
    pytest.importorskip("customtkinter")
    from gui.path_label import shorten_middle

    assert shorten_middle("abcdefghij", lambda text: len(text) <= 10) == "abcdefghij"
    assert shorten_middle("abcdefghij", lambda text: len(text) <= 6) == "ab…hij"
    assert shorten_middle("abcdefghij", lambda text: False) == "…"


def test_long_paths_keep_their_last_part_visible(tmp_path, gui_window):
    """The end of a path names the folder or file, so it must not be cut off."""
    monitored = tmp_path / ("long folder name " * 8).strip() / "Invoices"
    monitored.mkdir(parents=True)
    window = gui_window
    window.geometry("760x640")
    window._set_directory(monitored)
    window._progress_section.grid()
    window._update_progress(0, "long folder name/" * 12 + "report.docx", 0, 12)
    window.update()

    def shown(label):
        """The text on screen, checked to fit inside the label."""
        assert label._label.winfo_reqwidth() <= label.winfo_width()
        return label._label.cget("text")

    folder = shown(window.directory_value_label)
    assert "…" in folder and folder.endswith("Invoices")
    assert window.directory_value_label.cget("text") == str(monitored)
    detail = shown(window.progress_detail_label)
    assert "\nCurrent file: long" in detail and detail.endswith("report.docx (12 s)")

    # More of the path appears when the window grows, and less when it shrinks.
    window.geometry("1000x640")
    window.update()
    assert len(shown(window.directory_value_label)) > len(folder)
    window.geometry("760x640")
    window.update()
    assert shown(window.directory_value_label) == folder


def test_scan_that_cannot_be_saved_still_shows_and_exports_its_results(tmp_path, gui_window, monkeypatch):
    import json
    import sqlite3

    from core.scanner import list_scans
    from gui import dialogs, main_window

    monitored = tmp_path / "Monitored"
    monitored.mkdir()
    (monitored / "a.txt").write_text("before")
    window = gui_window
    window._set_directory(monitored)
    window._on_create_baseline()
    _pump_until(window, lambda: not window._scan_in_progress)
    (monitored / "a.txt").write_text("after")

    def disk_full(*_args, **_kwargs):
        raise sqlite3.OperationalError("database or disk is full")

    errors = []
    monkeypatch.setattr(main_window, "save_scan", disk_full)
    monkeypatch.setattr(dialogs, "show_error", lambda _parent, title, _message: errors.append(title))
    window._on_scan_now()
    _pump_until(window, lambda: not window._scan_in_progress)

    assert errors == ["Scan Results Not Saved"]
    assert window.status_label.cget("text") == "⚠ Changes Detected"
    assert [result.status for result in window.results_view._results] == [ScanStatus.MODIFIED]
    assert list_scans(window._connection) == []

    suggested = []

    def choose(*_args, initial_file, **_kwargs):
        suggested.append(initial_file)
        return str(tmp_path / "report.json")

    monkeypatch.setattr(dialogs, "choose_export_destination", choose)
    window._on_export_json()
    assert suggested[0].startswith("sentinellite_scan_unsaved_")
    payload = json.loads((tmp_path / "report.json").read_text(encoding="utf-8"))
    assert payload["scan_id"] is None
    assert payload["summary"]["modified"] == 1
