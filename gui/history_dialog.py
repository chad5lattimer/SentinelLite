""""Scan History" window (PROJECT_SPEC.md section 31).

Lists the saved scans of the monitored folder, most recent first. Choosing
one hands it to the main window, which shows it in the normal results view
so that filtering, sorting and export all work on past scans too.

Presentation only: the scans are supplied by the caller, and this window
never touches the database.
"""

from __future__ import annotations

from tkinter import ttk
from typing import Callable, Sequence

import customtkinter as ctk

from core.scanner import ScanMetadata, ScanSummary
from gui.formatting import format_display_time, scan_outcome_text

_COLUMNS: tuple[tuple[str, str, int], ...] = (
    ("completed", "Scanned", 170),
    ("outcome", "Result", 220),
    ("modified", "Modified", 75),
    ("new", "New", 75),
    ("deleted", "Deleted", 75),
    ("unchanged", "Unchanged", 85),
    ("errors", "Errors", 75),
)


class HistoryDialog(ctk.CTkToplevel):
    """Read-only list of past scans with a "View Results" action."""

    def __init__(
        self,
        parent,
        *,
        directory: str,
        scans: Sequence[ScanMetadata],
        on_view: Callable[[ScanMetadata], None],
    ) -> None:
        super().__init__(parent)
        self.title("Scan History")
        self.geometry("840x380")
        self.minsize(640, 280)
        self._on_view = on_view
        self._scans = {str(scan.scan_id): scan for scan in scans}

        self.grid_columnconfigure(0, weight=1)
        self.grid_rowconfigure(2, weight=1)

        ctk.CTkLabel(
            self, text="Scan History", font=ctk.CTkFont(size=15, weight="bold")
        ).grid(row=0, column=0, padx=16, pady=(14, 0), sticky="w")
        self.message_label = ctk.CTkLabel(
            self,
            text=directory if scans else f"No scans have been saved yet for:\n{directory}",
            anchor="w",
            justify="left",
            text_color=("gray40", "gray70"),
        )
        self.message_label.grid(row=1, column=0, padx=16, pady=(0, 8), sticky="w")

        self._build_table(scans)

        self.view_button = ctk.CTkButton(
            self, text="View Results", state="disabled", command=self._view_selected
        )
        self.view_button.grid(row=3, column=0, padx=16, pady=(8, 14), sticky="e")

        self.transient(parent)

    def _build_table(self, scans: Sequence[ScanMetadata]) -> None:
        frame = ctk.CTkFrame(self, fg_color="transparent")
        frame.grid(row=2, column=0, padx=16, sticky="nsew")
        frame.grid_columnconfigure(0, weight=1)
        frame.grid_rowconfigure(0, weight=1)

        self.tree = ttk.Treeview(
            frame,
            columns=[key for key, _, _ in _COLUMNS],
            show="headings",
            selectmode="browse",
            style="SentinelLite.Treeview",
        )
        for key, heading, width in _COLUMNS:
            self.tree.heading(key, text=heading)
            self.tree.column(key, width=width, anchor="w")
        scrollbar = ttk.Scrollbar(frame, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=scrollbar.set)
        self.tree.grid(row=0, column=0, sticky="nsew")
        scrollbar.grid(row=0, column=1, sticky="ns")

        for scan in scans:
            summary = ScanSummary(
                modified=scan.modified_count,
                new=scan.new_count,
                deleted=scan.deleted_count,
                unchanged=scan.unchanged_count,
                errors=scan.error_count,
            )
            self.tree.insert(
                "",
                "end",
                iid=str(scan.scan_id),
                values=(
                    format_display_time(scan.completed_at or scan.started_at),
                    scan_outcome_text(summary),
                    summary.modified,
                    summary.new,
                    summary.deleted,
                    summary.unchanged,
                    summary.errors,
                ),
            )

        self.tree.bind("<<TreeviewSelect>>", self._on_selection_changed)
        self.tree.bind("<Double-1>", self._on_double_click)
        self.tree.bind("<Return>", lambda _event: self._view_selected())

    def _on_selection_changed(self, _event=None) -> None:
        self.view_button.configure(state="normal" if self.tree.selection() else "disabled")

    def _on_double_click(self, event) -> None:
        # Ignore double-clicks on the headings or empty space.
        if self.tree.identify_row(event.y):
            self._view_selected()

    def _view_selected(self) -> None:
        selection = self.tree.selection()
        if not selection:
            return
        scan = self._scans[selection[0]]
        self.destroy()
        self._on_view(scan)
