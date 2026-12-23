"""Tests for app.py, the application entry point (PROJECT_SPEC.md section 26).

``app.main()`` was the one remaining module with no dedicated tests --
every other module under ``core/``, ``storage/``, ``gui/``, ``reports/``,
and ``config.py`` sits at 100% coverage, but ``app.py`` sat at 0% since no
test ever imported or executed it. Its two seams (``MainWindow`` and
``configure_logging``) are monkeypatched here, the same pattern used
throughout ``tests/test_gui_integration.py`` and ``tests/test_dialogs.py``,
so these tests run headless and never open a real window or touch the
real per-user application data directory.

``app.py`` imports ``gui.main_window`` unconditionally at module level,
which in turn imports ``customtkinter`` (and therefore ``tkinter``) --
so, consistent with ``tests/test_dialogs.py``, this whole module is
skipped via ``pytest.importorskip`` in environments where the ``tkinter``
package itself isn't installed. That is a stricter condition than "no
display" (``tests/test_gui_integration.py``'s ``_require_display()``):
none of these tests open a real window, so no display is needed, but the
package must be importable.
"""

from __future__ import annotations

import runpy
import sys
from pathlib import Path

import pytest

pytest.importorskip("tkinter")

import app


class _FakeWindow:
    """Stand-in for gui.main_window.MainWindow that never opens a display."""

    def __init__(self):
        self.mainloop_called = False

    def mainloop(self):
        self.mainloop_called = True


def test_main_configures_logging_builds_window_and_runs_mainloop(monkeypatch, tmp_path):
    fake_log_file = tmp_path / "sentinellite.log"
    configure_calls = []
    windows_created = []

    def fake_configure_logging():
        configure_calls.append(True)
        return fake_log_file

    def fake_main_window_factory():
        window = _FakeWindow()
        windows_created.append(window)
        return window

    monkeypatch.setattr(app, "configure_logging", fake_configure_logging)
    monkeypatch.setattr(app, "MainWindow", fake_main_window_factory)

    exit_code = app.main()

    assert exit_code == 0
    assert configure_calls == [True]
    assert len(windows_created) == 1
    assert windows_created[0].mainloop_called


def test_main_shows_friendly_error_when_window_creation_fails(monkeypatch, tmp_path, caplog):
    monkeypatch.setattr(app, "configure_logging", lambda: tmp_path / "sentinellite.log")

    def failing_main_window():
        raise RuntimeError("no display available")

    monkeypatch.setattr(app, "MainWindow", failing_main_window)
    shown = []
    monkeypatch.setattr(app.dialogs, "show_startup_error", lambda title, message: shown.append(message))

    with caplog.at_level("ERROR"):
        assert app.main([]) == 1

    assert "Failed to create the main window." in caplog.text
    assert "unexpected error" in shown[0]
    assert "no display available" not in shown[0]


def test_main_explains_a_damaged_database(monkeypatch, tmp_path):
    monkeypatch.setattr(app, "configure_logging", lambda: tmp_path / "log")
    database = tmp_path / "sentinellite.db"
    database.write_bytes(b"not a database " * 100)
    real_window = app.MainWindow
    monkeypatch.setattr(app, "MainWindow", lambda: real_window(db_path=database))
    shown = []
    monkeypatch.setattr(app.dialogs, "show_startup_error", lambda title, message: shown.append(message))

    assert app.main([]) == 1
    assert "damaged" in shown[0]
    assert database.read_bytes().startswith(b"not a database")


def test_main_does_not_call_an_unavailable_database_damaged(monkeypatch, tmp_path):
    monkeypatch.setattr(app, "configure_logging", lambda: tmp_path / "log")
    real_window = app.MainWindow
    monkeypatch.setattr(app, "MainWindow", lambda: real_window(db_path=tmp_path))  # a folder
    shown = []
    monkeypatch.setattr(app.dialogs, "show_startup_error", lambda title, message: shown.append(message))

    assert app.main([]) == 1
    assert "could not be opened" in shown[0]
    assert "damaged" not in shown[0] and "start fresh" not in shown[0]


def test_main_survives_startup_dialog_failure(monkeypatch, tmp_path, caplog):
    monkeypatch.setattr(app, "configure_logging", lambda: tmp_path / "log")

    def fail(*_args):
        raise RuntimeError("no display")

    monkeypatch.setattr(app, "MainWindow", fail)
    monkeypatch.setattr(app.dialogs, "show_startup_error", fail)
    assert app.main([]) == 1
    assert "Failed to show the startup error dialog." in caplog.text


def test_headless_scan_returns_error_code_when_database_is_unusable(monkeypatch, caplog):
    from core import scheduler

    def fail(*_args):
        raise app.DatabaseCorruptedError("file is not a database")

    monkeypatch.setattr(scheduler, "run_scheduled_scan", fail)
    assert app.run_headless_scheduled_scan() == 1
    assert "Scheduled scan could not run." in caplog.text


def test_main_logs_shutdown_even_if_mainloop_raises(monkeypatch, tmp_path, caplog):
    monkeypatch.setattr(app, "configure_logging", lambda: tmp_path / "sentinellite.log")

    class _RaisingWindow:
        def mainloop(self):
            raise RuntimeError("event loop blew up")

    monkeypatch.setattr(app, "MainWindow", _RaisingWindow)

    with caplog.at_level("INFO"):
        with pytest.raises(RuntimeError, match="event loop blew up"):
            app.main()

    assert "shutting down" in caplog.text.lower()


def test_entrypoint_guard_calls_main_and_exits_with_its_return_code(monkeypatch, tmp_path):
    """Exercises the ``if __name__ == "__main__":`` line itself -- the only
    line the tests above don't reach, since they call ``app.main()``
    directly -- by running the module as a script via ``runpy``, with the
    same two seams patched beforehand on the real ``config``/
    ``gui.main_window`` modules (app.py imports both names directly, so
    patching the source modules before re-executing the ``from ... import``
    statements is what takes effect)."""
    import config as config_module
    from gui import main_window as main_window_module

    windows_created = []

    def fake_main_window_factory():
        window = _FakeWindow()
        windows_created.append(window)
        return window

    monkeypatch.setattr(config_module, "configure_logging", lambda: tmp_path / "sentinellite.log")
    monkeypatch.setattr(main_window_module, "MainWindow", fake_main_window_factory)

    exit_codes = []
    monkeypatch.setattr(sys, "exit", lambda code=0: exit_codes.append(code))

    runpy.run_path(str(Path(__file__).resolve().parent.parent / "app.py"), run_name="__main__")

    assert exit_codes == [0]
    assert len(windows_created) == 1
    assert windows_created[0].mainloop_called


def test_main_scheduled_scan_flag_runs_headless_without_window(monkeypatch, tmp_path):
    monkeypatch.setattr(app, "configure_logging", lambda: tmp_path / "log")

    def no_window():
        raise AssertionError("GUI must not open for --scheduled-scan")

    monkeypatch.setattr(app, "MainWindow", no_window)
    monkeypatch.setattr(app, "run_headless_scheduled_scan", lambda: 0)
    assert app.main(["--scheduled-scan"]) == 0


def _unwritable_log():
    raise PermissionError(13, "Permission denied", "sentinellite.log")


def test_main_explains_an_unusable_data_folder(monkeypatch):
    monkeypatch.setattr(app, "configure_logging", _unwritable_log)
    shown = []
    monkeypatch.setattr(app.dialogs, "show_startup_error", lambda title, message: shown.append(message))

    assert app.main([]) == 1
    assert str(app.PATHS.data_dir) in shown[0]
    assert "Errno" not in shown[0]
    assert "application log" not in shown[0]  # there is none to check


def test_scheduled_scan_with_an_unusable_data_folder_shows_no_dialog(monkeypatch):
    monkeypatch.setattr(app, "configure_logging", _unwritable_log)
    shown = []
    monkeypatch.setattr(app.dialogs, "show_startup_error", lambda title, message: shown.append(message))

    assert app.main(["--scheduled-scan"]) == 1
    assert shown == []
